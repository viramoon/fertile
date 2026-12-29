"""Local HTTP, TLS and resolver fixtures for the probe and delivery deadlines."""

from contextlib import contextmanager
from datetime import datetime, timedelta, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import os
from pathlib import Path
import socket
import ssl
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from unittest.mock import patch
from urllib.request import Request

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))
import backup_remote
import healthwatch as watch
import hot_upgrade_cli
import http_deadline
import supervision as ctl


class Handler(BaseHTTPRequestHandler):
    def log_message(self, *_):
        pass

    def do_GET(self):
        self.server.paths.append(self.path)
        name = self.path[1:]
        if name == "api/v1/market/status":
            name = self.server.market
            self.server.observed.set()
        self.reply(name)

    def do_POST(self):
        event = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
        self.server.posts.append((event["id"], self.headers["Idempotency-Key"]))
        self.reply(self.server.webhook)

    def reply(self, mode):
        try:
            if mode == "silent":
                self.server.stop.wait(5)
                return
            if mode == "redirect":
                self.send_response(302)
                self.send_header("Location", "/forbidden")
                self.end_headers()
                return
            if mode == "headers":
                self.wfile.write(b"HTTP/1.1 200 OK\r\n")
                for _ in range(20):
                    self.wfile.write(b"X-Stage: ok\r\n")
                    if self.server.stop.wait(0.15):
                        return
            else:
                self.send_response(200)
            body = json.dumps(
                {"state": "ready", "instruments": [{"age_seconds": 1, "stale": False}]}
            ).encode()
            if mode == "api/v1/accounts":
                body = json.dumps(self.server.account_response).encode()
            if mode == "oversized":
                body += b" " * http_deadline.MAX_RESPONSE
            if mode == "chunked":
                self.send_header("Transfer-Encoding", "chunked")
            else:
                self.send_header("Content-Length", str(len(body) + (mode == "short")))
            self.end_headers()
            if mode in ("body", "chunked"):
                for _ in range(20):
                    part, body = body[:1], body[1:]
                    self.wfile.write(b"1\r\n" + part + b"\r\n" if mode == "chunked" else part)
                    if self.server.stop.wait(0.15):
                        return
            if mode == "chunked":
                body = f"{len(body):x}\r\n".encode() + body + b"\r\n0\r\n\r\n"
            self.wfile.write(body)
        except (ConnectionError, ssl.SSLError):
            pass  # A deadline can close a loopback client during any write.


@contextmanager
def serving(tls=None):
    with ThreadingHTTPServer(("127.0.0.1", 0), Handler) as server:
        server.daemon_threads = False
        server.stop = threading.Event()
        server.observed = threading.Event()
        server.market = server.webhook = "healthy"
        server.paths, server.posts = [], []
        if tls:
            server.socket = tls.wrap_socket(server.socket, server_side=True)
        server.url = ("https" if tls else "http") + f"://127.0.0.1:{server.server_port}"
        thread = threading.Thread(target=server.serve_forever, args=(0.02,))
        thread.start()
        try:
            yield server
        finally:
            server.stop.set()
            server.shutdown()
            thread.join(3)


class Deadlines(unittest.TestCase):
    def setUp(self):
        private = tempfile.TemporaryDirectory()
        self.addCleanup(private.cleanup)
        self.root = Path(private.name)
        for name in ("config", "logs/healthwatch", "run", "secrets"):
            (self.root / name).mkdir(parents=True)
        env = patch.dict(os.environ, {"PATH": os.defpath, "no_proxy": "127.0.0.1"}, clear=True)
        env.start()
        self.addCleanup(env.stop)

    def test_drip_headers_body_and_chunks_cannot_extend_deadline(self):
        with serving() as server:
            for mode in ("headers", "body", "chunked", "silent"):
                with self.subTest(mode=mode):
                    start = time.monotonic()
                    code = ctl.http_status(f"{server.url}/{mode}", "probe", timeout=0.45)
                    elapsed = time.monotonic() - start
                    self.assertEqual(code, 0)
                    self.assertLess(elapsed, 1.5)
                    self.assertGreater(elapsed, 0.25)
            self.assertEqual(ctl.http_status(server.url + "/healthy", "probe"), 200)

    def test_local_probes_ignore_proxies_redirects_and_invalid_bodies(self):
        with (
            serving() as server,
            patch.dict(os.environ, {"http_proxy": "http://127.0.0.1:1", "no_proxy": ""}),
        ):
            self.assertEqual(ctl.http_status(server.url + "/redirect", "probe"), 302)
            self.assertEqual(server.paths, ["/redirect"])
            self.assertEqual(watch.http_json(server.url + "/healthy", 1, local=True)[0], 200)
            for mode in ("short", "oversized"):
                self.assertEqual(watch.http_json(f"{server.url}/{mode}", 1, local=True), (0, None))
            self.assertEqual(ctl.http_status("http://127.0.0.1:88888/invalid", "probe"), 0)

    def test_account_probe_has_an_independent_bounded_loopback_budget(self):
        with serving() as server:
            row = dict(
                id="private-alias",
                mode="paper",
                state="ready",
                issues=[],
                differences=[],
                reconciliation=dict(orders=1, confirmed=1, position_differences=0),
                positions=[{"symbol": "private-contract", "value": "400"}],
            )
            server.account_response = dict(state="available", accounts=[row] * 3)
            for size in (1, 2200):
                row["positions"] = row["positions"][:1] * size
                self.assertEqual(
                    len(json.dumps(server.account_response)) > http_deadline.MAX_RESPONSE,
                    size > 1,
                )
                result = watch.account_checks(server.server_port, 2)
                self.assertEqual({v["state"] for v in result.values()}, {"ok"})
                self.assertNotIn("private", json.dumps(result))
            for changed, key in (
                ({"state": "stale"}, "accounts:fresh"),
                ({"differences": [{"symbol": "private-contract"}]}, "accounts:reconciliation"),
                (
                    {"reconciliation": dict(orders=1, confirmed=0, position_differences=0)},
                    "accounts:reconciliation",
                ),
            ):
                server.account_response["accounts"] = [row, {**row, **changed}, row]
                result = watch.account_checks(server.server_port, 2)
                self.assertEqual(result[key]["state"], "failed")
                self.assertNotIn("private", json.dumps(result))
            with patch.object(http_deadline, "MAX_ACCOUNT_RESPONSE", 300000):
                result = watch.account_checks(server.server_port, 2)
                self.assertEqual({v["state"] for v in result.values()}, {"failed"})

    def test_handoff_cannot_confirm_a_late_response(self):
        with serving() as server:
            service = {"live_url": server.url + "/healthy", "ready_url": server.url + "/body"}
            start = time.monotonic()
            with self.assertRaisesRegex(RuntimeError, "did not become ready"):
                hot_upgrade_cli.wait_ready(os.getpid, service, timeout=0.45)
            self.assertLess(time.monotonic() - start, 1.5)
            self.assertEqual(server.paths, ["/healthy", "/body"])

    def test_market_timeout_does_not_suppress_due_jobs_or_keep_old_watermark_green(self):
        before = datetime(2026, 1, 2, 2, 59, 59, tzinfo=timezone.utc)
        after = before + timedelta(seconds=1)
        point = (before - timedelta(hours=1)).strftime(backup_remote.STAMP)
        (self.root / "config/backup.conf").write_text("FERTILE_BACKUP_REMOTE=fixture:synthetic\n")
        backup_remote.state_path(self.root).write_text(
            json.dumps(
                {
                    "remote_id": backup_remote.reference_id("fixture:synthetic"),
                    "last_point": point,
                    "full": point,
                    "hourly": point,
                }
            )
        )
        conf = dict(
            timeout_seconds=1,
            public_origin=None,
            disk_path=self.root,
            backup_at_utc="03:00",
            disk_min_free_bytes=1,
            backup_max_age_seconds=86400,
        )
        backup = watch.Backup(self.root)
        alerts = watch.Alerts(self.root / "alerts")
        delivery = watch.Delivery(self.root, alerts.path)
        with serving() as server:
            server.market = "body"
            services = {
                "finance-api": dict(
                    enabled=True, state="RUNNING", pid=1, ready_url=server.url + "/ready", ready=200
                )
            }
            report = {"supervisor": "RUNNING", "services": services}
            with (
                patch.object(watch, "services", return_value=report),
                patch.object(watch, "latest_backup", return_value=None),
                patch.object(
                    watch, "now", side_effect=lambda: after if server.observed.is_set() else before
                ),
                patch.object(watch.subprocess, "Popen") as launch,
            ):
                start = time.monotonic()
                checks, _ = watch.observe(self.root, conf, backup, delivery, False)
                self.assertLess(time.monotonic() - start, 2)
                self.assertEqual(checks["market:fresh"]["state"], "failed")
                self.assertEqual(checks["backup:remote_age"]["age_seconds"], 3601)
                self.assertEqual(checks["backup:remote_age"]["state"], "failed")
                self.assertEqual(
                    [Path(item.args[0][-1]).name for item in launch.call_args_list],
                    ["backup.sh", "full", "hourly"],
                )
                server.market = "healthy"
                checks, _ = watch.observe(self.root, conf, backup, delivery, True)
                self.assertEqual(checks["market:fresh"]["state"], "ok")

    def test_blocked_dns_and_tls_leave_no_child_or_open_pipe(self):
        marker = self.root / "resolver"
        delayed = self.root / "delayed-resolver.py"
        delayed.write_text(
            "import os, runpy, signal, socket, time\n"
            "def delayed(*args, **kwargs):\n"
            "    signal.signal(signal.SIGALRM, signal.SIG_IGN)\n"
            f"    with open({str(marker)!r}, 'w') as handle: handle.write(str(os.getpid()))\n"
            "    time.sleep(12)\n"
            "socket.getaddrinfo = delayed\n"
            f"runpy.run_path({str(http_deadline.WORKER)!r}, run_name='__main__')\n"
        )
        children = []
        launch = subprocess.Popen

        def record(*args, **kwargs):
            child = launch(*args, **kwargs)
            children.append(child)
            return child

        before = len(list(Path("/proc/self/fd").iterdir()))
        with patch.object(http_deadline.subprocess, "Popen", side_effect=record):
            with patch.object(http_deadline, "WORKER", delayed):
                start = time.monotonic()
                self.assertEqual(watch.http_json("https://resolver.invalid/", 1), (0, None))
                self.assertLess(time.monotonic() - start, 2.5)
                self.assertEqual(int(marker.read_text()), children[-1].pid)
            # The TCP handshake succeeds. Nobody answers the TLS ClientHello.
            with socket.socket() as listener:
                listener.bind(("127.0.0.1", 0))
                listener.listen()
                start = time.monotonic()
                url = f"https://127.0.0.1:{listener.getsockname()[1]}/"
                self.assertEqual(watch.http_json(url, 1), (0, None))
                self.assertLess(time.monotonic() - start, 2.5)
        self.assertEqual(len(children), 2)
        for child in children:
            self.assertIsNotNone(child.returncode)
            with self.assertRaises(ChildProcessError):
                os.waitpid(child.pid, os.WNOHANG)
        self.assertEqual(len(list(Path("/proc/self/fd").iterdir())), before)

    def test_interrupt_reaps_worker_without_exposing_webhook_in_arguments(self):
        children = []
        launch = subprocess.Popen

        def record(*args, **kwargs):
            children.append(launch(*args, **kwargs))
            return children[-1]

        request = Request("https://127.0.0.1/private-test-path", data=b"private-test-event")
        with (
            patch.object(launch, "communicate", side_effect=KeyboardInterrupt),
            patch.object(http_deadline.subprocess, "Popen", side_effect=record),
            self.assertRaises(KeyboardInterrupt),
        ):
            http_deadline.build_opener().open(request, timeout=3)
        [child] = children
        self.assertNotIn("private-test", str(child.args))
        self.assertIsNotNone(child.returncode)
        self.assertTrue(child.stdin.closed and child.stdout.closed)

    def test_untrusted_tls_and_slow_ack_do_not_advance_the_webhook_cursor(self):
        certificate, key = self.root / "fixture.crt", self.root / "fixture.key"
        subprocess.run(
            [
                "openssl",
                "req",
                "-x509",
                "-newkey",
                "rsa:2048",
                "-days",
                "1",
                "-nodes",
                "-subj",
                "/CN=127.0.0.1",
                "-addext",
                "subjectAltName=IP:127.0.0.1",
                "-keyout",
                key,
                "-out",
                certificate,
            ],
            check=True,
            capture_output=True,
        )
        context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
        context.load_cert_chain(certificate, key)
        journal = self.root / "alerts"
        alerts = watch.Alerts(journal)
        delivery = watch.Delivery(self.root, journal)
        alerts.notify(watch.now(), {"api": watch.measured(False, "down")})
        event = json.loads(journal.read_text())["id"]
        with serving(context) as server:
            secret = self.root / "secrets/alerts.env"
            secret.write_text(f"ALERT_WEBHOOK_URL={server.url}/private-test-path\n")
            secret.chmod(0o600)
            delivery.drain(self.root, 2)
            self.assertEqual(delivery.result["state"], "failed")
            self.assertEqual(delivery.offset, 0)
            self.assertEqual(server.posts, [])
            os.environ["SSL_CERT_FILE"] = str(certificate)
            server.webhook = "body"
            start = time.monotonic()
            delivery.drain(self.root, 1)
            self.assertLess(time.monotonic() - start, 2)
            self.assertEqual(delivery.result["state"], "failed")
            self.assertNotIn("private-test", str(delivery.result))
            self.assertEqual(int(delivery.cursor.read_text()), 0)
            self.assertEqual(server.posts, [(event, event)])
            server.webhook = "healthy"
            retried = watch.Delivery(self.root, journal)
            retried.drain(self.root, 2)
            self.assertEqual(retried.result["state"], "ok")
            self.assertEqual(retried.offset, journal.stat().st_size)
            self.assertEqual(server.posts, [(event, event), (event, event)])

    def test_delivery_batch_spends_one_budget_and_preserves_first_unconfirmed_record(self):
        journal = self.root / "alerts"
        alerts = watch.Alerts(journal)
        delivery = watch.Delivery(self.root, journal)
        alerts.notify(watch.now(), {"first": watch.measured(False, "down")})
        offset = journal.stat().st_size
        alerts.notify(watch.now(), {"second": watch.measured(False, "down")})
        clock = [0.0]
        limits = []

        def send(_request, *, timeout):
            limits.append(timeout)
            clock[0] += 0.6
            return http_deadline.Response(204, b"")

        with (
            patch.object(watch, "webhook_url", return_value="https://fixture.invalid/"),
            patch.object(watch.time, "monotonic", side_effect=lambda: clock[0]),
            patch.object(watch, "build_opener") as opener,
        ):
            opener.return_value.open.side_effect = send
            delivery.drain(self.root, 1)
        self.assertEqual(limits, [1, 0.4])
        self.assertEqual(delivery.result["state"], "failed")
        self.assertEqual(delivery.offset, offset)
        self.assertEqual(int(delivery.cursor.read_text()), offset)


if __name__ == "__main__":
    unittest.main(verbosity=2)
