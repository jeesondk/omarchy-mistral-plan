#!/usr/bin/python3
"""Checks how Mistral's billing answers become panel fields. Its only network
calls are to servers it starts on 127.0.0.1."""

import importlib.util
import json
import http.server
import subprocess
import tempfile
import threading
import tomllib
import unittest
from pathlib import Path
from unittest import mock

SCRIPT = Path(__file__).resolve().parent.parent / "refresh-budget.py"
spec = importlib.util.spec_from_file_location("refresh_budget", SCRIPT)
plugin = importlib.util.module_from_spec(spec)
spec.loader.exec_module(plugin)

RESET = "2026-12-01T00:00:00Z"
PAYG_ON = {"plan_name": "TEAM", "payg_enabled": True, "vibe_payg_enabled": True}
PAYG_OFF = {"plan_name": "TEAM", "payg_enabled": False, "vibe_payg_enabled": False}


def vibe(**overrides):
  return {"usage_percentage": 40.0, "initial_budget": 300.0, "currency": "EUR", "reset_at": RESET, **overrides}


def api(**overrides):
  return {"usage_percentage": 10.0, "initial_budget": 30.0, "currency": "EUR", "reset_at": RESET, **overrides}


def build(vibe_pool, api_pool=None, subscription=None):
  budget = {"vibe_budget": vibe_pool}
  if api_pool is not None:
    budget["api_budget"] = api_pool
  return plugin.build_patch(budget, subscription, 1)


class DotenvValue(unittest.TestCase):
  def test_quotes_and_trailing_comments_are_dropped(self):
    for raw in ("fake-key", " fake-key ", "fake-key # personal key", "'fake-key' # personal key", '"fake-key"'):
      with self.subTest(raw):
        self.assertEqual(plugin.dotenv_value(raw), "fake-key")

  def test_a_hash_inside_a_key_is_kept(self):
    self.assertEqual(plugin.dotenv_value("fake#key"), "fake#key")


class BuildPatch(unittest.TestCase):
  def test_limit_rows_are_the_vibe_windows_only(self):
    limits = build(vibe(), api(), PAYG_ON)["limits"]
    # Weekly and Monthly are both plain Vibe window rows; the API pool left
    # the limit rows, so no scoped tick rides the Monthly meter.
    self.assertEqual([limit["label"] for limit in limits], ["Vibe monthly budget"])
    self.assertNotIn("title", limits[0])
    self.assertAlmostEqual(limits[0]["percent"], 0.4)
    self.assertEqual(limits[0]["resetsAt"], RESET)

  def test_a_week_window_gets_its_own_row(self):
    week = {"name": "week", "counts_for": "user", "amount": None, "used": None,
            "usage_percentage": 5.0, "included": True, "resets_at": "2026-12-08T00:00:00Z"}
    limits = build(vibe(windows=[week]), api())["limits"]
    self.assertEqual(limits[0]["label"], "Vibe weekly budget")
    self.assertNotIn("title", limits[0])
    self.assertAlmostEqual(limits[0]["percent"], 0.05)
    self.assertEqual(limits[0]["resetsAt"], "2026-12-08T00:00:00Z")
    self.assertEqual([limit["label"] for limit in limits],
                     ["Vibe weekly budget", "Vibe monthly budget"])

  def test_a_bad_week_window_is_dropped_but_the_month_stays(self):
    for windows in (
      [{"name": "week", "usage_percentage": "5", "resets_at": "2026-12-08T00:00:00Z"}],
      [{"name": "week", "usage_percentage": 5.0, "resets_at": "<img>"}],
      [{"name": "fortnight", "usage_percentage": 5.0, "resets_at": "2026-12-08T00:00:00Z"}],
      "not-a-list",
    ):
      with self.subTest(windows=windows):
        limits = build(vibe(windows=windows))["limits"]
        self.assertEqual([limit["label"] for limit in limits], ["Vibe monthly budget"])

  def test_balance_is_the_api_credit(self):
    self.assertEqual(
      build(vibe(), api(), PAYG_ON)["balance"],
      {"remaining": 27.0, "funded": 30.0, "spent": 3.0, "currency": "EUR"},
    )

  def test_balance_falls_back_to_the_vibe_pool_without_an_api_pool(self):
    self.assertEqual(
      build(vibe())["balance"],
      {"remaining": 180.0, "funded": 300.0, "spent": 120.0, "currency": "EUR"},
    )
    self.assertEqual(
      build(vibe(), api(currency="<b>EUR</b>"))["balance"],
      {"remaining": 180.0, "funded": 300.0, "spent": 120.0, "currency": "EUR"},
    )

  def test_spent_keeps_sub_cent_precision_for_the_hover_tooltip(self):
    balance = build(vibe(), api(usage_percentage=0.00006, initial_budget=12.7415))["balance"]
    self.assertEqual(balance["spent"], 0.000008)

  def test_full_pool_leaves_nothing_remaining(self):
    balance = build(vibe(usage_percentage=100.0))["balance"]
    self.assertEqual((balance["remaining"], balance["spent"]), (0.0, 300.0))

  def test_tier_says_whether_payg_is_on(self):
    self.assertEqual(build(vibe(), subscription=PAYG_ON)["tierLabel"], "Team · PAYG")
    self.assertEqual(build(vibe(), subscription=PAYG_OFF)["tierLabel"], "Team")

  def test_the_individual_chat_plan_reads_as_pro(self):
    # Mistral's internal name for the chat plan sold as Pro, as Omarchy's own
    # collector maps it from the whoami cache.
    subscription = {"plan_name": "INDIVIDUAL", "payg_enabled": False, "vibe_payg_enabled": False}
    self.assertEqual(build(vibe(), subscription=subscription)["tierLabel"], "Pro")

  def test_an_unknown_plan_name_is_capitalized(self):
    subscription = {"plan_name": "ACME", "payg_enabled": False}
    self.assertEqual(build(vibe(), subscription=subscription)["tierLabel"], "Acme")

  def test_no_subscription_answer_leaves_the_tier_alone(self):
    self.assertNotIn("tierLabel", build(vibe()))

  def test_markup_in_the_plan_name_is_dropped(self):
    patch = build(vibe(), subscription={"plan_name": '<img src="https://example.invalid/t">', "payg_enabled": True})
    self.assertNotIn("tierLabel", patch)

  def test_bad_api_pool_still_leaves_the_vibe_rows(self):
    limits = build(vibe(), api(currency="<b>EUR</b>"))["limits"]
    self.assertEqual([limit["label"] for limit in limits], ["Vibe monthly budget"])

  def test_implausible_vibe_pools_are_rejected(self):
    for name, pool in {
      "markup currency": vibe(currency="<b>EUR</b>"),
      "NaN": vibe(usage_percentage=float("nan")),
      "infinite budget": vibe(initial_budget=float("inf")),
      "zero budget": vibe(initial_budget=0),
      "negative": vibe(usage_percentage=-1),
      "boolean": vibe(usage_percentage=True),
      "string": vibe(usage_percentage="40"),
      "bad reset": vibe(reset_at="<img>"),
      "no reset": vibe(reset_at=None),
      "missing": None,
    }.items():
      with self.subTest(name):
        self.assertIsNone(build(pool))

  def test_non_object_answer_is_rejected(self):
    self.assertIsNone(plugin.build_patch([], None, 1))


class CatalogModels(unittest.TestCase):
  def write_cache(self, root, entries):
    home = Path(root)
    cache = {f"cred{i}": {"stored_at_timestamp": i + 1, "payload": payload} for i, payload in enumerate(entries)}
    (home / "model_catalog_cache.json").write_text(json.dumps(cache))
    return home

  def test_only_mistral_publishers_are_declared(self):
    with tempfile.TemporaryDirectory() as root:
      home = self.write_cache(root, [{"models": [
        {"id": "mistral-5-0-flash", "publisher": "mistral", "aliases": ["mistral-5-flash"]},
        {"id": "zai-glm-5-3", "publisher": "zai", "aliases": ["glm-5-3"]},
        {"id": "deepseek-v4", "publisher": "deepseek"},
        {"id": "no-publisher", "aliases": []},
      ]}])
      with mock.patch.object(plugin, "vibe_home", return_value=home):
        self.assertEqual(plugin.catalog_mistral_models(), [("mistral-5-0-flash", ["mistral-5-flash"])])

  def test_the_newest_cache_entry_wins(self):
    with tempfile.TemporaryDirectory() as root:
      home = self.write_cache(root, [
        {"models": [{"id": "old-model", "publisher": "mistral"}]},
        {"models": [{"id": "new-model", "publisher": "mistral"}]},
      ])
      with mock.patch.object(plugin, "vibe_home", return_value=home):
        self.assertEqual(plugin.catalog_mistral_models(), [("new-model", [])])

  def test_a_missing_cache_declares_nothing(self):
    with tempfile.TemporaryDirectory() as root:
      with mock.patch.object(plugin, "vibe_home", return_value=Path(root)):
        self.assertEqual(plugin.catalog_mistral_models(), [])


class ShadowConfig(unittest.TestCase):
  def test_catalog_models_are_appended(self):
    text = plugin.shadow_config_text('theme = "x"\n', [("mistral-5-0-flash", ["mistral-5-flash"])])
    parsed = tomllib.loads(text)
    self.assertEqual(parsed["theme"], "x")
    self.assertEqual(parsed["models"]["mistral-5-0-flash"]["provider"], "mistral")
    self.assertEqual(parsed["models"]["mistral-5-flash"]["name"], "mistral-5-0-flash")

  def test_already_declared_aliases_are_not_duplicated(self):
    real = '[models."mistral-5-0-flash"]\nalias = "mistral-5-0-flash"\nprovider = "mistral"\n'
    self.assertEqual(plugin.shadow_config_text(real, [("mistral-5-0-flash", [])]), real)

  def test_an_unparseable_real_config_is_left_alone(self):
    self.assertIsNone(plugin.shadow_config_text("not [valid toml", [("m", [])]))

  def test_aliases_that_would_break_toml_are_skipped(self):
    text = plugin.shadow_config_text("", [("mid", ['bad"alias'])])
    parsed = tomllib.loads(text)
    self.assertEqual(parsed["models"]["mid"]["name"], "mid")
    self.assertNotIn('bad"alias', parsed["models"])


class StatsOnlyPatch(unittest.TestCase):
  def test_billing_figures_are_cleared_and_stats_kept(self):
    stats = {"totalSessions": 3, "limits": [{"label": "x"}], "limitsFetchedAt": 1,
             "balance": {"remaining": 1.0}, "tierLabel": "Pro"}
    patch = plugin.stats_only_patch(stats, 999)
    self.assertEqual(patch["limits"], [])
    self.assertEqual(patch["limitsFetchedAt"], 999)
    self.assertNotIn("balance", patch)
    self.assertEqual(patch["totalSessions"], 3)
    self.assertEqual(patch["tierLabel"], "Pro")


class CollectStats(unittest.TestCase):
  def test_the_collector_runs_against_the_shadow_home(self):
    with (
      mock.patch.object(plugin, "shadow_home", return_value=Path("/shadow")),
      mock.patch.object(plugin.subprocess, "run") as run,
    ):
      run.return_value = subprocess.CompletedProcess([], 0, stdout=b'{"totalSessions": 2}', stderr=b"")
      self.assertEqual(plugin.collect_stats(), {"totalSessions": 2})
      self.assertEqual(run.call_args.kwargs["env"]["VIBE_HOME"], "/shadow")

  def test_a_failing_collector_yields_no_stats(self):
    with (
      mock.patch.object(plugin, "shadow_home", return_value=Path("/shadow")),
      mock.patch.object(plugin.subprocess, "run") as run,
    ):
      run.return_value = subprocess.CompletedProcess([], 1, stdout=b"", stderr=b"boom")
      self.assertIsNone(plugin.collect_stats())

  def test_no_shadow_home_means_no_stats_run(self):
    with mock.patch.object(plugin, "shadow_home", return_value=None):
      self.assertIsNone(plugin.collect_stats())


class ReadBilling(unittest.TestCase):
  """Which credential is used, and what each way of failing means."""

  def read(self, answer=None, code=0, key="", python="/fake/python3"):
    done = subprocess.CompletedProcess([], code, stdout=json.dumps(answer).encode())
    with (
      mock.patch.object(plugin, "vibe_python", return_value=python),
      mock.patch.object(plugin.subprocess, "run", return_value=done),
      mock.patch.object(plugin, "api_key", return_value=key),
      mock.patch.object(plugin, "fetch", side_effect=lambda _, path: f"key:{path}"),
    ):
      return plugin.read_billing()

  def test_vibes_sign_in_comes_before_a_key(self):
    answer = {"budget": {"status": 200, "body": {"a": 1}}, "subscription": {"status": 200, "body": {"b": 2}}}
    self.assertEqual(self.read(answer, key="fake"), ({"a": 1}, {"b": 2}))

  def test_budget_survives_a_failed_subscription(self):
    for subscription in ({"status": 403, "body": None}, {"status": 500, "body": None}, None):
      with self.subTest(subscription):
        answer = {"budget": {"status": 200, "body": {}}, "subscription": subscription}
        self.assertEqual(self.read(answer), ({}, None))

  def test_a_key_stands_in_when_vibe_cannot_be_used(self):
    expected = ("key:budget", "key:subscription")
    self.assertEqual(self.read(python=None, key="fake"), expected)
    self.assertEqual(self.read(code=3, key="fake"), expected)
    self.assertEqual(self.read({"unavailable": "missing"}, key="fake"), expected)

  def test_nothing_to_sign_in_with(self):
    with self.assertRaises(plugin.VibeUnusable):
      self.read(python=None)
    with self.assertRaises(plugin.SignedOut):
      self.read({"unavailable": "reauthentication_required"})

  def test_refusal_is_not_retried_with_a_key(self):
    with self.assertRaises(plugin.Refused):
      self.read({"budget": {"status": 403, "body": None}}, key="fake")

  def test_passing_trouble_is_worth_a_retry(self):
    for answer, code in (({"unavailable": "transient"}, 0), ({"budget": {"status": 503}}, 0), ([], 0), (None, 1)):
      with self.subTest(answer=answer, code=code), self.assertRaises(ValueError):
        self.read(answer, code)


class Server:
  """A local HTTP server answering every GET with `answer(handler)`; it records
  the Authorization header of each request it gets."""

  def __init__(self, answer):
    self.seen = []
    seen = self.seen

    class Handler(http.server.BaseHTTPRequestHandler):
      def do_GET(self):
        seen.append(self.headers.get("Authorization"))
        answer(self)

      def log_message(self, *args):
        pass

    self.httpd = http.server.HTTPServer(("127.0.0.1", 0), Handler)
    self.url = f"http://127.0.0.1:{self.httpd.server_port}"
    threading.Thread(target=self.httpd.serve_forever, daemon=True).start()

  def close(self):
    self.httpd.shutdown()
    self.httpd.server_close()


class Fetch(unittest.TestCase):
  def serve(self, answer):
    server = Server(answer)
    self.addCleanup(server.close)
    return server

  def test_the_key_never_follows_a_redirect(self):
    elsewhere = self.serve(lambda h: (h.send_response(200), h.end_headers(), h.wfile.write(b"{}")))

    def redirect(handler):
      handler.send_response(302)
      handler.send_header("Location", elsewhere.url + "/stolen")
      handler.end_headers()

    api = self.serve(redirect)
    with mock.patch.object(plugin, "API_BASE", api.url + "/v1/billing/"):
      with self.assertRaises(plugin.urllib.error.HTTPError) as caught:
        plugin.fetch("secret", "budget")
    self.assertEqual(caught.exception.code, 302)
    self.assertEqual(api.seen, ["Bearer secret"])
    self.assertEqual(elsewhere.seen, [])

  def test_an_answer_in_place_is_read(self):
    def ok(handler):
      handler.send_response(200)
      handler.end_headers()
      handler.wfile.write(json.dumps({"vibe_budget": {}}).encode())

    api = self.serve(ok)
    with mock.patch.object(plugin, "API_BASE", api.url + "/v1/billing/"):
      self.assertEqual(plugin.fetch("secret", "budget"), {"vibe_budget": {}})

  def test_only_the_apis_own_origin_counts(self):
    base = "https://api.mistral.ai/v1/billing/"
    self.assertTrue(plugin.same_origin(base + "budget", base))
    for url in ("http://api.mistral.ai/v1/billing/budget",
                "https://api.mistral.ai.example/v1/billing/budget",
                "https://api.mistral.ai:8443/v1/billing/budget",
                "https://elsewhere.example/v1/billing/budget"):
      self.assertFalse(plugin.same_origin(url, base), url)


if __name__ == "__main__":
  unittest.main()
