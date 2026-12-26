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
import tomllib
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
# Internal plan names -> display names (INDIVIDUAL is the chat plan sold as Pro).
PLAN_NAMES = {"FREE": "Free", "INDIVIDUAL": "Pro", "EDU": "Student", "TEAM": "Team"}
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


def read_window(pool, name):
  """One named window of a budget pool as (used %, reset), or None."""
  windows = pool.get("windows") if isinstance(pool, dict) else None
  if not isinstance(windows, list):
    return None
  for window in windows:
    if not isinstance(window, dict) or window.get("name") != name:
      continue
    used, reset = number(window.get("usage_percentage")), window.get("resets_at")
    if used is None or not isinstance(reset, str):
      return None
    try:
      datetime.fromisoformat(reset)
    except ValueError:
      return None
    return used, reset
  return None


def build_patch(budget, subscription, now_ms):
  """The record fields for a budget answer, or None if it isn't a plausible one.

  A plan includes a monthly Vibe Code pool and a smaller API pool, each consumed
  first. Pay-as-you-go credits pay for anything past them, but the API only says
  whether PAYG is on, not what it has cost: usage_percentage is documented as 0-100.
  The weekly window gets its own row; the balance slot shows the API credit
  (falls back to the Vibe pool without one).
  """
  if not isinstance(budget, dict):
    return None
  vibe_pool = budget.get("vibe_budget")
  vibe = read_pool(vibe_pool)
  if vibe is None:
    return None
  used, total, currency, reset = vibe

  limits = []
  week = read_window(vibe_pool, "week")
  if week is not None:
    limits.append({"label": "Vibe weekly budget", "percent": week[0] / 100, "resetsAt": week[1]})
  limits.append({"label": "Vibe monthly budget", "percent": used / 100, "resetsAt": reset})

  api = read_pool(budget.get("api_budget"))
  b_used, b_total, b_currency, _ = api if api is not None else vibe
  b_spent = b_total * b_used / 100

  patch = {
    "ready": True,
    "limits": limits,
    "limitsFetchedAt": now_ms,
    "balance": {
      "remaining": round(max(0.0, b_total - b_spent), 2),
      "funded": round(b_total, 2),
      # Sub-cent precision for the panel's hover tooltip.
      "spent": round(b_spent, 6),
      "currency": b_currency,
    },
  }

  name = subscription.get("plan_name") if isinstance(subscription, dict) else None
  if isinstance(name, str) and PLAN_NAME.fullmatch(name.strip()):
    plan = PLAN_NAMES.get(name.strip().upper(), name.strip().capitalize())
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


# Run Omarchy's collector against a shadow Vibe home (real logs by symlink,
# config declaring the catalog's Mistral models) so sessions on models a
# minimal config never declares still count. The real config.toml is untouched.

BILLING_KEYS = ("limits", "limitsFetchedAt", "limitsStale", "balance", "tierLabel", "ready")


def read_json_file(path):
  try:
    data = json.loads(Path(path).read_text(encoding="utf-8"))
  except (OSError, ValueError, UnicodeDecodeError):
    return None
  return data if isinstance(data, dict) else None


def catalog_mistral_models():
  """(id, aliases) of the Mistral-published models in Vibe's catalog cache."""
  cache = read_json_file(vibe_home() / "model_catalog_cache.json")
  if not cache:
    return []
  newest = None
  for entry in cache.values():
    if not isinstance(entry, dict):
      continue
    stored = entry.get("stored_at_timestamp")
    payload = entry.get("payload")
    if isinstance(stored, bool) or not isinstance(stored, (int, float)) or not isinstance(payload, dict):
      continue
    if newest is None or stored > newest[0]:
      newest = (stored, payload)
  if newest is None:
    return []
  models = newest[1].get("models")
  out = []
  for model in models if isinstance(models, list) else []:
    if not isinstance(model, dict) or model.get("publisher") != "mistral":
      continue
    mid = model.get("id")
    if not isinstance(mid, str) or not mid:
      continue
    aliases = [a for a in model.get("aliases") or [] if isinstance(a, str) and a]
    out.append((mid, aliases))
  return out


def declared_model_aliases(config_text):
  """The model aliases a config text already declares, or None when unparseable."""
  try:
    config = tomllib.loads(config_text)
  except tomllib.TOMLDecodeError:
    return None
  models = config.get("models")
  aliases = set(models.keys()) if isinstance(models, dict) else set()
  entries = list(models.values()) if isinstance(models, dict) else models if isinstance(models, list) else []
  for entry in entries:
    if isinstance(entry, dict):
      for key in ("alias", "name"):
        value = entry.get(key)
        if isinstance(value, str):
          aliases.add(value)
  return aliases


def shadow_config_text(real_text, models):
  """Real config plus [models] tables for undeclared catalog models, or None if unparseable."""
  declared = declared_model_aliases(real_text)
  if declared is None:
    return None
  extra = []
  for mid, aliases in models:
    for alias in [mid, *aliases]:
      if alias in declared or any(c in alias for c in '"\\\n'):
        continue
      declared.add(alias)
      extra.append(f'[models."{alias}"]\nalias = "{alias}"\nname = "{mid}"\nprovider = "mistral"\n')
  if not extra:
    return real_text
  text = real_text.rstrip() + "\n\n" + "\n".join(extra)
  try:
    tomllib.loads(text)
  except tomllib.TOMLDecodeError:
    return None
  return text


def shadow_home():
  """The shadow Vibe home the stats run uses, or None when it can't be built."""
  home = vibe_home()
  try:
    real_text = (home / "config.toml").read_text(encoding="utf-8")
  except (OSError, UnicodeDecodeError):
    real_text = ""
  text = shadow_config_text(real_text, catalog_mistral_models())
  if text is None:
    return None
  shadow = budget_path().parent / "vibe-home"
  shadow.mkdir(parents=True, exist_ok=True)
  for name, target in (("logs", home / "logs"), ("whoami_cache.json", home / "whoami_cache.json")):
    link = shadow / name
    if link.is_symlink():
      if os.readlink(link) == str(target):
        continue
      link.unlink()
    elif link.exists():
      continue
    if target.exists():
      link.symlink_to(target)
  tmp = shadow / ".config.toml.tmp"
  tmp.write_text(text, encoding="utf-8")
  os.replace(tmp, shadow / "config.toml")
  return shadow


def collect_stats():
  """The collector's record via the shadow home, or None when it can't run."""
  shadow = shadow_home()
  if shadow is None:
    return None
  collector = os.path.join(os.environ.get("OMARCHY_PATH", "/usr/share/omarchy"), "bin", "omarchy-agent-usage-vibe")
  if not os.path.isfile(collector):
    collector = shutil.which("omarchy-agent-usage-vibe") or collector
  try:
    result = subprocess.run(
      [collector],
      env={**os.environ, "VIBE_HOME": str(shadow)},
      stdout=subprocess.PIPE,
      stderr=subprocess.PIPE,
      timeout=180,
    )
  except (OSError, subprocess.TimeoutExpired) as error:
    print(f"mistral-plan: stats collector failed: {type(error).__name__}", file=sys.stderr)
    return None
  if result.returncode != 0:
    print(f"mistral-plan: stats collector exited {result.returncode}", file=sys.stderr)
    return None
  try:
    record = json.loads(result.stdout)
  except ValueError:
    return None
  return record if isinstance(record, dict) else None


def stats_only_patch(stats, now_ms):
  """Stats alone, billing figures cleared; fresh limitsFetchedAt for the panel's re-apply guard."""
  patch = dict(stats)
  patch.update({"limits": [], "limitsFetchedAt": now_ms, "limitsStale": False})
  patch.pop("balance", None)
  return patch


def main():
  stats = collect_stats()
  now_ms = int(time.time() * 1000)
  try:
    budget, subscription = read_billing()
  except (Refused, VibeUnusable) as error:
    print(f"mistral-plan: {error}", file=sys.stderr)
    forget()
    if stats:
      # The sign-in is refused, but local sessions are still real: keep the
      # stats on the panel with the billing figures cleared.
      save(stats_only_patch(stats, now_ms))
    return 0
  except SignedOut as error:
    # A keyring still locked at login reads the same, so look again soon.
    print(f"mistral-plan: Vibe's sign-in is {error}; run vibe --setup if this persists", file=sys.stderr)
    forget()
    if stats:
      save(stats_only_patch(stats, now_ms))
    return 1
  except (OSError, ValueError) as error:
    print(f"mistral-plan: budget unavailable: {type(error).__name__}", file=sys.stderr)
    # Keep the last good billing figures and refresh the stats around them.
    previous = read_json_file(budget_path()) or {}
    patch = dict(stats) if stats else {}
    for key in BILLING_KEYS:
      if key in previous:
        patch[key] = previous[key]
    if patch:
      save(patch)
    return 1

  patch = build_patch(budget, subscription, now_ms)
  if patch is None:
    print("mistral-plan: budget answer was not recognisable", file=sys.stderr)
    return 1
  save({**(stats or {}), **patch})
  return 0


if __name__ == "__main__":
  raise SystemExit(main())
