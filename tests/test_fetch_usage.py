"""Exercise quota integration with a local mock server and temporary credentials.

These tests do not authenticate against a real CLI Proxy API deployment.
"""

import contextlib
import importlib.util
import io
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from unittest.mock import patch

spec = importlib.util.spec_from_file_location(
    "fetch_usage", Path(__file__).resolve().parents[1] / "package/contents/code/fetch_usage.py")
usage = importlib.util.module_from_spec(spec)
spec.loader.exec_module(usage)


# Same shape as the real minified bundle, with values that differ from the
# built-in fallbacks so the tests can tell which ones were used.
PANEL_HTML = ('dg=`https://api.anthropic.com/api/oauth/usage`,'
              'x={"User-Agent":`claude-cli/9.9.9 (external, sdk-cli)`};'
              'fg={"User-Agent":`claude-cli/3.0.1 (external, cli)`,Authorization:`Bearer $TOKEN$`,'
              '"Content-Type":`application/json`,"anthropic-beta":`oauth-2030-01-01`},'
              'mg=`https://chatgpt.com/backend-api/wham/usage`,'
              'gg=`https://chatgpt.com/backend-api/wham/rate-limit-reset-credits`,'
              'vg={Authorization:`Bearer $TOKEN$`,"Content-Type":`application/json`,"User-Agent":`codex-tui/1.2.3 (Linux; x86_64)`},'
              'h={...t,Accept:`application/json`,"OpenAI-Beta":`codex-2`,Originator:`Codex Test`},'
              'yN=`/api/oauth/usage?skip_spend=1&cedar_ember=1`;')
PANEL_GRANTS_URL = "https://api.anthropic.com/api/oauth/usage?skip_spend=1&cedar_ember=1"


class QuotaTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.key = Path(self.tmp.name) / "management-key"
        self.key.write_text("test-management-key")
        self.key.chmod(0o600)
        self.calls = []
        self.legacy = False
        self.bad_auth = False
        self.upstream_status = 200
        self.upstream_delay = 0
        self.grants_status = 200
        self.panel_requests = 0
        self.credits_status = 200
        self.panel_status = 200
        self.panel_html = PANEL_HTML
        self.files = [
            {"provider": "codex", "name": "codex.json", "auth_index": "a", "account_id": "account-a"},
            {"provider": "claude", "name": "claude.json", "auth_index": "b"},
            {"provider": "codex", "name": "disabled.json", "auth_index": "c", "disabled": True},
            {"provider": "gemini", "name": "gemini.json", "auth_index": "d"},
        ]
        case = self

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, *args):
                pass

            def reply(self, status, data):
                self.send_response(status)
                self.send_header("Content-Type", "application/json")
                self.end_headers()
                self.wfile.write(json.dumps(data).encode())

            def do_GET(self):
                if self.path == "/management.html":
                    case.panel_requests += 1
                    self.send_response(case.panel_status)
                    self.end_headers()
                    self.wfile.write(case.panel_html.encode())
                    return
                case.calls.append((self.path, None, self.headers.get("Authorization")))
                if case.bad_auth:
                    self.reply(401, {"error": "invalid management key"})
                elif case.legacy and self.path.startswith("/v8/"):
                    self.reply(404, {})
                else:
                    self.reply(200, {"files": case.files})

            def do_POST(self):
                body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
                case.calls.append((self.path, body, self.headers.get("Authorization")))
                time.sleep(case.upstream_delay)
                if body["url"] == usage.CODEX_CREDITS_URL:
                    self.reply(200, {"status_code": case.credits_status, "body": json.dumps({
                        "credits": [{"reset_type": "codex_rate_limits", "status": "available",
                                     "expires_at": "2030-02-01T00:00:00Z"},
                                    {"reset_type": "codex_rate_limits", "status": "available",
                                     "expires_at": "2030-01-20T00:00:00Z"},
                                    {"reset_type": "codex_rate_limits", "status": "redeemed",
                                     "expires_at": "2030-01-10T00:00:00Z"}],
                        "available_count": 2})})
                    return
                if body["authIndex"] == "a":
                    payload = {"plan_type": "plus", "rate_limit": {
                        "primary_window": {"used_percent": 84, "limit_window_seconds": 18000,
                                           "reset_at": 2000000000},
                        "secondary_window": {"used_percent": 19, "limit_window_seconds": 604800,
                                             "reset_at": 2000100000}},
                               "rate_limit_reset_credits": {"available_count": 2, "applicable_available_count": 0}}
                elif "cedar_ember=" in body["url"]:
                    self.reply(200, {"status_code": case.grants_status, "body": json.dumps({
                        "cedar_ember": {"eligible": True, "grants": [
                            {"id": "launch", "resets_total": 1, "resets_left": 1,
                             "ends_at": "2030-01-05T00:00:00+00:00", "paused": False}]}})})
                    return
                else:
                    payload = {"five_hour": {"utilization": 11, "resets_at": "2030-01-01T00:00:00Z"},
                               "seven_day": {"utilization": 2, "resets_at": "2030-01-07T00:00:00Z"}}
                self.reply(200, {"status_code": case.upstream_status, "body": json.dumps(payload)})

        self.server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        self.thread.start()
        self.url = "http://127.0.0.1:" + str(self.server.server_port)

    def tearDown(self):
        self.server.shutdown()
        self.server.server_close()
        self.thread.join()
        self.tmp.cleanup()

    def invoke(self, *flags):
        with patch.object(usage, "CACHE_DIR", self.tmp.name), patch.object(
                usage, "CACHE_FILE", str(Path(self.tmp.name) / "cache.json")), patch.object(
                usage, "PANEL_PROFILE_FILE", str(Path(self.tmp.name) / "panel.json")), patch.object(
                usage, "CREDITS_FILE", str(Path(self.tmp.name) / "credits.json")), patch.object(
                usage, "CLAUDE_GRANTS_URL", usage.CLAUDE_GRANTS_URL), patch.object(
                usage, "CLAUDE_HEADERS", usage.CLAUDE_HEADERS), patch(
                "sys.argv", ["fetch_usage.py", *flags]), contextlib.redirect_stdout(io.StringIO()) as out:
            usage.main()
            return json.loads(out.getvalue())

    def remote(self, *flags):
        return self.invoke("--no-claude", "--no-codex", "--no-gemini", "--proxy-url", self.url,
                           "--proxy-key-file", str(self.key), *flags)

    def usage_reads(self):
        return [b["authIndex"] for _, b, _ in self.calls if b and b["url"] in (usage.CLAUDE_USAGE_URL, usage.CODEX_USAGE_URL)]

    def edit_cache(self, change):
        cache = Path(self.tmp.name) / "cache.json"
        data = json.loads(cache.read_text())
        for entry in data.values():
            change(entry)
        cache.write_text(json.dumps(data))

    def test_v8_accounts_quotas_and_token_substitution(self):
        providers = self.remote()["providers"]
        self.assertEqual(len(providers), 2)
        self.assertTrue(all(p["ok"] for p in providers))
        self.assertEqual(providers[0]["windows"][0]["usedPercent"], 84)
        self.assertEqual(providers[1]["windows"][1]["usedPercent"], 2)
        self.assertEqual(providers[0]["plan"], "Plus")
        self.assertNotIn("codex.json", providers[0]["name"])
        self.assertEqual(providers[0]["accountLabel"], "codex.json")
        for path, body, auth in self.calls:
            self.assertEqual(auth, "Bearer test-management-key")
            if body:
                self.assertEqual(path, "/v8/management/requests/api-call")
                self.assertEqual(body["method"], "GET")
                self.assertEqual(body["header"]["Authorization"], "Bearer $TOKEN$")
                if body["authIndex"] == "a":
                    self.assertEqual(body["header"]["Chatgpt-Account-Id"], "account-a")
        self.assertNotIn("test-management-key", json.dumps(providers))
        self.assertNotIn("test-management-key", (Path(self.tmp.name) / "cache.json").read_text())

    def test_legacy_fallback_uses_legacy_paths(self):
        self.legacy = True
        self.assertTrue(all(p["ok"] for p in self.remote()["providers"]))
        paths = [c[0] for c in self.calls]
        self.assertIn("/v0/management/auth-files", paths)
        self.assertIn("/v0/management/api-call", paths)

    def test_rejected_key_does_not_retry_legacy(self):
        self.bad_auth = True
        p = self.remote()["providers"][0]
        self.assertEqual(p["errorCode"], "proxy_invalid_key")
        self.assertEqual(len(self.calls), 1)

    def test_account_failure_shows_cached_quota(self):
        before = self.remote()["providers"]
        self.upstream_status = 503
        after = self.remote()["providers"]
        self.assertTrue(all(p["stale"] and not p["ok"] for p in after))
        self.assertEqual(before[0]["windows"], after[0]["windows"])

    def test_recent_result_is_reused_only_with_max_age(self):
        before = self.remote("--max-age", "60")["providers"]
        after = self.remote("--max-age", "60")["providers"]
        self.assertEqual(sorted(self.usage_reads()), ["a", "b"])
        self.assertEqual(before, after)
        self.assertTrue(all(p["ok"] and not p["stale"] for p in after))
        # The refresh button passes no --max-age.
        self.remote()
        self.assertEqual(sorted(self.usage_reads()), ["a", "a", "b", "b"])

    def two_instances(self):
        self.upstream_delay = 0.3
        script = Path(__file__).resolve().parents[1] / "package/contents/code/fetch_usage.py"
        env = dict(os.environ, HOME=self.tmp.name, XDG_CACHE_HOME=self.tmp.name)
        running = [subprocess.Popen(
            [sys.executable, "-I", "-B", str(script), "--no-claude", "--no-codex", "--no-gemini", "--proxy-url", self.url,
             "--proxy-key-file", str(self.key), "--max-age", "60"], env=env, stdout=subprocess.PIPE) for _ in range(2)]
        return [json.loads(p.communicate(timeout=30)[0]) for p in running]

    def test_two_instances_at_once_ask_each_account_once(self):
        outputs = self.two_instances()
        self.assertEqual(sorted(self.usage_reads()), ["a", "b"])
        self.assertEqual(outputs[0]["providers"], outputs[1]["providers"])
        self.assertTrue(all(p["ok"] and p["windows"] for p in outputs[0]["providers"]))

    def test_result_is_not_reused_when_old_undated_or_reset_since(self):
        def set_time(value):
            return lambda entry: entry.update(fetchedAt=value)
        self.remote("--max-age", "60")
        for i, change in enumerate((
                set_time(usage.iso_from_epoch(time.time() - 61)),
                set_time(usage.iso_from_epoch(time.time() + 3600)),
                set_time("yesterday"),
                set_time(None),
                lambda entry: entry.pop("fetchedAt"),
                lambda entry: entry.update(windows=["broken"]),
                lambda entry: entry["windows"][0].update(resetsAt=usage.iso_from_epoch(time.time() - 1))), 2):
            self.edit_cache(change)
            self.assertTrue(all(p["ok"] for p in self.remote("--max-age", "60")["providers"]))
            self.assertEqual(len(self.usage_reads()), 2 * i)

    def test_output_time_is_that_of_the_oldest_live_result(self):
        self.remote("--max-age", "60")
        ages = iter((20, 40))
        self.edit_cache(lambda entry: entry.update(fetchedAt=usage.iso_from_epoch(time.time() - next(ages))))
        reused = self.remote("--max-age", "60")
        self.assertEqual(reused["fetchedAt"], min(p["fetchedAt"] for p in reused["providers"]))
        self.assertAlmostEqual(time.time() - usage.parse_utc(reused["fetchedAt"]).timestamp(), 40, delta=5)
        # Old numbers after a failed read are marked stale and do not count.
        self.upstream_status = 503
        failed = self.remote()
        self.assertTrue(all(p["stale"] for p in failed["providers"]))
        self.assertAlmostEqual(time.time() - usage.parse_utc(failed["fetchedAt"]).timestamp(), 0, delta=5)

    def test_recent_result_is_not_reused_for_another_local_login(self):
        home = Path(self.tmp.name)
        t3 = home / "acp_token.json"
        logins = {"claude": home / "credentials.json", "codex": home / "auth.json", "gemini": home / "oauth_creds.json"}
        reads = []

        def source(pid):
            def read():
                if not logins[pid].exists():
                    raise usage.FetchError(pid + "_no_login")
                reads.append(pid)
                return {"plan": "Plan %d" % len(reads), "windows": []}
            return read

        def poll(*flags):
            reads.clear()
            with patch.object(usage, "CLAUDE_CREDS", str(logins["claude"])), \
                    patch.object(usage, "CODEX_AUTH", str(logins["codex"])), \
                    patch.object(usage, "GEMINI_CREDS", str(logins["gemini"])), \
                    patch.object(usage, "T3_ANTIGRAVITY_GLOB", str(t3)), \
                    patch.object(usage, "PROVIDERS", [(pid, pid, source(pid)) for pid in logins]):
                return self.invoke("--max-age", "60", *flags)["providers"]

        for account in ("one", "two"):
            for path in logins.values():
                path.write_text(json.dumps({"token": "invented-" + account}))
            first = poll()
            self.assertEqual(sorted(reads), sorted(logins))
            self.assertEqual(poll(), first)
            self.assertEqual(reads, [])
            self.assertFalse(any("login" in p for p in first))
        t3.write_text(json.dumps({"client_id": "id", "client_secret": "invented", "refresh_token": "invented-three"}))
        poll()
        self.assertEqual(reads, ["gemini"])
        logins["claude"].unlink()
        signed_out = poll()[0]
        self.assertEqual((signed_out["ok"], signed_out["errorCode"]), (False, "claude_no_login"))
        self.assertNotIn("invented", (home / "cache.json").read_text())

    def test_failed_read_is_not_reused_as_live(self):
        self.remote("--max-age", "60")
        self.edit_cache(lambda entry: entry.update(fetchedAt=usage.iso_from_epoch(time.time() - 61)))
        self.upstream_status = 503
        for _ in range(2):
            self.assertTrue(all(p["stale"] and not p["ok"] for p in self.remote("--max-age", "60")["providers"]))
        self.assertEqual(len(self.usage_reads()), 6)

    def test_two_instances_at_once_share_a_failure(self):
        self.upstream_status = 429
        for reads in (["a", "b"], ["a", "a", "b", "b"]):
            outputs = self.two_instances()
            self.assertEqual(sorted(self.usage_reads()), reads)
            self.assertEqual(outputs[0]["providers"], outputs[1]["providers"])
            self.assertEqual({(p["ok"], p["errorCode"], p["errorDetail"]) for p in outputs[0]["providers"]},
                             {(False, "http", "429")})

    def test_shared_accounts_are_read_in_parallel(self):
        together = threading.Barrier(17)

        def read():
            together.wait(timeout=5)
            return {"plan": None, "windows": []}
        with patch.object(usage, "CACHE_DIR", self.tmp.name), patch.object(
                usage, "CACHE_FILE", str(Path(self.tmp.name) / "cache.json")), usage.ThreadPoolExecutor(17) as pool:
            results = list(pool.map(lambda n: usage.run(("proxy:%d" % n, "", read), 60), range(17)))
        self.assertEqual({error for _, _, _, error in results}, {None})

    def test_max_age_without_a_usable_cache_dir_still_asks_once(self):
        def broken(name):
            raise PermissionError(13, "denied")
        with patch.object(usage, "credits_lock", broken):
            self.assertTrue(all(p["ok"] and p["windows"] for p in self.remote("--max-age", "60")["providers"]))
        self.assertEqual(sorted(self.usage_reads()), ["a", "b"])

    def test_network_error_under_the_lock_is_reported_once(self):
        reads = []

        def unreachable():
            reads.append(1)
            raise usage.urllib.error.URLError("no route")
        with patch.object(usage, "PROVIDERS", [("claude", "Claude", unreachable)]):
            p = self.invoke("--max-age", "60")["providers"][0]
        self.assertEqual((p["errorCode"], p["errorDetail"], len(reads)), ("network", "no route", 1))

    def test_no_sources_does_not_use_cached_providers_or_local_auth(self):
        self.remote()
        with patch.object(usage, "PROVIDERS", [("claude", "Claude", lambda: self.fail("disabled")),
                                               ("codex", "Codex", lambda: self.fail("disabled")),
                                               ("gemini", "Gemini", lambda: self.fail("disabled"))]):
            self.assertEqual(self.invoke("--no-claude", "--no-codex", "--no-gemini")["providers"], [])

    def test_replaced_credential_does_not_inherit_old_quota(self):
        self.remote()
        self.files[0]["account_id"] = "replacement-account"
        self.files[0]["email"] = "replacement@example.invalid"
        self.upstream_status = 503
        p = self.remote()["providers"][0]
        self.assertFalse(p["stale"])
        self.assertEqual(p["windows"], [])

    def test_account_email_is_not_in_default_titles(self):
        self.files[0]["email"] = "test@example.invalid"
        providers = self.remote()["providers"]
        self.assertNotIn("test@example.invalid", providers[0]["name"])
        self.assertEqual(providers[0]["accountLabel"], "test@example.invalid")
        self.assertNotIn("test@example.invalid", (Path(self.tmp.name) / "cache.json").read_text())

    def test_first_quota_failure_can_still_reveal_account(self):
        self.files[0]["email"] = "failed@example.invalid"
        self.upstream_status = 401
        p = self.remote()["providers"][0]
        self.assertFalse(p["ok"])
        self.assertEqual(p["windows"], [])
        self.assertEqual(p["accountLabel"], "failed@example.invalid")
        self.assertEqual(p["accountProvider"], "Codex")
        self.assertNotIn("failed@example.invalid", p["name"])

    def test_private_key_file_required_before_network_request(self):
        self.key.chmod(0o644)
        self.assertEqual(self.remote()["providers"][0]["errorCode"], "proxy_key_permissions")
        self.assertEqual(self.calls, [])

    def test_empty_account_list_explained(self):
        self.files = []
        self.assertEqual(self.remote()["providers"][0]["errorCode"], "proxy_no_accounts")

    def test_cache_identity_changes_with_key_and_server(self):
        first, _ = usage.proxy_entries(self.url, str(self.key))
        self.key.write_text("second-test-key")
        second, _ = usage.proxy_entries(self.url, str(self.key))
        self.assertNotEqual(first, second)

    def test_panel_url_normalization_and_credentials_rejection(self):
        self.assertEqual(usage.proxy_base(self.url + "/management.html#/quota"), self.url)
        self.assertEqual(usage.proxy_base(self.url + "/v8/management/"), self.url)
        for url in ("file:///etc/passwd", "http://user:password@localhost", "", "http://localhost:bad"):
            with self.assertRaises(usage.FetchError):
                usage.proxy_base(url)

    def test_monthly_additional_and_model_scoped_windows(self):
        windows = usage.codex_windows({"additional_rate_limits": [{"limit_name": "Spark", "rate_limit": {
            "secondary_window": {"used_percent": 25, "limit_window_seconds": 2592000, "reset_at": 2000000000}}}]})
        self.assertEqual((windows[0]["key"], windows[0]["model"]), ("monthly", "Spark"))
        windows = usage.claude_windows({"seven_day_opus": {"utilization": 20}})
        self.assertEqual((windows[0]["key"], windows[0]["model"]), ("weekly_scoped", "Opus"))

    def test_codex_reset_credits(self):
        providers = {p["name"].split(" ")[0]: p for p in self.remote()["providers"]}
        self.assertEqual((providers["Codex"]["resetCredits"], providers["Codex"]["resetCreditsEndAt"]),
                         (2, "2030-01-20T00:00:00+00:00"))
        self.assertEqual((providers["Claude"]["resetCredits"], providers["Claude"]["resetCreditsEndAt"]),
                         (1, "2030-01-05T00:00:00+00:00"))
        claude_calls = [body for _, body, _ in self.calls if body and "anthropic" in body["url"]]
        self.assertEqual([c["url"] for c in claude_calls],
                         [usage.CLAUDE_USAGE_URL, PANEL_GRANTS_URL])
        for call in claude_calls:
            self.assertEqual(call["method"], "GET")
            self.assertEqual(call["header"]["User-Agent"], "claude-cli/3.0.1 (external, cli)")

    def test_claude_requests_copy_panel_headers(self):
        self.remote()
        usage_call, grants_call = [body for _, body, _ in self.calls if body and "anthropic" in body["url"]]
        panel = {"User-Agent": "claude-cli/3.0.1 (external, cli)", "Authorization": "Bearer $TOKEN$",
                 "Content-Type": "application/json", "anthropic-beta": "oauth-2030-01-01"}
        self.assertEqual(usage_call["header"], dict(panel, Accept="application/json"))
        self.assertEqual(grants_call["header"], panel)

    def test_codex_requests_copy_panel_headers(self):
        self.remote()
        usage_call, credits_call = [body for _, body, _ in self.calls if body and "chatgpt.com" in body["url"]]
        panel = {"Authorization": "Bearer $TOKEN$", "Content-Type": "application/json",
                 "User-Agent": "codex-tui/1.2.3 (Linux; x86_64)", "Chatgpt-Account-Id": "account-a"}
        self.assertEqual((usage_call["url"], usage_call["header"]), (usage.CODEX_USAGE_URL, panel))
        self.assertEqual((credits_call["url"], credits_call["method"]), (usage.CODEX_CREDITS_URL, "GET"))
        self.assertEqual(credits_call["header"], dict(panel, Accept="application/json",
                                                      **{"OpenAI-Beta": "codex-2", "Originator": "Codex Test"}))

    def test_failed_codex_credit_read_keeps_usage_count(self):
        self.credits_status = 500
        codex = next(p for p in self.remote()["providers"] if p["name"].startswith("Codex"))
        self.assertTrue(codex["ok"])
        self.assertEqual((codex["resetCredits"], codex["resetCreditsEndAt"]), (2, None))

    def test_credits_read_once_an_hour(self):
        self.remote()
        self.grants_status = 429
        self.credits_status = 429
        providers = {p["name"].split(" ")[0]: p for p in self.remote()["providers"]}
        credit_urls = [b["url"] for _, b, _ in self.calls if b and b["url"] in (PANEL_GRANTS_URL, usage.CODEX_CREDITS_URL)]
        self.assertEqual(len(credit_urls), 2)
        self.assertEqual((providers["Claude"]["resetCredits"], providers["Codex"]["resetCreditsEndAt"]),
                         (1, "2030-01-20T00:00:00+00:00"))
        cache = Path(self.tmp.name) / "credits.json"
        data = json.loads(cache.read_text())
        for entry in data.values():
            entry["checkedAt"] = 0
        cache.write_text(json.dumps(data))
        providers = {p["name"].split(" ")[0]: p for p in self.remote()["providers"]}
        credit_urls = [b["url"] for _, b, _ in self.calls if b and b["url"] in (PANEL_GRANTS_URL, usage.CODEX_CREDITS_URL)]
        self.assertEqual(len(credit_urls), 4)
        # A rate limited read keeps the last good result.
        self.assertEqual(providers["Claude"]["resetCredits"], 1)

    def test_unreachable_panel_is_not_flagged(self):
        self.panel_status = 404
        providers = self.remote()["providers"]
        self.assertTrue(all("panelChanged" not in p for p in providers))
        self.remote()
        self.assertEqual(self.panel_requests, 1)

    def test_unusable_credit_lock_keeps_usage(self):
        def broken(name):
            raise PermissionError(13, "denied")
        with patch.object(usage, "credits_lock", broken):
            providers = self.remote()["providers"]
        self.assertTrue(all(p["ok"] and p["windows"] and p["resetCredits"] in (None, 2) for p in providers))
        self.assertFalse([b for _, b, _ in self.calls if b and b["url"] in (PANEL_GRANTS_URL, usage.CODEX_CREDITS_URL)])

    def test_unreachable_flagged_panel_waits_an_hour(self):
        self.panel_html = "nothing recognisable"
        self.remote()
        cache = Path(self.tmp.name) / "panel.json"
        data = json.loads(cache.read_text())
        for entry in data.values():
            entry["checkedAt"] -= usage.PANEL_RETRY + 1
        cache.write_text(json.dumps(data))
        self.panel_status = 404
        providers = self.remote()["providers"]
        self.remote()
        self.assertEqual(self.panel_requests, 2)
        self.assertTrue(all(p.get("panelChanged") for p in providers))

    def test_panel_without_skip_spend_is_rejected(self):
        self.assertIsNotNone(usage.parse_panel(PANEL_HTML))
        self.assertIsNone(usage.parse_panel(PANEL_HTML.replace("skip_spend=1&", "")))
        self.assertIsNone(usage.parse_panel(PANEL_HTML.replace("skip_spend=1", "skip_spend=0")))
        for query in ("skip_spend=1&skip_spend=0", "skip_spend=0&skip_spend=1", "skip_spend=1&spend=1"):
            self.assertIsNone(usage.parse_panel(PANEL_HTML.replace("skip_spend=1&cedar_ember=1", "cedar_ember=1&" + query)))
        self.assertIsNone(usage.parse_panel(PANEL_HTML.replace("wham/rate-limit-reset-credits`", "wham/other`")))

    def test_tampered_cached_profile_is_ignored(self):
        profile = usage.parse_panel(PANEL_HTML)
        for bad in (dict(profile, claudeGrantsUrl="https://evil.invalid/api/oauth/usage?cedar_ember=1&skip_spend=1"),
                    dict(profile, claudeHeaders=dict(profile["claudeHeaders"], **{"User-Agent": "claude-cli/1 (x)\r\nX: y"})),
                    dict(profile, codexHeaders="x"), {}):
            self.assertIsNone(usage.valid_profile(bad))
        (Path(self.tmp.name) / "panel.json").write_text(json.dumps({self.url: {
            "checkedAt": "soon", "changed": False,
            "profile": dict(profile, claudeGrantsUrl="https://evil.invalid/api/oauth/usage?cedar_ember=1&skip_spend=1")}}))
        self.remote()
        self.assertEqual(self.panel_requests, 1)
        urls = [b["url"] for _, b, _ in self.calls if b]
        self.assertNotIn("https://evil.invalid/api/oauth/usage?cedar_ember=1&skip_spend=1", urls)
        self.assertIn(PANEL_GRANTS_URL, urls)

    def test_changed_panel_falls_back_and_is_flagged(self):
        self.panel_html = "nothing recognisable"
        providers = self.remote()["providers"]
        claude = next(p for p in providers if p["name"].startswith("Claude"))
        codex = next(p for p in providers if p["name"].startswith("Codex"))
        self.assertTrue(claude["panelChanged"] and codex["panelChanged"])
        grants_call = [b for _, b, _ in self.calls if b and "cedar_ember" in b["url"]][0]
        self.assertEqual(grants_call["url"], usage.CLAUDE_GRANTS_URL)
        self.assertEqual(grants_call["header"]["User-Agent"], usage.CLAUDE_HEADERS["User-Agent"])

    def test_panel_read_once_a_day_and_last_good_kept(self):
        self.remote()
        self.panel_html = "nothing recognisable"
        claude = next(p for p in self.remote()["providers"] if p["name"].startswith("Claude"))
        self.assertEqual(self.panel_requests, 1)
        self.assertNotIn("panelChanged", claude)
        cache = Path(self.tmp.name) / "panel.json"
        data = json.loads(cache.read_text())
        for entry in data.values():
            entry["checkedAt"] = 0
        cache.write_text(json.dumps(data))
        claude = next(p for p in self.remote()["providers"] if p["name"].startswith("Claude"))
        self.assertEqual(self.panel_requests, 2)
        self.assertTrue(claude["panelChanged"])
        grants_call = [b for _, b, _ in self.calls if b and "cedar_ember" in b["url"]][-1]
        self.assertEqual(grants_call["header"]["User-Agent"], "claude-cli/3.0.1 (external, cli)")

    def test_parse_panel_needs_unique_values(self):
        self.assertIsNone(usage.parse_panel('a={"User-Agent":`claude-cli/1.0 (external, cli)`,"Content-Type":`application/json`,'
                                            '"anthropic-beta":`oauth-1`},b={"User-Agent":`claude-cli/2.0 (external, cli)`,'
                                            '"Content-Type":`application/json`,"anthropic-beta":`oauth-2`};'
                                            'c=`/api/oauth/usage?cedar_ember=1`'))
        self.assertIsNone(usage.parse_panel('{"User-Agent":`claude-cli/1.0 (x)\r\nX: y`,"Content-Type":`application/json`,'
                                            '"anthropic-beta":`oauth-1`};`/api/oauth/usage?cedar_ember=1`'))

    def test_grant_transport_error_keeps_claude_usage(self):
        real = usage.proxy_request
        def flaky(base, key, path, body=None):
            if body and "cedar_ember=" in body["url"]:
                raise usage.urllib.error.URLError("timed out")
            return real(base, key, path, body)
        with patch.object(usage, "proxy_request", flaky):
            claude = next(p for p in self.remote()["providers"] if p["name"].startswith("Claude"))
        self.assertTrue(claude["ok"])
        self.assertIsNone(claude["resetCredits"])

    def test_direct_claude_grant_failure_keeps_usage(self):
        import http.client
        creds = Path(self.tmp.name) / "creds.json"
        creds.write_text(json.dumps({"claudeAiOauth": {"accessToken": "t", "expiresAt": 4102444800000}}))
        sent = []
        def fake(url, headers, body=None):
            sent.append((url, headers))
            if "cedar_ember=1" in url:
                raise http.client.IncompleteRead(b"")
            return {"five_hour": {"utilization": 5, "resets_at": "2030-01-01T00:00:00Z"}}
        with patch.object(usage, "CLAUDE_CREDS", str(creds)), patch.object(usage, "http_json", fake), patch.object(
                usage, "CACHE_DIR", self.tmp.name), patch.object(usage, "CREDITS_FILE", str(Path(self.tmp.name) / "c.json")):
            result = usage.fetch_claude()
        self.assertEqual(len(result["windows"]), 1)
        self.assertIsNone(result["resetCredits"])
        self.assertEqual([u for u, _ in sent], [usage.CLAUDE_USAGE_URL, usage.CLAUDE_GRANTS_URL])
        self.assertEqual(sent[1][1]["User-Agent"], "claude-cli/2.1.280 (external, cli)")

    def test_failed_grant_read_keeps_claude_usage(self):
        self.grants_status = 500
        claude = next(p for p in self.remote()["providers"] if p["name"].startswith("Claude"))
        self.assertTrue(claude["ok"])
        self.assertEqual(len(claude["windows"]), 2)
        self.assertIsNone(claude["resetCredits"])
        for data in ({}, {"rate_limit_reset_credits": None}, {"rate_limit_reset_credits": {"available_count": "2"}},
                     {"rate_limit_reset_credits": {"available_count": -1}}):
            self.assertIsNone(usage.codex_reset_credits(data)["resetCredits"])

    def test_claude_reset_grants_skip_unusable(self):
        def grant(**kw):
            return dict({"resets_left": 1, "ends_at": "2030-01-05T00:00:00+00:00", "paused": False}, **kw)
        count = lambda grants: usage.claude_reset_credits({"cedar_ember": {"grants": grants}})["resetCredits"]
        self.assertEqual(count([grant(), grant(resets_left=2, ends_at=None), grant(ends_at="2030-01-05T00:00:00")]), 4)
        for bad in ([], [grant(paused=True)], [grant(resets_left=0)], [grant(ends_at="2000-01-01T00:00:00+00:00")],
                    [grant(ends_at="garbage")], [grant(starts_at="2030-01-01T00:00:00+00:00")], [grant(resets_left=True)], ["x"]):
            self.assertIsNone(count(bad))
        self.assertIsNone(usage.claude_reset_credits({"cedar_ember": {"eligible": False}})["resetCredits"])
        self.assertIsNone(usage.claude_reset_credits({"cedar_ember": "enabled"})["resetCredits"])
        self.assertIsNone(usage.codex_reset_credits({"rate_limit_reset_credits": [1]})["resetCredits"])
        self.assertIsNone(usage.codex_credits_or_usage(None, {"rate_limit_reset_credits": {"available_count": 0}})["resetCredits"])
        # The credits endpoint saying 0 wins over the usage count, as in the panel.
        zero = usage.codex_reset_credits({}, {"available_count": 0, "credits": []})
        self.assertIsNone(usage.codex_credits_or_usage(zero, {"rate_limit_reset_credits": {"available_count": 2}})["resetCredits"])
        expired = usage.expire_reset_credits({"resetCredits": 1, "resetCreditsEndAt": "2000-01-01T00:00:00+00:00"})
        self.assertIsNone(expired["resetCredits"])

    def test_redirect_handler_refuses_bearer_forwarding(self):
        with self.assertRaises(usage.urllib.error.HTTPError) as caught:
            usage.NoRedirect().redirect_request(usage.urllib.request.Request(self.url), None,
                                                302, "redirect", {}, "https://other.invalid")
        caught.exception.close()

    def test_gemini_t3_antigravity_quota_and_plan(self):
        acp_dir = Path(self.tmp.name) / "providers" / "antigravity" / "abc" / "antigravity-acp"
        acp_dir.mkdir(parents=True)
        (acp_dir / "acp_token.json").write_text(json.dumps({
            "client_id": "cid", "client_secret": "csec", "refresh_token": "rtok",
            "token_uri": "https://oauth2.googleapis.com/token", "project_id": "aicode-consumers",
        }))
        calls = []

        def fake_form(url, headers, params):
            calls.append(("form", url, params))
            return {"access_token": "atok"}

        def fake_json(url, headers, body=None):
            calls.append(("json", url, body))
            if url.endswith(":loadCodeAssist"):
                return {"paidTier": {"id": "g1-pro-tier", "name": "Google AI Pro"},
                        "cloudaicompanionProject": "aicode-consumers"}
            if url.endswith(":retrieveUserQuotaSummary"):
                return {"groups": [
                    {"displayName": "Gemini Models", "buckets": [
                        {"bucketId": "gemini-weekly", "window": "weekly", "remainingFraction": 0.95, "resetTime": "2030-01-08T00:00:00Z"},
                        {"bucketId": "gemini-5h", "window": "5h", "remainingFraction": 0.8, "resetTime": "2030-01-01T05:00:00Z"},
                    ]},
                    {"displayName": "Gemini 4 Argon", "buckets": [
                        {"bucketId": "argon-weekly", "window": "weekly", "remainingFraction": 1.0, "resetTime": "2030-01-08T00:00:00Z"},
                    ]},
                    {"displayName": "Claude and GPT models", "buckets": [
                        {"bucketId": "3p-weekly", "window": "weekly", "remainingFraction": 1.0, "resetTime": "2030-01-08T00:00:00Z"},
                        {"bucketId": "3p-5h", "window": "5h", "remainingFraction": 0.9, "resetTime": "2030-01-01T05:00:00Z"},
                    ]},
                ]}
            self.fail("unexpected fallback url: " + url)

        with patch.object(usage, "T3_ANTIGRAVITY_GLOB", str(Path(self.tmp.name) / "providers/antigravity/*/antigravity-acp/acp_token.json")), \
                patch.object(usage, "http_form", fake_form), patch.object(usage, "http_json", fake_json):
            res = usage.fetch_gemini()
        self.assertEqual(res["plan"], "AI Pro")
        self.assertEqual([(w["key"], w["model"], round(w["usedPercent"]), bool(w.get("secondary"))) for w in res["windows"]], [
            ("session", None, 20, False),
            ("weekly", None, 5, False),
            ("weekly", "Gemini 4 Argon", 0, True),
            ("session", "Claude & GPT", 10, True),
            ("weekly", "Claude & GPT", 0, True),
        ])

    def test_gemini_summary_without_gemini_group_uses_per_model_quota(self):
        acp_dir = Path(self.tmp.name) / "providers" / "antigravity" / "abc" / "antigravity-acp"
        acp_dir.mkdir(parents=True)
        (acp_dir / "acp_token.json").write_text(json.dumps({
            "client_id": "cid", "client_secret": "csec", "refresh_token": "rtok", "project_id": "p",
        }))

        def fake_json(url, headers, body=None):
            if url.endswith(":loadCodeAssist"):
                return {}
            if url.endswith(":retrieveUserQuotaSummary"):
                return {"groups": [{"displayName": "Claude and GPT models", "buckets": [
                    {"bucketId": "3p-weekly", "window": "weekly", "remainingFraction": 1.0},
                    {"bucketId": "3p-5h", "window": "5h", "remainingFraction": 1.0},
                ]}]}
            if url.endswith(":retrieveUserQuota"):
                return {"buckets": [
                    {"modelId": "gemini-4-neon", "remainingFraction": 0.7, "resetTime": "2020-01-01T00:00:00Z"},
                    {"modelId": "claude-opus-5-5", "remainingFraction": 1.0},
                ]}
            self.fail("unexpected url: " + url)

        with patch.object(usage, "T3_ANTIGRAVITY_GLOB", str(acp_dir / "acp_token.json")), \
                patch.object(usage, "http_form", lambda *a: {"access_token": "atok"}), \
                patch.object(usage, "http_json", fake_json):
            res = usage.fetch_gemini()
        self.assertEqual([(w["key"], w["model"], round(w["usedPercent"]), bool(w.get("secondary"))) for w in res["windows"]], [
            ("session", None, 30, False),
            ("session", "Claude & GPT", 0, True),
            ("weekly", "Claude & GPT", 0, True),
        ])

    def test_gemini_summary_top_level_buckets_and_disabled(self):
        windows = usage.gemini_summary_windows({
            "buckets": [
                {"bucketId": "gemini-5h", "window": "5h", "remainingFraction": 0.6},
                {"bucketId": "gemini-daily", "window": "daily", "remainingFraction": 0.1, "disabled": True},
            ],
            "groups": [{"displayName": "Claude and GPT models", "buckets": [
                {"bucketId": "3p-5h", "window": "5h", "remainingFraction": 1.0},
            ]}],
        })
        self.assertEqual([(w["key"], w["model"], round(w["usedPercent"]), bool(w.get("secondary"))) for w in windows], [
            ("session", None, 40, False),
            ("session", "Claude & GPT", 0, True),
        ])
        # Top-level buckets are ignored when a Gemini group exists, and
        # non-Gemini top-level buckets never count as the Gemini pool.
        windows = usage.gemini_summary_windows({
            "buckets": [{"bucketId": "gemini-5h", "window": "5h", "remainingFraction": 0.6},
                        {"bucketId": "3p-5h", "window": "5h", "remainingFraction": 0.2}],
            "groups": [{"displayName": "Gemini Models", "buckets": [
                {"bucketId": "gemini-5h", "window": "5h", "remainingFraction": 0.5},
            ]}],
        })
        self.assertEqual([(w["key"], w["model"], round(w["usedPercent"])) for w in windows], [("session", None, 50)])

    def test_gemini_summary_kept_when_per_model_quota_fails(self):
        acp_dir = Path(self.tmp.name) / "providers" / "antigravity" / "abc" / "antigravity-acp"
        acp_dir.mkdir(parents=True)
        (acp_dir / "acp_token.json").write_text(json.dumps({
            "client_id": "cid", "client_secret": "csec", "refresh_token": "rtok", "project_id": "p",
        }))

        def fake_json(url, headers, body=None):
            if url.endswith(":loadCodeAssist"):
                return {}
            if url.endswith(":retrieveUserQuotaSummary"):
                return {"groups": [{"displayName": "Claude and GPT models", "buckets": [
                    {"bucketId": "3p-5h", "window": "5h", "remainingFraction": 0.9},
                ]}]}
            raise usage.urllib.error.HTTPError(url, 500, "boom", {}, None)

        with patch.object(usage, "T3_ANTIGRAVITY_GLOB", str(acp_dir / "acp_token.json")), \
                patch.object(usage, "http_form", lambda *a: {"access_token": "atok"}), \
                patch.object(usage, "http_json", fake_json):
            res = usage.fetch_gemini()
        self.assertEqual([(w["key"], w["model"], round(w["usedPercent"])) for w in res["windows"]],
                         [("session", "Claude & GPT", 10)])

    def test_gemini_split_pro_and_flash_windows(self):
        windows = usage.gemini_windows([
            {"modelId": "gemini-2.5-pro", "remainingFraction": 0.4, "resetTime": "2020-01-01T00:00:00Z"},
            {"modelId": "gemini-3-flash", "remainingFraction": 0.9, "resetTime": "2020-01-01T00:00:00Z"},
            {"modelId": "chat_20706", "remainingFraction": 0.0},
        ], default_key="session")
        self.assertEqual([(w["key"], w["model"], round(w["usedPercent"])) for w in windows],
                         [("session", "Pro", 60), ("session", "Flash", 10)])

    def test_gemini_cli_fallback_and_errors(self):
        missing = str(Path(self.tmp.name) / "missing.json")
        with patch.object(usage, "T3_ANTIGRAVITY_GLOB", missing), patch.object(usage, "GEMINI_CREDS", missing):
            with self.assertRaises(usage.FetchError) as err:
                usage.fetch_gemini()
        self.assertEqual(err.exception.code, "gemini_no_login")

        creds = Path(self.tmp.name) / "oauth_creds.json"
        creds.write_text(json.dumps({"access_token": "tok", "expiry_date": 1000}))
        with patch.object(usage, "T3_ANTIGRAVITY_GLOB", missing), patch.object(usage, "GEMINI_CREDS", str(creds)):
            with self.assertRaises(usage.FetchError) as err:
                usage.fetch_gemini()
        self.assertEqual(err.exception.code, "gemini_expired")

        creds.write_text(json.dumps({"access_token": "tok", "expiry_date": 4102444800000}))
        def fake_json(url, headers, body=None):
            if url.endswith(":loadCodeAssist"):
                return {"currentTier": {"id": "free-tier", "name": "Free"}}
            return {"buckets": [{"modelId": "gemini-2.5-flash", "remainingFraction": 0.75}]}
        with patch.object(usage, "T3_ANTIGRAVITY_GLOB", missing), patch.object(usage, "GEMINI_CREDS", str(creds)), \
                patch.object(usage, "http_json", fake_json):
            res = usage.fetch_gemini()
        self.assertEqual(res["plan"], "Free")
        self.assertEqual(res["windows"][0]["key"], "daily")
        self.assertAlmostEqual(res["windows"][0]["usedPercent"], 25.0)

    def test_gemini_token_stats_and_prices(self):
        import sqlite3
        import sys
        from concurrent.futures import ThreadPoolExecutor
        from datetime import date, datetime, timezone
        ts_spec = importlib.util.spec_from_file_location(
            "token_stats", Path(__file__).resolve().parents[1] / "package/contents/code/token_stats.py")
        ts = importlib.util.module_from_spec(ts_spec)
        sys.modules["token_stats"] = ts
        ts_spec.loader.exec_module(ts)

        today_iso = datetime.now(timezone.utc).isoformat().replace("+00:00", "Z")
        chats = Path(self.tmp.name) / "gemini_tmp" / "proj" / "chats"
        chats.mkdir(parents=True)
        (chats / "session-2026-11-20-abc.json").write_text(json.dumps({
            "messages": [{
                "timestamp": today_iso,
                "model": "gemini-3-flash-preview",
                "tokens": {"input": 1000, "output": 100, "cached": 600, "thoughts": 50, "tool": 0, "total": 1150},
            }]
        }))

        db_path = Path(self.tmp.name) / "statev2.sqlite"
        con = sqlite3.connect(db_path)
        con.execute("CREATE TABLE orchestration_v2_projection_runs (thread_id TEXT, ordinal TEXT, provider TEXT, payload_json TEXT)")
        con.execute("CREATE TABLE orchestration_v2_projection_provider_turns (thread_id TEXT, ordinal TEXT, completed_at TEXT, started_at TEXT, payload_json TEXT)")
        con.execute("INSERT INTO orchestration_v2_projection_runs VALUES ('t1', '1', 'antigravity', ?)",
                    (json.dumps({"modelSelection": {"model": "gemini-4-neon"}}),))
        con.execute("INSERT INTO orchestration_v2_projection_provider_turns VALUES ('t1', '1', ?, ?, ?)",
                    (today_iso, today_iso, json.dumps({"turnTokenUsage": {
                        "inputTokens": 2000, "outputTokens": 200, "cachedInputTokens": 500, "cacheCreationTokens": 0}})))
        con.execute("INSERT INTO orchestration_v2_projection_runs VALUES ('t2', '1', 'antigravity', ?)",
                    (json.dumps({"modelSelection": {"model": "claude-opus-5-5"}}),))
        con.execute("INSERT INTO orchestration_v2_projection_provider_turns VALUES ('t2', '1', ?, ?, ?)",
                    (today_iso, today_iso, json.dumps({"turnTokenUsage": {
                        "inputTokens": 9999, "outputTokens": 100, "cachedInputTokens": 0, "cacheCreationTokens": 0}})))
        con.commit()
        con.close()

        empty = str(Path(self.tmp.name) / "empty")
        cache = {"files": {}}
        with patch.object(ts, "CLAUDE_DIR", empty), patch.object(ts, "CODEX_DIRS", [empty]), \
                patch.object(ts, "GEMINI_DIR", str(Path(self.tmp.name) / "gemini_tmp")), \
                patch.object(ts, "T3_STATE_DB", str(db_path)), \
                patch.object(ts, "ProcessPoolExecutor", ThreadPoolExecutor):
            ts.update(cache, date.today())
            # Second update without file changes must not double-count
            ts.update(cache, date.today())

        with patch.object(ts.prices, "_fetch", return_value={}):
            price_of, as_of = ts.prices.load(self.tmp.name)
        summary = ts.summarise(cache, date.today(), price_of, as_of)
        p1 = summary["periods"]["1"]
        self.assertEqual(p1["gemini"], 1150 + 2200)
        models = {m["name"]: m for m in p1["models"]}
        self.assertIn("gemini-3-flash-preview", models)
        self.assertIn("gemini-4-neon", models)
        self.assertNotIn("claude-opus-5-5", models)
        self.assertIsNotNone(models["gemini-3-flash-preview"]["cost"])
        self.assertGreater(p1["cost"]["gemini"], 0)


if __name__ == "__main__":
    unittest.main()
