#!/usr/bin/python3
"""Save Mistral's plan and Vibe budget for the Agents panel.

Reads the public billing API Vibe's own footer uses (/v1/billing/subscription and
/v1/billing/budget) and writes the fields to merge into the panel's Vibe record.
It asks with Vibe's own sign-in through vibe-billing.py, or with an API key when Vibe
can't be used. Service.qml does the merging. Exits non-zero on a failure worth retrying soon.
"""

import json
import math
import os
import re
import shutil
import subprocess
import sys
import tempfile
import time
import urllib.error
import urllib.parse
import urllib.request
from datetime import datetime
from pathlib import Path

API_BASE = "https://api.mistral.ai/v1/billing/"
KEY_NAME = "MISTRAL_API_KEY"
MAX_RESPONSE_BYTES = 64 * 1024
MAX_AMOUNT = 1_000_000_000
PLAN_NAME = re.compile(r"[A-Za-z0-9_ -]{1,40}")
CURRENCY = re.compile(r"[A-Z]{3}")
VIBE_HELPER = Path(__file__).resolve().with_name("vibe-billing.py")
VIBE_HELPER_UNSUPPORTED = 3
VIBE_HELPER_TIMEOUT = 60


class Refused(Exception):
  """The sign-in or key was refused, or may not read the budget."""


class SignedOut(Exception):
  """Vibe has no sign-in to use, or its keyring is locked."""


class VibeUnusable(Exception):
  """Vibe isn't installed, or is a version vibe-billing.py can't work with."""


def state_home():
  return Path(os.environ.get("XDG_STATE_HOME") or Path.home() / ".local" / "state")


def budget_path():
  return state_home() / "omarchy" / "mistral-plan" / "budget.json"


def vibe_home():
  configured = os.environ.get("VIBE_HOME", "").strip()
  return Path(configured).expanduser() if configured else Path.home() / ".vibe"


def dotenv_value(value):
  """A .env value as Vibe's dotenv reads it: without its quotes or a trailing comment."""
  value = value.strip()
  closing = value.find(value[0], 1) if value[:1] in ("'", '"') else -1
  return value[1:closing] if closing > 0 else re.split(r"\s+#", value, maxsplit=1)[0].strip()


def api_key():
  """The key Vibe would use: the environment first, then Vibe's .env."""
  key = os.environ.get(KEY_NAME, "").strip()
  if key:
    return key
  try:
    lines = (vibe_home() / ".env").read_text().splitlines()
  except (OSError, UnicodeDecodeError):
    return ""
  for line in lines:
    name, _, value = line.strip().removeprefix("export ").partition("=")
    if name.strip() == KEY_NAME:
      return dotenv_value(value)
  return ""


class RefuseRedirects(urllib.request.HTTPRedirectHandler):
  """Mistral's billing API answers in place. A redirect would carry the key to
  wherever it points, as urllib keeps the Authorization header across one."""

  def redirect_request(self, req, fp, code, msg, headers, newurl):
    raise urllib.error.HTTPError(req.full_url, code, "redirect refused", headers, fp)


OPENER = urllib.request.build_opener(RefuseRedirects)


def same_origin(url, base):
  a, b = urllib.parse.urlsplit(url), urllib.parse.urlsplit(base)
  return (a.scheme, a.hostname, a.port) == (b.scheme, b.hostname, b.port)


def fetch(key, path):
  url = API_BASE + path
  if not same_origin(url, API_BASE):
    raise ValueError(f"{path} is not on {API_BASE}")
  request = urllib.request.Request(
    url,
    headers={
      "Authorization": f"Bearer {key}",
      "Accept": "application/json",
      "User-Agent": "omarchy-mistral-plan",
    },
  )
  try:
    with OPENER.open(request, timeout=15) as response:
      raw = response.read(MAX_RESPONSE_BYTES + 1)
  except urllib.error.HTTPError as error:
    if error.code in (401, 403):
      raise Refused(f"{path} answered HTTP {error.code}") from None
    raise
  if len(raw) > MAX_RESPONSE_BYTES:
    raise ValueError(f"{path} answer is too large")
  return json.loads(raw)


def vibe_python():
  """The Python of the environment Vibe is installed in (uv tool, pipx), or None."""
  # The shell's PATH may lack ~/.local/bin, where uv links it.
  command = shutil.which("vibe") or Path.home() / ".local" / "bin" / "vibe"
  python = Path(command).resolve().with_name("python3")
  return python if python.is_file() and os.access(python, os.X_OK) else None


def billing_body(answer):
  """The body of one relayed answer. Raises as fetch() does for a bad status."""
  if not isinstance(answer, dict):
    raise ValueError("no answer")
  if answer.get("status") in (401, 403):
    raise Refused(f"billing answered HTTP {answer['status']}")
  if answer.get("status") != 200:
    raise ValueError("unexpected status")
  return answer.get("body")


def read_with_vibe():
  """(budget, subscription) asked with Vibe's own sign-in."""
  python = vibe_python()
  if python is None:
    raise VibeUnusable
  try:
    result = subprocess.run(
      [python, "-I", "-B", VIBE_HELPER], stdout=subprocess.PIPE, timeout=VIBE_HELPER_TIMEOUT
    )
  except subprocess.TimeoutExpired:
    raise ValueError("Vibe did not answer in time") from None
  if result.returncode == VIBE_HELPER_UNSUPPORTED:
    raise VibeUnusable
  if result.returncode != 0:
    raise ValueError("Vibe's request failed")
  answer = json.loads(result.stdout)
  if not isinstance(answer, dict):
    raise ValueError("not an object")
  reason = answer.get("unavailable")
  if reason == "transient":
    raise ValueError("Vibe could not renew its sign-in yet")
  if reason is not None:
    raise SignedOut(str(reason))
  budget = billing_body(answer.get("budget"))
  try:
    return budget, billing_body(answer.get("subscription"))
  except (Refused, ValueError):
    return budget, None


def read_with_key(key):
  """(budget, subscription) asked with an API key."""
  budget = fetch(key, "budget")
  try:
    return budget, fetch(key, "subscription")
  except (Refused, OSError, ValueError):
    return budget, None


def read_billing():
  try:
    return read_with_vibe()
  except (VibeUnusable, SignedOut) as error:
    key = api_key()
    if key:
      return read_with_key(key)
    if isinstance(error, SignedOut):
      raise
    raise VibeUnusable(f"no usable Vibe, and no {KEY_NAME} in the environment or Vibe's .env") from None


def number(value):
  """A finite, sane non-negative amount, or None."""
  if isinstance(value, bool) or not isinstance(value, (int, float)):
    return None
  return float(value) if math.isfinite(value) and 0 <= value <= MAX_AMOUNT else None


def read_pool(detail):
  """One budget pool as (used %, total, currency, reset), or None if implausible."""
  if not isinstance(detail, dict):
    return None
  used, total = number(detail.get("usage_percentage")), number(detail.get("initial_budget"))
  currency, reset = detail.get("currency"), detail.get("reset_at")
  if used is None or not total or not isinstance(currency, str) or not CURRENCY.fullmatch(currency):
    return None
  try:
    datetime.fromisoformat(reset)
  except (TypeError, ValueError):
    return None
  return used, total, currency, reset


def meter(title, pool):
  return {"label": f"{title} budget", "title": title, "percent": pool[0] / 100, "resetsAt": pool[3]}


def build_patch(budget, subscription, now_ms):
  """The record fields for a budget answer, or None if it isn't a plausible one.

  A plan includes a monthly Vibe Code pool and a smaller API pool, each consumed
  first. Pay-as-you-go credits pay for anything past them, but the API only says
  whether PAYG is on, not what it has cost: usage_percentage is documented as 0-100.
  The Vibe pool gets the balance block, as the panel only has one per agent; the API
  pool gets a meter.
  """
  if not isinstance(budget, dict):
    return None
  vibe = read_pool(budget.get("vibe_budget"))
  if vibe is None:
    return None
  used, total, currency, _ = vibe
  spent = total * used / 100

  limits = [meter("Vibe", vibe)]
  api = read_pool(budget.get("api_budget"))
  if api is not None:
    limits.append(meter("API", api))

  patch = {
    "ready": True,
    "limits": limits,
    "limitsFetchedAt": now_ms,
    "balance": {
      "remaining": round(max(0.0, total - spent), 2),
      "funded": round(total, 2),
      "spent": round(spent, 2),
      "currency": currency,
    },
  }

  name = subscription.get("plan_name") if isinstance(subscription, dict) else None
  if isinstance(name, str) and PLAN_NAME.fullmatch(name.strip()):
    plan = name.strip().capitalize()
    payg = subscription.get("vibe_payg_enabled") is True or subscription.get("payg_enabled") is True
    patch["tierLabel"] = f"{plan} · PAYG" if payg else plan
  return patch


def save(patch):
  path = budget_path()
  path.parent.mkdir(parents=True, exist_ok=True)
  fd, tmp = tempfile.mkstemp(dir=path.parent, prefix=".budget.")
  try:
    with os.fdopen(fd, "w") as handle:
      json.dump(patch, handle)
    os.replace(tmp, path)
  except BaseException:
    os.unlink(tmp)
    raise


def forget():
  """Stop showing a budget we can no longer vouch for, and clean the record."""
  try:
    budget_path().unlink()
  except FileNotFoundError:
    return
  try:
    subprocess.run(["omarchy-agent-usage-update", "vibe"], timeout=120, check=True)
  except (OSError, subprocess.SubprocessError) as error:
    print(f"mistral-plan: could not refresh the panel: {error}", file=sys.stderr)


def main():
  try:
    budget, subscription = read_billing()
  except (Refused, VibeUnusable) as error:
    print(f"mistral-plan: {error}", file=sys.stderr)
    forget()
    return 0
  except SignedOut as error:
    # A keyring still locked at login reads the same, so look again soon.
    print(f"mistral-plan: Vibe's sign-in is {error}; run vibe --setup if this persists", file=sys.stderr)
    forget()
    return 1
  except (OSError, ValueError) as error:
    print(f"mistral-plan: budget unavailable: {type(error).__name__}", file=sys.stderr)
    return 1

  patch = build_patch(budget, subscription, int(time.time() * 1000))
  if patch is None:
    print("mistral-plan: budget answer was not recognisable", file=sys.stderr)
    return 1
  save(patch)
  return 0


if __name__ == "__main__":
  raise SystemExit(main())
