"""Regression tests for the acceptance script's evidence and credential boundaries."""
import argparse
from contextlib import redirect_stderr, redirect_stdout
import csv
from datetime import datetime, timedelta, timezone
from decimal import Decimal
from email.message import Message
from functools import partial
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import io
import json
import os
from pathlib import Path
import secrets
import subprocess
import sys
import tempfile
import threading
from types import SimpleNamespace
import unittest
from unittest.mock import patch
from urllib.error import HTTPError

import e2e_smoke as check
from replay_fixture import (
    BAR_SPEC, CANDLE_FIELDS, INTERVAL_MS, check_persisted_bars, check_replay_shutdown, fixture_candles,
    write_replay_fixture,
)


TEST_HOST = "deployment.invalid"
TEST_ORIGIN = f"https://{TEST_HOST}"
LICENSE_DIR = "/third-party/lightweight-charts/"
NOTICE_TEXT = b"TradingView Lightweight Charts\nCopyright TradingView, Inc.\n" + b"Attribution text.\n" * 40
LICENSE_FIXTURES = {
    LICENSE_DIR + "LICENSE": ("text/plain", b"   Apache License\nVersion 2.0, January 2004\n"),
    LICENSE_DIR + "NOTICE": ("application/octet-stream", NOTICE_TEXT),
}
LICENSE_ROUTES = {**LICENSE_FIXTURES, "/NOTICE": LICENSE_FIXTURES[LICENSE_DIR + "NOTICE"]}


class Site(BaseHTTPRequestHandler):
    def send(self, status, data, media="application/json"):
        body = json.dumps(data).encode() if media == "application/json" else data.encode()
        self.send_response(status)
        self.send_header("Content-Type", media)
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def do_GET(self):
        self.server.reads.append((self.path, self.headers.get("Authorization") is not None))
        if (getattr(self.server, "managed", False) and self.path.startswith("/api/v1/")
                and self.headers.get("Authorization") != "Bearer " + self.server.token):
            self.send(401, {})
            return
        if self.path == "/":
            self.send(200, '<script type="module" src="/a.js"></script><link rel="stylesheet" href="/a.css">', "text/html")
        elif self.path == "/a.js":
            self.send(200, "export default 1", "text/javascript")
        elif self.path == "/a.css":
            self.send(200, "body{color:#222}", "text/css")
        elif self.path in LICENSE_ROUTES:
            media, body = LICENSE_ROUTES[self.path]
            self.send(200, body.decode(), media)
        elif self.path == "/healthz/live":
            self.send(200, {"status": "ok"})
        elif self.path == "/healthz/ready":
            self.send(200, {"status": "ready", "checks": [{"name": "database", "ok": True}]})
        elif self.path == "/api/v1/system/status":
            self.send(200, {"database": {"ok": True}, "finance": {"ok": True, "circuit": "closed"},
                            "web": {"version": "0.0.0", "commit": "c" * 40},
                            "market": {"fresh": True, "state": "ready", "instrument_count": 1,
                                       "stale_count": 0, "source": self.server.source}})
        elif self.path == "/api/v1/market/status":
            now = datetime.now(timezone.utc)
            self.send(200, {"state": "ready", "updated_at": now.isoformat(), "source": self.server.source, "max_age_seconds": 180,
                            "instruments": [{"instrument": "SPY.ARCA", "age_seconds": self.server.age,
                                             "last_bar_at": (now - timedelta(seconds=self.server.age)).isoformat(),
                                             "stale": False}]})
        elif self.path == "/api/v1/backtests/sample":
            self.send(200, self.server.summary)
        elif self.path == "/api/v1/backtests/5":
            self.send(200, {"id": 5, "request": check.JOB, "status": "succeeded", "summary": self.server.summary})
        else:
            self.send(404, {})

    def do_POST(self):
        body = self.rfile.read(int(self.headers["Content-Length"]))
        if self.headers.get("Authorization") != "Bearer " + self.server.token or json.loads(body) != check.JOB:
            self.send(401, {})
            return
        self.server.posts.append(self.headers.get("Idempotency-Key"))
        if self.server.redirect:
            self.send_response(302)
            self.send_header("Location", "/never-forward-here")
            self.end_headers()
        else:
            self.send(202, {"id": 5})

    def log_message(self, *_):
        pass


class SmokeTests(unittest.TestCase):
    def setUp(self):
        self.site = ThreadingHTTPServer(("127.0.0.1", 0), Site)
        self.addCleanup(self.site.server_close)
        self.site.token = secrets.token_urlsafe(32)
        self.site.summary = {**check.JOB, "generated_at": check.JOB["end"], "run_id": "abc", "total_orders": 0,
                             "total_positions": 0, "pnl": "12345678901234567890.12345678", "currency": "USD"}
        self.site.redirect = False
        self.site.age = 5
        self.site.source = "replay"
        self.site.posts, self.site.reads = [], []
        threading.Thread(target=self.site.serve_forever, daemon=True).start()
        self.addCleanup(self.site.shutdown)
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.secret = Path(directory.name) / "web.env"
        with os.fdopen(os.open(self.secret, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600), "w") as handle:
            handle.write("WEB_ADMIN_TOKEN=" + self.site.token + "\n")
        self.http = check.HTTP(f"http://127.0.0.1:{self.site.server_port}", local=True)

    def exercise(self, protocol_fixture=False):
        output = io.StringIO()
        try:
            with redirect_stdout(output):
                check.smoke(self.http, self.secret, {"ib-gateway": "disabled"}, protocol_fixture)
        finally:
            self.assertNotIn(self.site.token, output.getvalue(), "credential appeared in evidence")
            self.assertFalse(any(auth for _, auth in self.site.reads), "authenticated GET sent unexpectedly")
        return output.getvalue()

    def test_real_http_verifies_assets_precision_and_one_submission(self):
        self.assertIn("12345678901234567890.12345678", self.exercise())
        self.assertEqual(len(self.site.posts), 1)
        self.assertTrue(self.site.posts[0])
        self.assertIn(("/a.js", False), self.site.reads)
        self.assertIn(("/a.css", False), self.site.reads)

    def test_managed_api_authenticates_private_reads_only(self):
        self.site.managed = True
        output = io.StringIO()
        with redirect_stdout(output):
            check.smoke(self.http, self.secret, {})
        self.assertNotIn(self.site.token, output.getvalue())
        self.assertEqual(len(self.site.posts), 1)
        self.assertIn(("/api/v1/system/status", False), self.site.reads)
        self.assertEqual([path for path, auth in self.site.reads if auth], [
            "/api/v1/system/status", "/api/v1/backtests/sample", "/api/v1/market/status",
            "/api/v1/backtests/5",
        ])

    def test_release_identity_checked_before_submission(self):
        release = self.secret.parent / "release"
        (release / "fertile").mkdir(parents=True)
        current = self.secret.parent / "current"
        current.symlink_to(release, target_is_directory=True)

        def verify(version, revision):
            (release / "fertile/VERSION").write_text(version + "\n")
            (release / "manifest.json").write_text(json.dumps({"components": {"web": revision}}))
            with redirect_stdout(io.StringIO()):
                check.smoke(self.http, self.secret, {}, expected_release=current)

        with self.assertRaisesRegex(check.SmokeError, "web version differs"):
            verify("1.0.0", "c" * 40)
        with self.assertRaisesRegex(check.SmokeError, "web commit differs"):
            verify("0.0.0", "c" * 39 + "d")
        self.assertFalse(self.site.posts)
        verify("0.0.0", "c" * 40)
        self.assertEqual(len(self.site.posts), 1)

    def test_authenticated_redirect_is_not_followed(self):
        self.site.redirect = True
        with self.assertRaisesRegex(check.SmokeError, "HTTP 302"):
            self.exercise()
        self.assertEqual(len(self.site.posts), 1)
        self.assertNotIn("/never-forward-here", [p for p, _ in self.site.reads])

    def test_fixture_requires_ib_data_and_explicit_mode(self):
        with self.assertRaisesRegex(check.SmokeError, "requires the IB collector"):
            self.exercise(protocol_fixture=True)
        self.site.source = "ib-realtime"
        with self.assertRaisesRegex(check.SmokeError, "external services"):
            self.exercise()
        self.assertFalse(self.site.posts)
        self.assertIn("synthetic loopback IB protocol fixture", self.exercise(protocol_fixture=True))
        self.assertEqual(len(self.site.posts), 1)

    def test_fixture_rejects_credentials_and_public_switch(self):
        root = self.secret.parent
        with patch.object(check.os.path, "lexists", side_effect=lambda path: path == root / "secrets/ibkr-paper.env"):
            with self.assertRaisesRegex(check.SmokeError, "paper credentials"):
                check.require_fixture_environment(root, root)
        proc = subprocess.run([sys.executable, check.__file__, "public", TEST_ORIGIN,
                               "--protocol-fixture"], capture_output=True, timeout=3)
        self.assertEqual(proc.returncode, 2)
        self.assertIn(b"unrecognized arguments", proc.stderr)

    def test_fixture_rejects_unified_credentials_and_live_mode(self):
        root = self.secret.parent
        with patch.object(check.os.path, "lexists", side_effect=lambda path: path == root / "fertile/secrets/ibkr.env"):
            with self.assertRaisesRegex(check.SmokeError, "live or paper credentials"):
                check.require_fixture_environment(root, root)
        with patch.dict(os.environ, {"IB_ACCOUNT_MODE": "live"}):
            with self.assertRaisesRegex(check.SmokeError, "requires paper mode"):
                check.require_fixture_environment(root, root)

    def test_fixture_verifies_which_process_owns_the_socket(self):
        script = self.secret.parent / "peer.py"
        script.write_text("import socket, sys\ns = socket.socket()\ns.bind(('127.0.0.1', 0))\ns.listen()\n"
                          "print(s.getsockname()[1], flush=True)\nsys.stdin.read()\n")
        with subprocess.Popen([sys.executable, script, "gateway"], stdin=subprocess.PIPE, stdout=subprocess.PIPE) as peer:
            try:
                port = int(peer.stdout.readline())
                check.require_fixture_listener(peer.pid, port)
                with self.assertRaisesRegex(check.SmokeError, "does not own"):
                    check.require_fixture_listener(peer.pid, self.site.server_port)
            finally:
                peer.stdin.close()

    def test_expired_bars_and_numeric_pnl_stop_before_submission(self):
        self.site.age = 300
        with self.assertRaisesRegex(check.SmokeError, "stale"):
            self.exercise()
        self.site.age = 1
        self.site.summary["pnl"] = 123
        with self.assertRaisesRegex(check.SmokeError, "decimal JSON string"):
            self.exercise()
        self.assertFalse(self.site.posts)

    def test_private_secret_and_no_cross_origin_read(self):
        self.secret.chmod(0o640)
        with self.assertRaisesRegex(check.SmokeError, "0600"):
            check.token_from(self.secret)
        with self.assertRaisesRegex(check.SmokeError, "cross-origin"):
            self.http.read("https://other.invalid/a.js", asset=True)


class ReplayFixtureTests(unittest.TestCase):
    def persisted_bars(self, origin):
        return [
            SimpleNamespace(bar_type=f"{instrument}-{BAR_SPEC}-EXTERNAL",
                            ts_event=origin + slot * INTERVAL_MS * 1_000_000,
                            **{field: SimpleNamespace(as_decimal=partial(Decimal, value))
                               for field, value in zip(CANDLE_FIELDS, values, strict=True)})
            for slot, values in enumerate(fixture_candles())
            for instrument in check.EQUITIES
        ]

    def test_nine_equity_replay_config_matches_the_smoke_and_uses_exact_prices(self):
        with tempfile.TemporaryDirectory() as directory:
            config = json.loads(write_replay_fixture(Path(directory)).read_text(encoding="utf-8"))
            with Path(config["replay"]["fixture"]).open(newline="", encoding="utf-8") as file:
                candles = list(csv.DictReader(file))
        self.assertEqual(config["source"], "replay")
        self.assertEqual(config["instruments"], [
            "QQQ.XNAS", "SPY.ARCA", "AAPL.XNAS", "MSFT.XNAS", "NVDA.XNAS",
            "AMZN.XNAS", "GOOGL.XNAS", "META.XNAS", "TSLA.XNAS",
        ])
        self.assertEqual([row["close"] for row in candles], ["100.123456794", "100.123456814", "100.123456834"])
        with redirect_stdout(io.StringIO()) as output:
            check.check_replay_nine({"source": "replay", "instruments": [
                {"instrument": instrument} for instrument in reversed(config["instruments"])
            ]})
        self.assertIn("nine equities ready", output.getvalue())

    def test_nine_equity_replay_rejects_missing_duplicate_and_ib_bars(self):
        for instruments in (check.EQUITIES[:-1], check.EQUITIES[:-1] + (check.EQUITIES[0],)):
            with self.subTest(instruments=instruments), self.assertRaisesRegex(
                check.SmokeError, "all nine configured equities exactly once"
            ):
                check.check_replay_nine({"source": "replay", "instruments": [
                    {"instrument": instrument} for instrument in instruments
                ]})
        with self.assertRaisesRegex(check.SmokeError, "requires the replay source"):
            check.check_replay_nine({"source": "ib-realtime", "instruments": [
                {"instrument": instrument} for instrument in check.EQUITIES
            ]})

    def test_persisted_replay_checks_each_equitys_three_exact_candles(self):
        origin = 1_700_000_000_000_000_123
        bars = self.persisted_bars(origin)
        self.assertEqual(len(bars), 27)
        check_persisted_bars(reversed(bars), origin)
        with self.assertRaisesRegex(ValueError, "missing 1 persisted replay bars"):
            check_persisted_bars(bars[1:], origin)
        with self.assertRaisesRegex(ValueError, "unexpected or duplicate replay bar"):
            check_persisted_bars(bars + bars[:1], origin)

    def test_persisted_replay_rejects_rounded_price_and_wrong_volume(self):
        origin = 1_700_000_000_000_000_123
        for field, value in (("close", "100.12345679"), ("volume", "99")):
            with self.subTest(field=field):
                bars = self.persisted_bars(origin)
                getattr(bars[0], field).as_decimal = partial(Decimal, value)
                with self.assertRaisesRegex(ValueError, f"wrong replay {field}"):
                    check_persisted_bars(bars, origin)

    def test_replay_shutdown_requires_final_report_and_empty_buffer(self):
        origin = 1_700_000_000_000_000_123
        bars = self.persisted_bars(origin)
        marks = dict.fromkeys(check.EQUITIES, bars[-1].ts_event)
        status = {"source": "replay", "state": "stopped", "buffered": 0}
        check_replay_shutdown(status, marks, reversed(bars), origin)
        for change in ({"state": "ready"}, {"source": "ib"}, {"buffered": 1}, {"buffered": False}):
            with self.subTest(change=change), self.assertRaisesRegex(ValueError, "drained shutdown"):
                check_replay_shutdown(status | change, marks, bars, origin)

    def test_replay_shutdown_checks_each_instrument_through_its_exact_watermark(self):
        origin = 1_700_000_000_000_000_123
        bars = self.persisted_bars(origin)
        marks = dict.fromkeys(check.EQUITIES, bars[-1].ts_event)
        status = {"source": "replay", "state": "stopped", "buffered": 0}
        tail = SimpleNamespace(bar_type=bars[-1].bar_type, ts_event=bars[-1].ts_event + INTERVAL_MS * 1_000_000)
        updated = marks | {check.EQUITIES[-1]: tail.ts_event}
        check_replay_shutdown(status, updated, bars + [tail], origin)
        for watermarks, rows in ((marks, bars + [tail]), (updated, bars), (updated, bars[1:] + [tail]),
                                 (marks, bars + [bars[0]]), (marks | {check.EQUITIES[0]: bars[-1].ts_event + 1}, bars),
                                 ({}, bars)):
            with self.subTest(watermarks=watermarks, count=len(rows)), self.assertRaises(ValueError):
                check_replay_shutdown(status, watermarks, rows, origin)


class PublicOriginTests(unittest.TestCase):
    def test_explicit_https_origins_accept_other_hosts_and_optional_ports(self):
        for origin in (TEST_ORIGIN, "https://smoke.example.test:8443", "https://[::1]:443"):
            with self.subTest(origin=origin):
                self.assertEqual(check.public_origin(origin), origin)
                self.assertEqual(check.public_origin(origin + "/"), origin)

    def test_explicit_origins_reject_invalid_formats(self):
        for origin in ("", TEST_HOST, f"http://{TEST_HOST}", "https://", f"{TEST_ORIGIN}/other",
                       f"{TEST_ORIGIN}//", f"{TEST_ORIGIN}?x=1", f"{TEST_ORIGIN}#", f"{TEST_ORIGIN}?",
                       f"https://account@{TEST_HOST}", f"https://@{TEST_HOST}", f"{TEST_ORIGIN}:invalid",
                       f"{TEST_ORIGIN}:", f"{TEST_ORIGIN}:0", f"{TEST_ORIGIN}:65536", f" {TEST_ORIGIN}",
                       f"{TEST_ORIGIN}\n", f"{TEST_ORIGIN}\\", "https://[::xyz]"):
            with self.subTest(origin=origin):
                with self.assertRaisesRegex(argparse.ArgumentTypeError, "expected an HTTPS origin"):
                    check.public_origin(origin)

    def test_missing_public_origin_rejects_before_io_even_with_healthwatch_origin(self):
        output = io.StringIO()
        with patch.object(sys, "argv", [check.__file__, "public", "--paper-only"]), \
             patch.dict(os.environ, {"FERTILE_PUBLIC_ORIGIN": TEST_ORIGIN}), \
             patch.object(check, "build_opener") as opener, \
             patch.object(check, "token_from") as token, \
             redirect_stderr(output), self.assertRaises(SystemExit) as exc:
            check.main()
        self.assertEqual(exc.exception.code, 2)
        self.assertIn("public requires an explicit HTTPS origin", output.getvalue())
        opener.assert_not_called()
        token.assert_not_called()

    def test_shell_public_requires_explicit_opt_in(self):
        wrapper = Path(check.__file__).with_name("e2e-smoke.sh")
        proc = subprocess.run([wrapper, "public"], capture_output=True, text=True, timeout=3)
        self.assertEqual(proc.returncode, 2)
        self.assertIn("This machine is for local stress testing", proc.stderr)
        self.assertIn("operators explicitly configured its own origin", proc.stderr)
        self.assertEqual(proc.stdout, "")


class HTTPOriginTests(unittest.TestCase):
    def test_cross_origin_requests_are_rejected_before_opening(self):
        with patch.object(check, "build_opener") as opener:
            http = check.HTTP(TEST_ORIGIN, local=False)
            for url in (
                "http://deployment.invalid:443/a.js",
                "https://deployment.invalid:444/a.js",
                "https://deployment.invalid:0/a.js",
                "https://other.invalid:443/a.js",
                "https://deployment.invalid.other.invalid:443/a.js",
                "https://user@deployment.invalid:443/a.js",
                "https://deployment.invalid:invalid/a.js",
            ):
                with self.subTest(url=url):
                    with self.assertRaisesRegex(check.SmokeError, "refusing a cross-origin request"):
                        http.read(url, asset=True)
            opener.return_value.open.assert_not_called()


class PaperSmokeTests(unittest.TestCase):
    def setUp(self):
        self.services = {name: {"state": "RUNNING", "pid": 123} for name in
                         ("postgres", "finance-api", "finance-collector", "finance-backtest-worker", "web")}
        for name in ("finance-api", "finance-collector", "web"):
            self.services[name].update(live_url="http://127.0.0.1:8090/healthz/live", live=200,
                                       ready_url="http://127.0.0.1:8090/healthz/ready", ready=200)
        self.services["finance-collector"]["ready"] = 503
        logger = patch.object(check, "log")
        logger.start()
        self.addCleanup(logger.stop)

    def snapshot(self, **fields):
        return json.dumps({"supervisor": "RUNNING", "services": self.services, **fields})

    def await_local(self, *, manager=None, **options):
        snapshot = self.snapshot(manager=manager) if manager else self.snapshot()
        with patch.object(check.subprocess, "check_output", return_value=snapshot), \
             patch.object(check.time, "monotonic", side_effect=[0, 61]):
            return check.await_stack(**options)

    def test_paper_stack_accepts_collector_503_with_healthwatch_absent_or_stopped(self):
        self.assertEqual(self.await_local(paper_only=True), ("http://127.0.0.1:8090", {}))
        for name in ("healthwatch", "ib-gateway", "xvfb"):
            self.services[name] = {"state": "STOPPED", "pid": 0}
        _, skipped = self.await_local(paper_only=True)
        self.assertEqual(skipped, dict.fromkeys(("healthwatch", "ib-gateway", "xvfb"), "STOPPED"))

    def test_strict_stack_requires_healthwatch_and_collector_ready(self):
        with self.assertRaisesRegex(check.SmokeError, "missing a required service"):
            self.await_local()
        self.services["healthwatch"] = {"state": "STOPPED", "pid": 0}
        with self.assertRaisesRegex(check.SmokeError, "healthwatch=STOPPED"):
            self.await_local()
        self.services["healthwatch"].update(state="RUNNING", pid=123)
        with self.assertRaisesRegex(check.SmokeError, "finance-collector=.*ready=503"):
            self.await_local()
        self.services["finance-collector"]["ready"] = 200
        self.assertEqual(self.await_local(), ("http://127.0.0.1:8090", {}))

    def test_systemd_checks_core_services_without_healthwatch(self):
        with self.assertRaisesRegex(check.SmokeError, "finance-collector=.*ready=503"):
            self.await_local(manager="systemd")
        self.services["finance-collector"]["ready"] = 200
        self.assertEqual(self.await_local(manager="systemd"), ("http://127.0.0.1:8090", {}))
        del self.services["finance-backtest-worker"]
        with self.assertRaisesRegex(check.SmokeError, "missing a required service"):
            self.await_local(manager="systemd")

    def test_strict_stack_accepts_disabled_optional_services(self):
        self.services["finance-collector"]["ready"] = 200
        for name, enabled in (
            ("finance-projector", True),
            ("finance-collector-binance", False),
            ("finance-collector-hyperliquid", False),
            ("finance-backtest-worker-f13", False),
            ("finance-live-decision", False),
            ("web-notifier", True),
        ):
            self.services[name] = dict(enabled=enabled, state="disabled", pid=0, live=None, ready=None)
        origin = "http://127.0.0.1:8090"
        self.services["healthwatch"] = dict(state="RUNNING", pid=123)
        self.assertEqual(self.await_local(), (origin, {}))
        self.services.update({name: dict(enabled=True, state="disabled", pid=0)
                              for name in ("ib-gateway", "xvfb")})
        self.assertEqual(self.await_local(), (origin, dict.fromkeys(("ib-gateway", "xvfb"), "disabled")))

        for name in ("healthwatch", "ib-gateway", "xvfb"):
            del self.services[name]
        self.assertEqual(self.await_local(manager="systemd"), (origin, {}))

    def test_strict_stack_rejects_disabled_required_service(self):
        self.services["finance-collector"]["ready"] = 200
        self.services["healthwatch"] = dict(state="RUNNING", pid=123)
        self.services["finance-api"].update(enabled=False, state="disabled", pid=0, live=None, ready=None)
        for manager in (None, "systemd"):
            with self.subTest(manager=manager), self.assertRaisesRegex(check.SmokeError, "finance-api=disabled"):
                self.await_local(manager=manager)

    def test_strict_stack_rejects_unhealthy_optional_service(self):
        self.services["finance-collector"]["ready"] = 200
        self.services["healthwatch"] = dict(state="RUNNING", pid=123)
        notifier = dict(enabled=True, state="RUNNING", pid=124, live=200, ready=200,
                        live_url="http://127.0.0.1:8989/healthz/live",
                        ready_url="http://127.0.0.1:8989/healthz/ready")
        self.services["web-notifier"] = notifier
        self.assertEqual(self.await_local(), ("http://127.0.0.1:8090", {}))
        for changes, reason in (
            (dict(state="STOPPED", pid=0), "STOPPED"),
            (dict(state="missing_binary", pid=0), "missing_binary"),
            (dict(state="needs_credentials", pid=0), "needs_credentials"),
            (dict(state="disabled"), "disabled"),
            (dict(ready=503), "RUNNING.*ready=503"),
        ):
            with self.subTest(changes=changes):
                self.services["web-notifier"] = {**notifier, **changes}
                with self.assertRaisesRegex(check.SmokeError, f"web-notifier={reason}"):
                    self.await_local()

    def test_paper_stack_still_requires_core_services_and_collector_live(self):
        for name in ("finance-api", "web"):
            with self.subTest(name=name):
                service = self.services.pop(name)
                with self.assertRaisesRegex(check.SmokeError, "missing a required service"):
                    self.await_local(paper_only=True)
                self.services[name] = service
        self.services["finance-collector"]["live"] = 503
        with self.assertRaisesRegex(check.SmokeError, "finance-collector=.*live=503"):
            self.await_local(paper_only=True)
        self.services["finance-collector"].update(live=200, ready=500)
        with self.assertRaisesRegex(check.SmokeError, "finance-collector=.*ready=500"):
            self.await_local(paper_only=True)

    def exercise_cli(self, *args, detail_state="recovering", asset_responses=None):
        summary = {**check.JOB, "generated_at": check.JOB["end"], "run_id": "fixture", "total_orders": 0,
                   "total_positions": 0, "pnl": "0.00", "currency": "USD"}
        responses = {
            "/healthz/live": {"status": "ok"},
            "/healthz/ready": {"status": "ready", "checks": [{"ok": True}]},
            "/api/v1/system/status": {
                "web": {"version": "0.0.0", "commit": "c" * 40},
                "database": {"ok": True}, "finance": {"ok": True, "circuit": "closed"},
                "market": {"source": "ib", "state": "recovering", "fresh": False, "instrument_count": 1, "stale_count": 1},
            },
            "/api/v1/market/status": {"source": "ib", "state": detail_state, "instruments": [
                {"instrument": "SPY.ARCA", "age_seconds": None, "last_bar_at": None, "stale": True},
            ]},
            "/api/v1/backtests/sample": summary,
            "/api/v1/backtests": {"id": 5},
            "/api/v1/backtests/5": {"id": 5, "request": check.JOB, "status": "succeeded", "summary": summary},
        }
        assets = {"/": ("text/html", b'<script type="module" src="/a.js"></script><link rel="stylesheet" href="/a.css">'),
                  "/a.js": ("text/javascript", b"export default 1"), "/a.css": ("text/css", b"body{}"),
                  **LICENSE_ROUTES}
        assets.update(asset_responses or {})
        requests = []
        version = (Path(__file__).resolve().parents[1] / "VERSION").read_text().strip()

        def respond(request, *, timeout):
            self.assertEqual(request.get_header("User-agent"), f"fertile-e2e-smoke/{version}")
            requests.append((request.host, request.selector, request.get_method()))
            if request.selector in assets:
                media, body = assets[request.selector]
            elif request.selector in responses:
                media, body = "application/json", json.dumps(responses[request.selector]).encode()
            else:
                raise HTTPError(request.full_url, 404, "Not Found", Message(), None)
            response = io.BytesIO(body)
            response.status = 202 if request.get_method() == "POST" else 200
            response.headers = Message()
            response.headers["Content-Type"] = media
            return response

        with patch.object(sys, "argv", [check.__file__, *args]), \
             patch.object(check.subprocess, "check_output", return_value=self.snapshot()) as status, \
             patch.object(check, "token_from", return_value="fixture"), \
             patch.object(check, "build_opener") as build_opener:
            build_opener.return_value.open.side_effect = respond
            check.main()
            if args[0] == "public":
                status.assert_not_called()
        return requests

    def test_paper_local_and_public_run_the_full_smoke_with_user_agent(self):
        for args, host in ((["local"], "127.0.0.1:8090"), (["public", TEST_ORIGIN + "/"], TEST_HOST),
                           (["public", "https://smoke.example.test:8443"], "smoke.example.test:8443")):
            with self.subTest(args=args):
                requests = self.exercise_cli(*args, "--paper-only")
                self.assertIn((host, "/api/v1/backtests", "POST"), requests)
                self.assertIn((host, "/a.js", "GET"), requests)
                self.assertIn((host, "/a.css", "GET"), requests)

    def test_only_local_smoke_checks_both_license_urls_and_static_prefix(self):
        local_requests = self.exercise_cli("local", "--paper-only")
        public_requests = self.exercise_cli("public", TEST_ORIGIN, "--paper-only")
        for path in LICENSE_FIXTURES:
            for selector in (path, "/static" + path):
                self.assertIn(("127.0.0.1:8090", selector, "GET"), local_requests)
                self.assertNotIn((TEST_HOST, selector, "GET"), public_requests)

    def test_only_local_paper_smoke_gets_root_notice(self):
        local_requests = self.exercise_cli("local", "--paper-only")
        public_requests = self.exercise_cli("public", TEST_ORIGIN, "--paper-only")
        self.assertIn(("127.0.0.1:8090", "/NOTICE", "GET"), local_requests)
        self.assertNotIn((TEST_HOST, "/NOTICE", "GET"), public_requests)

    def test_local_paper_smoke_requires_root_notice_to_exist(self):
        with patch.dict(LICENSE_ROUTES, LICENSE_FIXTURES, clear=True), \
             self.assertRaisesRegex(check.SmokeError, "GET /NOTICE returned HTTP 404, expected 200"):
            self.exercise_cli("local", "--paper-only")

    def test_local_paper_smoke_rejects_wrong_root_notice_body(self):
        media, notice = LICENSE_ROUTES["/NOTICE"]
        for root_notice in (("text/html", b"<!doctype html>"), ("text/plain", b"<!doctype html>"),
                            (media, notice + b"Unexpected trailing content.\n")):
            with self.subTest(media=root_notice[0], size=len(root_notice[1])), \
                 self.assertRaisesRegex(check.SmokeError, "/NOTICE did not return the same notice text"):
                self.exercise_cli("local", "--paper-only", asset_responses={"/NOTICE": root_notice})

    def test_local_smoke_rejects_spa_fallback_at_either_license_url(self):
        for path in LICENSE_FIXTURES:
            for media in ("text/html", "text/plain"):
                with self.subTest(path=path, media=media), \
                     self.assertRaisesRegex(check.SmokeError, f"{path} did not return the expected license text"):
                    self.exercise_cli("local", "--paper-only", asset_responses={path: (media, b"<!doctype html>")})

    def test_local_smoke_requires_404_at_both_static_prefixed_license_urls(self):
        for path in LICENSE_FIXTURES:
            wrong_path = "/static" + path
            with self.subTest(path=wrong_path), \
                 self.assertRaisesRegex(check.SmokeError, f"GET {wrong_path} returned HTTP 200, expected 404"):
                self.exercise_cli("local", "--paper-only",
                                  asset_responses={wrong_path: ("text/html", b"<!doctype html>")})

    def test_public_paper_smoke_skips_injected_cross_origin_assets(self):
        html = (b'<script type="module" src="a.js"></script>'
                b'<link rel="stylesheet" href="https://deployment.invalid/a.css">'
                b'<script type="module" src="https://insights.invalid/beacon.min.js"></script>'
                b'<link rel="stylesheet" href="//cdn.invalid/a.css">')
        requests = self.exercise_cli("public", TEST_ORIGIN, "--paper-only",
                                     asset_responses={"/": ("text/html", html)})
        host = TEST_HOST
        self.assertEqual({request_host for request_host, _, _ in requests}, {host})
        self.assertIn((host, "/a.js", "GET"), requests)
        self.assertIn((host, "/a.css", "GET"), requests)
        self.assertIn((host, "/api/v1/backtests", "POST"), requests)
        check.log.assert_any_call("skipped cross-origin asset", kind="js", host="insights.invalid")
        check.log.assert_any_call("skipped cross-origin asset", kind="css", host="cdn.invalid")

    def test_public_paper_smoke_logs_cross_origin_scripts_of_any_type(self):
        html = (b'<script type="module" src="/a.js"></script><link rel="stylesheet" href="/a.css">'
                b'<script src="https://analytics.invalid/beacon.js"></script>'
                b'<script type="text/javascript" src="//cdn.invalid/library.js"></script>')
        requests = self.exercise_cli("public", TEST_ORIGIN, "--paper-only",
                                     asset_responses={"/": ("text/html", html)})
        self.assertEqual({host for host, _, _ in requests}, {TEST_HOST})
        check.log.assert_any_call("skipped cross-origin asset", kind="js", host="analytics.invalid")
        check.log.assert_any_call("skipped cross-origin asset", kind="js", host="cdn.invalid")

    def test_public_paper_smoke_fetches_assets_with_explicit_https_default_port(self):
        html = (b'<script type="module" src="https://deployment.invalid:443/a.js"></script>'
                b'<link rel="stylesheet" href="//DEPLOYMENT.INVALID:0443/a.css">')
        requests = self.exercise_cli("public", TEST_ORIGIN, "--paper-only",
                                     asset_responses={"/": ("text/html", html)})
        self.assertIn(("deployment.invalid:443", "/a.js", "GET"), requests)
        self.assertIn(("DEPLOYMENT.INVALID:0443", "/a.css", "GET"), requests)

    def test_local_paper_smoke_fetches_assets_with_implicit_http_default_port(self):
        host = "[::1]"
        self.services["web"]["ready_url"] = f"http://{host}:80/healthz/ready"
        html = (b'<script type="module" src="http://[::1]/a.js"></script>'
                b'<link rel="stylesheet" href="/a.css">')
        requests = self.exercise_cli("local", "--paper-only", asset_responses={"/": ("text/html", html)})
        self.assertIn((host, "/a.js", "GET"), requests)
        self.assertIn((f"{host}:80", "/a.css", "GET"), requests)

    def test_public_paper_smoke_requires_same_origin_js_and_css(self):
        for html in (
            b'<script type="module" src="https://cdn.invalid/a.js"></script><link rel="stylesheet" href="/a.css">',
            b'<script type="module" src="/a.js"></script><link rel="stylesheet" href="https://cdn.invalid/a.css">',
            b'<script src="/a.js"></script><link rel="stylesheet" href="/a.css">',
        ):
            with self.subTest(html=html):
                with self.assertRaisesRegex(check.SmokeError, "expected built Vite JavaScript and CSS from the same origin"):
                    self.exercise_cli("public", TEST_ORIGIN, "--paper-only",
                                      asset_responses={"/": ("text/html", html)})

    def test_public_paper_smoke_rejects_invalid_same_origin_assets(self):
        for kind, asset, response in (
            ("js", "/a.js", ("text/javascript", b"<html>fallback</html>")),
            ("js", "/a.js", ("text/html", b"fallback")),
            ("css", "/a.css", ("text/css", b"  ")),
        ):
            with self.subTest(asset=asset, response=response):
                with self.assertRaisesRegex(check.SmokeError, f"invalid {kind} asset"):
                    self.exercise_cli("public", TEST_ORIGIN, "--paper-only", asset_responses={asset: response})

    def test_public_paper_smoke_rejects_missing_same_origin_asset(self):
        html = b'<script type="module" src="/missing.js"></script><link rel="stylesheet" href="/a.css">'
        with self.assertRaisesRegex(check.SmokeError, r"GET /missing\.js returned HTTP 404"):
            self.exercise_cli("public", TEST_ORIGIN, "--paper-only",
                              asset_responses={"/": ("text/html", html)})

    def test_strict_http_rejects_recovery_and_paper_rejects_disagreement(self):
        with self.assertRaisesRegex(check.SmokeError, "unhealthy system market summary"):
            self.exercise_cli("public", TEST_ORIGIN)
        with self.assertRaisesRegex(check.SmokeError, "inconsistent recovering market status"):
            self.exercise_cli("public", TEST_ORIGIN, "--paper-only", detail_state="degraded")


if __name__ == "__main__":
    unittest.main()
