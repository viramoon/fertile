"""Offline controllable-clock tests for host_setup session TTL, sliding renewal, and setup.js form preservation."""

import http.client
import io
import json
import os
from pathlib import Path
import secrets
import shutil
import subprocess
import sys
from tempfile import TemporaryDirectory
import threading
import unittest
from unittest.mock import patch

REPO = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO / "scripts"))
from host_config import Refused, admin_token, initialize, private_dir  # noqa: E402
from host_setup import (  # noqa: E402
    BACKGROUND_POLL_HEADER,
    DEFAULT_SESSION_TTL_SECONDS,
    MAX_SESSION_TTL_SECONDS,
    SESSION_EXPIRES_IN_HEADER,
    USER_ACTION_HEADER,
    Console,
    Server,
)

API_KEY = secrets.token_urlsafe(32)
LIVE_CHANNEL = {
    "mode": "live",
    "account": "U991002",
    "username": "synthetic-live-user",
    "password": "synthetic-live-pass",
}


class FakeClock:
    def __init__(self, start=1000.0):
        self.now = float(start)

    def __call__(self):
        return self.now

    def advance(self, seconds):
        self.now += seconds
        return self.now


class Terminal(io.StringIO):
    def isatty(self):
        return True


class HostSetupSessionAndFormTests(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(TemporaryDirectory())).resolve()
        for name in ("run", "config", "data/replay"):
            (self.root / name).mkdir(parents=True)
        self.runtime = self.root / "config/runtime.env"
        self.runtime.write_text(
            "FERTILE_MARKET_SOURCE=replay\nFERTILE_ENABLE_STRATEGY_SYNC=0\n",
            encoding="utf-8",
        )
        (self.root / "run/control.lock").touch(mode=0o600)
        self.private = private_dir(self.root / "secrets")
        self.release = self.root / "releases" / ("b" * 40)
        self.release.mkdir(parents=True)
        (self.release / "fertile").symlink_to(REPO)
        initialize(self.private, "initialize", Terminal())
        self.key = admin_token(self.private)

    def start_server(self, *, session_ttl=None, clock=None):
        app = Console(self.root, self.release, session_ttl=session_ttl, clock=clock)
        self.addCleanup(app.strategy.stop)
        server = Server(app, 0)
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()

        def stop():
            server.shutdown()
            server.server_close()
            thread.join(timeout=3)

        self.addCleanup(stop)
        return app, server

    def http_call(self, server, method, path, token, payload=None, extra_headers=None):
        host = f"127.0.0.1:{server.server_port}"
        conn = http.client.HTTPConnection("127.0.0.1", server.server_port, timeout=4)
        headers = {
            "Authorization": "Bearer " + token,
            "Origin": "http://" + host,
        }
        raw = None
        if payload is not None:
            raw = json.dumps(payload)
            headers["Content-Type"] = "application/json"
        if extra_headers:
            headers.update(extra_headers)
        conn.request(method, path, raw, headers)
        response = conn.getresponse()
        body = response.read()
        resp_headers = {k.lower(): v for k, v in response.getheaders()}
        conn.close()
        return response.status, json.loads(body), resp_headers

    def test_default_ttl_is_60_minutes_and_config_range_allows_up_to_86400(self):
        clock = FakeClock(5000.0)
        app = Console(self.root, self.release, clock=clock)
        self.addCleanup(app.strategy.stop)
        self.assertEqual(app.session_ttl, DEFAULT_SESSION_TTL_SECONDS)
        self.assertGreaterEqual(app.session_ttl, 3600)

        # Accepts WEB_ADMIN_SESSION_TTL_SECONDS up to 86400 from runtime.env
        self.runtime.write_text(
            f"FERTILE_MARKET_SOURCE=replay\nWEB_ADMIN_SESSION_TTL_SECONDS={MAX_SESSION_TTL_SECONDS}\n",
            encoding="utf-8",
        )
        app_max = Console(self.root, self.release, clock=clock)
        self.addCleanup(app_max.strategy.stop)
        self.assertEqual(app_max.session_ttl, MAX_SESSION_TTL_SECONDS)

        # HOST_SETUP_SESSION_TTL_SECONDS overrides runtime.env
        with patch.dict(os.environ, {"HOST_SETUP_SESSION_TTL_SECONDS": "7200"}):
            app_env = Console(self.root, self.release, clock=clock)
            self.addCleanup(app_env.strategy.stop)
            self.assertEqual(app_env.session_ttl, 7200)

        # Rejects out-of-range or invalid TTL values (0, 86401, bool, non-numeric)
        for bad in (0, -1, 86401, True, "abc", "86401", "0"):
            with self.subTest(bad=bad), self.assertRaisesRegex(Refused, "invalid"):
                Console(self.root, self.release, session_ttl=bad, clock=clock)

    def test_minute_55_user_action_renews_past_original_60_minute_expiry(self):
        clock = FakeClock(10_000.0)
        app, server = self.start_server(clock=clock)

        status, body, headers = self.http_call(
            server,
            "POST",
            "/api",
            self.key,
            {"action": "login", "args": {}, "revision": ""},
        )
        self.assertEqual(status, 200)
        token = body["session"]
        self.assertEqual(body["expiresIn"], 3600)
        self.assertEqual(headers[SESSION_EXPIRES_IN_HEADER.lower()], "3600")

        # At minute 16 (960s), still valid — no 15-minute lockout
        clock.advance(960)
        status, _, headers = self.http_call(
            server,
            "POST",
            "/api",
            token,
            {"action": "status", "args": {}, "revision": ""},
            {BACKGROUND_POLL_HEADER: "1"},
        )
        self.assertEqual(status, 200)
        self.assertEqual(headers[SESSION_EXPIRES_IN_HEADER.lower()], "2640")

        # Advance to minute 55 (3300s total) -> 300s left
        clock.advance(2340)
        status, _, headers = self.http_call(
            server,
            "POST",
            "/api",
            token,
            {"action": "status", "args": {}, "revision": ""},
            {BACKGROUND_POLL_HEADER: "1"},
        )
        self.assertEqual(status, 200)
        self.assertEqual(headers[SESSION_EXPIRES_IN_HEADER.lower()], "300")

        # At minute 55, explicit interactive renewal (PUT /api/session) slides expiry to +3600s
        status, renew_body, headers = self.http_call(
            server,
            "PUT",
            "/api/session",
            token,
            extra_headers={USER_ACTION_HEADER: "1"},
        )
        self.assertEqual(status, 200)
        self.assertEqual(renew_body["expiresIn"], 3600)
        self.assertEqual(headers[SESSION_EXPIRES_IN_HEADER.lower()], "3600")

        # Advance to minute 70 (4200s total, 10 minutes past original expiry!) -> submit succeeds!
        clock.advance(900)
        status, save_body, headers = self.http_call(
            server,
            "POST",
            "/api",
            token,
            {
                "action": "theta",
                "args": {"value": API_KEY},
                "revision": app.config.revision(),
            },
            {USER_ACTION_HEADER: "1"},
        )
        self.assertEqual(status, 200)
        self.assertTrue(save_body["status"]["theta"])
        self.assertNotIn(API_KEY, json.dumps(save_body))
        # Active write also slid the session back to 3600s
        self.assertEqual(headers[SESSION_EXPIRES_IN_HEADER.lower()], "3600")

        # Manual status refresh with X-Fertile-User-Action: 1 slides expiry; POST /api/session/renew also works
        clock.advance(1200)
        status, _, headers = self.http_call(
            server,
            "POST",
            "/api",
            token,
            {"action": "status", "args": {}, "revision": ""},
            {USER_ACTION_HEADER: "1"},
        )
        self.assertEqual(status, 200)
        self.assertEqual(headers[SESSION_EXPIRES_IN_HEADER.lower()], "3600")

        clock.advance(1000)
        status, renew_post, headers = self.http_call(
            server,
            "POST",
            "/api/session/renew",
            token,
            extra_headers={USER_ACTION_HEADER: "1"},
        )
        self.assertEqual(status, 200)
        self.assertEqual(renew_post["expires_in"], 3600)
        self.assertEqual(headers[SESSION_EXPIRES_IN_HEADER.lower()], "3600")

    def test_background_polling_never_renews_and_expired_session_cannot_be_revived(self):
        clock = FakeClock(20_000.0)
        app, server = self.start_server(clock=clock)

        status, body, _ = self.http_call(
            server,
            "POST",
            "/api",
            self.key,
            {"action": "login", "args": {}, "revision": ""},
        )
        self.assertEqual(status, 200)
        token = body["session"]

        # Background poll header on renewal endpoints is explicitly rejected with 400
        for method, path in (("PUT", "/api/session"), ("POST", "/api/session/renew")):
            st, err, _ = self.http_call(
                server,
                method,
                path,
                token,
                extra_headers={BACKGROUND_POLL_HEADER: "1"},
            )
            self.assertEqual(st, 400)
            self.assertEqual(err["error"], "background_poll_cannot_renew")

        # Simulate periodic 6-second background polling across the full 60 minutes (sample intervals)
        for elapsed in (6, 60, 600, 1800, 3300, 3594):
            clock.now = 20_000.0 + elapsed
            st, _, headers = self.http_call(
                server,
                "POST",
                "/api",
                token,
                {"action": "status", "args": {}, "revision": ""},
                {BACKGROUND_POLL_HEADER: "1"},
            )
            self.assertEqual(st, 200)
            self.assertEqual(headers[SESSION_EXPIRES_IN_HEADER.lower()], str(3600 - elapsed))

        # Plain status without X-Fertile-User-Action also does not renew
        clock.now = 20_000.0 + 3599
        st, _, headers = self.http_call(
            server,
            "POST",
            "/api",
            token,
            {"action": "status", "args": {}, "revision": ""},
        )
        self.assertEqual(st, 200)
        self.assertEqual(headers[SESSION_EXPIRES_IN_HEADER.lower()], "1")

        # At exact 60-minute boundary (3600s), session strictly expires
        clock.now = 20_000.0 + 3600
        for method, path, payload, extra in (
            ("POST", "/api", {"action": "status", "args": {}, "revision": ""}, {BACKGROUND_POLL_HEADER: "1"}),
            ("PUT", "/api/session", None, {USER_ACTION_HEADER: "1"}),
            ("POST", "/api/session/renew", None, {USER_ACTION_HEADER: "1"}),
            (
                "POST",
                "/api",
                {"action": "theta", "args": {"value": API_KEY}, "revision": app.config.revision()},
                {USER_ACTION_HEADER: "1"},
            ),
        ):
            st, err, _ = self.http_call(server, method, path, token, payload, extra)
            self.assertEqual(st, 401, f"late request {method} {path} must return 401")
            self.assertEqual(err["error"], "auth")
        self.assertEqual(app.sessions, {})

    def test_logout_rotation_and_origin_checks_immediately_invalidate(self):
        clock = FakeClock(30_000.0)
        app, server = self.start_server(clock=clock)

        # Wrong origin / cross-site rejected on PUT /api/session
        _, login_body, _ = self.http_call(
            server, "POST", "/api", self.key, {"action": "login", "args": {}, "revision": ""}
        )
        token = login_body["session"]
        for bad_headers in (
            {"Origin": "https://evil.invalid"},
            {"Sec-Fetch-Site": "cross-site"},
        ):
            st, _, _ = self.http_call(server, "PUT", "/api/session", token, extra_headers=bad_headers)
            self.assertEqual(st, 403)

        # Logout immediately revokes session and blocks renewal
        st, _, _ = self.http_call(
            server, "POST", "/api", token, {"action": "logout", "args": {}, "revision": ""}
        )
        self.assertEqual(st, 200)
        st, _, _ = self.http_call(server, "PUT", "/api/session", token)
        self.assertEqual(st, 401)

        # Token rotation immediately invalidates active sessions
        _, login2, _ = self.http_call(
            server, "POST", "/api", self.key, {"action": "login", "args": {}, "revision": ""}
        )
        token2 = login2["session"]
        initialize(self.private, "rotate", Terminal())
        st, _, _ = self.http_call(server, "PUT", "/api/session", token2)
        self.assertEqual(st, 401)
        self.assertEqual(app.sessions, {})

    def test_session_renewal_never_enables_or_extends_live_execution_grant(self):
        clock = FakeClock(40_000.0)
        app, server = self.start_server(clock=clock)

        _, login_body, _ = self.http_call(
            server, "POST", "/api", self.key, {"action": "login", "args": {}, "revision": ""}
        )
        token = login_body["session"]

        # Save live channel credentials (simulated replay mode) and arm for 600s
        st, _, _ = self.http_call(
            server,
            "POST",
            "/api",
            token,
            {
                "action": "ibkr-channel",
                "args": {"channel": "live", "value": LIVE_CHANNEL},
                "revision": app.config.revision(),
            },
        )
        self.assertEqual(st, 200)

        # Before arming, renewing session never opens Live execution
        clock.advance(1800)
        st, _, _ = self.http_call(server, "PUT", "/api/session", token)
        self.assertEqual(st, 200)
        self.assertFalse(app.status(token)["channels"]["live"]["armed"])

        # Probe and arm Live channel with explicit 600s grant
        st, _, _ = self.http_call(
            server,
            "POST",
            "/api",
            token,
            {
                "action": "probe-channel",
                "args": {"channel": "live"},
                "revision": app.config.revision(),
            },
        )
        self.assertEqual(st, 200)
        st, arm_body, _ = self.http_call(
            server,
            "POST",
            "/api",
            token,
            {
                "action": "arm-channel-orders",
                "args": {
                    "channel": "live",
                    "account": LIVE_CHANNEL["account"],
                    "confirm": "LIVE",
                    "key": self.key,
                    "duration_seconds": 600,
                },
                "revision": app.config.revision(),
            },
        )
        self.assertEqual(st, 200)
        self.assertTrue(app.strategy.subaccounts.armed_channels["live"])
        deadline_before = app.strategy.subaccounts.live_grant_deadline
        self.assertIsNotNone(deadline_before)

        # Renew admin session at +300s -> admin session slides to +3600s, Live grant deadline is UNCHANGED!
        clock.advance(300)
        st, renew_body, _ = self.http_call(server, "PUT", "/api/session", token)
        self.assertEqual(st, 200)
        self.assertEqual(renew_body["expiresIn"], 3600)
        self.assertEqual(app.strategy.subaccounts.live_grant_deadline, deadline_before)
        self.assertEqual(arm_body["channelOrderGrant"]["channel"], "live")

    @unittest.skipUnless(shutil.which("node"), "needs node")
    def test_setup_js_session_renewal_form_preservation_and_conflict_handling(self):
        script = REPO / "tests/host_setup_session_form_js_test.mjs"
        result = subprocess.run(
            ["node", str(script)],
            cwd=REPO,
            capture_output=True,
            text=True,
            timeout=30,
            check=False,
        )
        self.assertEqual(
            result.returncode,
            0,
            msg=f"node test failed:\nSTDOUT:\n{result.stdout}\nSTDERR:\n{result.stderr}",
        )
        self.assertIn("PASS setup.js", result.stdout)


if __name__ == "__main__":
    unittest.main()
