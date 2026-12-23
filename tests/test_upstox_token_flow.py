#!/usr/bin/env python3
"""
Mocked unit tests for the shared-Upstox-token flow in Final.

These tests extract the REAL token functions from
Both4withcache10_headless.py (via AST, without importing the bot script or
its selenium/upstox dependencies) and exercise them with stubbed network,
OAuth and subprocess layers.

No real Upstox credentials are used and no real token is ever generated,
printed, or invalidated. Run from the Final repo root:
    python -m unittest discover -s tests -v
"""
import ast
import io
import json
import os
import tempfile
import textwrap
import unittest
from contextlib import redirect_stdout
from datetime import datetime, timezone
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
BOT = ROOT / "Both4withcache10_headless.py"
SRC = BOT.read_text(encoding="utf-8")
TREE = ast.parse(SRC)


def extract_func(name, class_name=None):
    """Return source of a top-level (or nested-in-class) function by name."""
    nodes = TREE.body
    if class_name:
        cls = next(n for n in nodes if isinstance(n, ast.ClassDef) and n.name == class_name)
        nodes = cls.body
    node = next(n for n in nodes if isinstance(n, ast.FunctionDef) and n.name == name)
    return textwrap.dedent(ast.get_source_segment(SRC, node))


def load_func(name, globals_dict, class_name=None):
    src = extract_func(name, class_name)
    ns = dict(globals_dict)
    exec(src, ns)  # noqa: S102 - extracting this repo's own audited functions
    return ns[name], ns


class FakeResponse:
    def __init__(self, status_code=200, payload=None, text=""):
        self.status_code = status_code
        self._payload = payload or {}
        self.text = text

    def json(self):
        return self._payload


class TimeoutExc(Exception):
    pass


class RequestExc(Exception):
    pass


class FakeRequests:
    class exceptions:
        Timeout = TimeoutExc
        RequestException = RequestExc


def verify_globals(session):
    return {
        "_get_upstox_session": lambda token: session,
        "requests": FakeRequests,
        "datetime": datetime,
        "_IST": timezone.utc,
        "now_ist": lambda: datetime.now(timezone.utc).replace(tzinfo=None),
    }


class FakeSession:
    """Each .get() returns the next queued response (or raises it)."""
    def __init__(self, queue):
        self.queue = list(queue)
        self.calls = 0

    def get(self, url, timeout=None):
        self.calls += 1
        item = self.queue.pop(0)
        if isinstance(item, BaseException):
            raise item
        return item


def run_quiet(fn, *a, **kw):
    with redirect_stdout(io.StringIO()):
        return fn(*a, **kw)


class VerifyTokenTests(unittest.TestCase):
    def _verify(self, queue):
        fn, _ = load_func("verify_token", verify_globals(FakeSession(queue)))
        return run_quiet(fn, "not-a-jwt")

    def test_200_valid(self):
        r = self._verify([FakeResponse(200, {"data": {"user_name": "u"}})])
        self.assertTrue(r["valid"])
        self.assertEqual(r["state"], "valid")

    def test_401_invalid(self):
        r = self._verify([FakeResponse(401)])
        self.assertFalse(r["valid"])
        self.assertEqual(r["state"], "invalid")

    def test_403_ip_restricted_not_valid(self):
        r = self._verify([FakeResponse(403)])
        self.assertFalse(r["valid"], "403 must NOT be treated as confirmed validity")
        self.assertEqual(r["state"], "ip_restricted")

    def test_500_inconclusive_not_valid(self):
        r = self._verify([FakeResponse(500)])
        self.assertFalse(r["valid"])
        self.assertEqual(r["state"], "inconclusive")

    def test_timeout_inconclusive_not_valid(self):
        r = self._verify([TimeoutExc("slow")])
        self.assertFalse(r["valid"])
        self.assertEqual(r["state"], "inconclusive")

    def test_network_error_inconclusive_not_valid(self):
        r = self._verify([RequestExc("down")])
        self.assertFalse(r["valid"])
        self.assertEqual(r["state"], "inconclusive")


class FakeLogin:
    calls = 0
    token_to_return = "oauth-token-value"

    def __init__(self, **kwargs):
        pass

    def perform_oauth_headless(self):
        FakeLogin.calls += 1
        return FakeLogin.token_to_return


def flow_globals(tmp, verify_map, refreshed=None, hardcoded="secret-token"):
    """Globals for get_upstox_token with stubbed verify/refresh/OAuth."""
    def fake_verify(token, verbose=True):
        return verify_map.get(token, {"valid": False, "state": "invalid", "message": "bad"})

    g = {
        "os": os,
        "USE_HARDCODED_TOKEN": True,
        "HARDCODED_TOKEN": hardcoded,
        "UPSTOX_TOKEN_FILE": "upstox_token.txt",
        "UPSTOX_REFRESH_TOKEN_FILE": "upstox_refresh_token.txt",
        "verify_token": fake_verify,
        "_refresh_upstox_token": lambda: refreshed,
        "UpstoxLogin": FakeLogin,
        "MOBILE_NUMBER": "", "EMAIL": "", "EMAIL_PASSWORD": "", "PASSCODE": "",
        "UPSTOX_API_KEY": "test-key",
    }
    return g


class GetTokenFlowTests(unittest.TestCase):
    def setUp(self):
        FakeLogin.calls = 0
        self._prev_cwd = os.getcwd()
        self.tmp = tempfile.TemporaryDirectory()
        os.chdir(self.tmp.name)

    def tearDown(self):
        os.chdir(self._prev_cwd)
        self.tmp.cleanup()

    def _get(self, g):
        fn, _ = load_func("get_upstox_token", g)
        return run_quiet(fn)

    def test_valid_secret_reused_no_oauth(self):
        g = flow_globals(self.tmp.name,
                         {"secret-token": {"valid": True, "state": "valid", "message": "ok"}})
        self.assertEqual(self._get(g), "secret-token")
        self.assertEqual(FakeLogin.calls, 0)

    def test_expired_secret_falls_back_to_valid_file(self):
        Path("upstox_token.txt").write_text("file-token")
        g = flow_globals(self.tmp.name, {
            "secret-token": {"valid": False, "state": "invalid", "message": "expired"},
            "file-token": {"valid": True, "state": "valid", "message": "ok"},
        })
        self.assertEqual(self._get(g), "file-token")
        self.assertEqual(FakeLogin.calls, 0)

    def test_all_expired_oauth_generates_exactly_once(self):
        g = flow_globals(self.tmp.name, {
            "secret-token": {"valid": False, "state": "invalid", "message": "expired"},
            "oauth-token-value": {"valid": True, "state": "valid", "message": "ok"},
        })
        self.assertEqual(self._get(g), "oauth-token-value")
        self.assertEqual(FakeLogin.calls, 1)

    def test_queued_second_run_reuses_synced_token(self):
        """Simulates serialized runs: run 1 generates + syncs (secret becomes
        the new token); the queued run 2 re-validates the now-current secret
        and generates nothing."""
        vmap = {
            "old-secret": {"valid": False, "state": "invalid", "message": "expired"},
            "oauth-token-value": {"valid": True, "state": "valid", "message": "ok"},
        }
        g1 = flow_globals(self.tmp.name, vmap, hardcoded="old-secret")
        tok1 = self._get(g1)
        self.assertEqual(FakeLogin.calls, 1)
        # Secret synced -> second (queued) run starts with the fresh token.
        g2 = flow_globals(self.tmp.name, vmap, hardcoded=tok1)
        tok2 = self._get(g2)
        self.assertEqual(tok2, tok1)
        self.assertEqual(FakeLogin.calls, 1, "second run must not generate another token")

    def test_ip_restricted_aborts_without_generating(self):
        g = flow_globals(self.tmp.name,
                         {"secret-token": {"valid": False, "state": "ip_restricted", "message": "403"}})
        self.assertIsNone(self._get(g))
        self.assertEqual(FakeLogin.calls, 0)

    def test_inconclusive_aborts_without_generating(self):
        g = flow_globals(self.tmp.name,
                         {"secret-token": {"valid": False, "state": "inconclusive", "message": "net"}})
        self.assertIsNone(self._get(g))
        self.assertEqual(FakeLogin.calls, 0)

    def test_refresh_path_used_after_expiry(self):
        g = flow_globals(self.tmp.name, {
            "secret-token": {"valid": False, "state": "invalid", "message": "expired"},
            "refreshed-token": {"valid": True, "state": "valid", "message": "ok"},
        }, refreshed="refreshed-token")
        self.assertEqual(self._get(g), "refreshed-token")
        self.assertEqual(FakeLogin.calls, 0)


class RefreshAndSyncTests(unittest.TestCase):
    def setUp(self):
        self._prev_cwd = os.getcwd()
        self.tmp = tempfile.TemporaryDirectory()
        os.chdir(self.tmp.name)

    def tearDown(self):
        os.chdir(self._prev_cwd)
        self.tmp.cleanup()

    def test_refresh_uses_env_secret_when_file_missing(self):
        posts = {}

        class FakeResp:
            status_code = 200
            text = ""
            def json(self):
                return {"access_token": "new-access", "refresh_token": "new-refresh"}

        class FakeReq:
            @staticmethod
            def post(url, headers=None, data=None, proxies=None, timeout=None):
                posts.update(data)
                return FakeResp()

        g = {
            "os": os, "requests": FakeReq,
            "UPSTOX_REFRESH_TOKEN_FILE": "upstox_refresh_token.txt",
            "UPSTOX_TOKEN_FILE": "upstox_token.txt",
            "UPSTOX_API_KEY": "k", "UPSTOX_API_SECRET": "s", "UPSTOX_PROXIES": None,
        }
        fn, _ = load_func("_refresh_upstox_token", g)
        with mock.patch.dict(os.environ, {"UPSTOX_REFRESH_TOKEN": "env-refresh"}):
            out = run_quiet(fn)
        self.assertEqual(out, "new-access")
        self.assertEqual(posts.get("refresh_token"), "env-refresh")
        self.assertEqual(posts.get("grant_type"), "refresh_token")
        self.assertEqual(Path("upstox_token.txt").read_text(), "new-access")

    def test_token_needs_sync_only_on_change(self):
        fn, _ = load_func("token_needs_sync", {"HARDCODED_TOKEN": "secret-token"})
        self.assertFalse(fn("secret-token"))
        self.assertFalse(fn("  secret-token  "))
        self.assertTrue(fn("brand-new-token"))
        self.assertFalse(fn(""))

    def test_sync_uses_stdin_never_argv_and_all_four_repos(self):
        calls = []

        class R:
            returncode = 0
            stdout = ""
            stderr = ""

        def fake_run(argv, **kw):
            calls.append((argv, kw))
            return R()

        fn, _ = load_func("sync_token_to_repos", {"os": os})
        with mock.patch.dict(os.environ, {"GH_TOKEN": "x"}), \
                mock.patch("subprocess.run", fake_run):
            run_quiet(fn, "new-token-value")
        self.assertEqual(len(calls), 4)
        repos = [c[0][-1] for c in calls]
        self.assertIn("frzkhn155-ai/luxalgo-upstox-multi-tf", repos)
        self.assertIn("frzkhn155-ai/Final", repos)
        for argv, kw in calls:
            self.assertNotIn("new-token-value", argv, "token must never be in argv")
            self.assertEqual(kw.get("input", "").strip(), "new-token-value")

    def test_sync_noop_without_gh_token(self):
        fn, _ = load_func("sync_token_to_repos", {"os": os})
        with mock.patch.dict(os.environ, {"GH_TOKEN": ""}):
            with mock.patch("subprocess.run") as m:
                run_quiet(fn, "t")
                m.assert_not_called()

    def test_timestamp_file_never_stores_raw_token(self):
        fn, _ = load_func("save_token_timestamp", {
            "os": os, "json": json,
            "TOKEN_TIMESTAMP_FILE": "token_timestamp.json",
            "UPSTOX_TOKEN_FILE": "upstox_token.txt",
            "now_ist": lambda: datetime(2026, 12, 24, 9, 0, 0),
        }, class_name="UpstoxLogin")
        run_quiet(fn, None, "super-secret-token")
        data = json.loads(Path("token_timestamp.json").read_text())
        self.assertNotIn("token", data)
        self.assertNotIn("super-secret-token", Path("token_timestamp.json").read_text())


class WorkflowGuardsTests(unittest.TestCase):
    def _read(self, *candidates):
        for c in candidates:
            p = ROOT / c
            if p.exists():
                return p.read_text(encoding="utf-8")
        return None

    def test_final_workflow_queue_and_no_token_artifacts(self):
        wf = self._read(".github/workflows/trading_bot.yml", "trading_bot.yml")
        self.assertIsNotNone(wf)
        self.assertIn("cancel-in-progress: false", wf)
        self.assertIn("group: upstox-trading-bot", wf)
        self.assertIn("printf %s", wf, "secret sync must feed secrets via stdin")
        self.assertNotIn('--body "$TOKEN_VALUE"', wf, "token must not be passed via argv")
        upload_block = wf[wf.index("Upload trading logs"):]
        self.assertNotIn("\n            *.txt\n", upload_block,
                         "artifact upload must not glob *.txt (would include token files)")

    def test_init_token_never_prints_token(self):
        src = (ROOT / "init_token.py").read_text(encoding="utf-8")
        self.assertNotIn("token[:50]", src)
        self.assertNotIn("{token", src)

    def test_multi_tf_is_pure_consumer(self):
        wf = self._read("..\\luxalgo-upstox-multi-tf\\.github\\workflows\\luxalgo_multi.yml",
                        "../luxalgo-upstox-multi-tf/.github/workflows/luxalgo_multi.yml",
                        "../luxalgo-upstox-multi-tf/luxalgo_multi.yml")
        if wf is None:
            self.skipTest("Multi-TF workflow not present alongside Final checkout")
        self.assertIn("cancel-in-progress: false", wf)
        # Multi-TF must never generate/refresh/sync tokens.
        self.assertNotIn("perform_oauth", wf)
        self.assertNotIn("grant_type", wf)
        self.assertNotIn("gh secret set", wf)
        self.assertNotIn("refresh_token", wf.lower())
        # 403 is a separate fail-safe diagnostic, never treated as valid.
        self.assertIn("403", wf)
        self.assertIn("UDAPI1154", wf)


if __name__ == "__main__":
    unittest.main()
