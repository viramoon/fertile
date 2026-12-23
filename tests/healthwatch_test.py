import json
import os
from pathlib import Path
import ssl
import subprocess
import sys
import tempfile
import threading
import unittest
from contextlib import contextmanager
from datetime import datetime, timedelta, timezone
from http.client import BadStatusLine
from urllib.error import HTTPError
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from io import BytesIO
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))
import healthwatch as watch


class UserAgentTests(unittest.TestCase):
    version = (Path(__file__).resolve().parents[1] / "VERSION").read_text().strip()

    def test_public_probe_sends_versioned_user_agent(self):
        response = BytesIO(b'{"status":"ready","checks":[{"ok":true,"required":true}]}')
        response.status = 200
        with patch.object(watch, "build_opener") as build_opener:
            opener = build_opener.return_value
            opener.open.return_value = response
            self.assertEqual(watch.public_ready("https://public.example.test", 1)["state"], "ok")
            request = opener.open.call_args.args[0]
            self.assertEqual(request.full_url, "https://public.example.test/healthz/ready")
            self.assertEqual(request.get_header("User-agent"), f"fertile-healthwatch/{self.version}")

    def test_webhook_sends_versioned_user_agent(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            (root / "run").mkdir()
            alerts = root / "alerts.jsonl"
            alerts.touch()
            delivery = watch.Delivery(root, alerts)
            alerts.write_text('{"id":"event-id","check":"public:ready"}\n')
            with patch.object(watch, "webhook_url", return_value="https://example.invalid/alerts"), \
                 patch.object(watch, "build_opener") as build_opener:
                delivery.drain(root, 1)
                self.assertEqual(delivery.result["state"], "ok")
                request = build_opener.return_value.open.call_args.args[0]
                self.assertEqual(request.get_method(), "POST")
                self.assertEqual(request.get_header("User-agent"), f"fertile-healthwatch/{self.version}")


class ReusableServer(ThreadingHTTPServer):
    allow_reuse_address = True
    daemon_threads = True


class Api(BaseHTTPRequestHandler):
    def do_GET(self):
        if self.path == "/healthz/ready":
            if getattr(self.server, "redirect", False):
                self.send_response(302)
                self.send_header("Location", "/login")
                self.end_headers()
                return
            body = {"status": "ready", "checks": [{"name": "database", "required": True, "ok": True}]}
        elif self.path == "/api/v1/market/status":
            if getattr(self.server, "missing", False):
                self.send_error(404)
                return
            body = {"state": "ready", "source": "replay", "instruments": [
                {"instrument": "SPY.ARCA", "age_seconds": 4, "stale": False},
                {"instrument": "AAPL.NASDAQ", "age_seconds": 120, "stale": self.server.stale},
            ]}
        else:
            self.send_error(404)
            return
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.end_headers()
        self.wfile.write(json.dumps(body).encode())

    def do_POST(self):
        received = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
        self.server.posts.append((self.headers["Idempotency-Key"], received))
        self.send_response(204)
        self.end_headers()

    def log_message(self, *args):
        pass


@contextmanager
def serving(tls=None, port=0):
    server = ReusableServer(("127.0.0.1", port), Api)
    server.stale = False
    server.posts = []
    if tls:
        server.socket = tls.wrap_socket(server.socket, server_side=True)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        yield server
    finally:
        server.shutdown()
        server.server_close()
        thread.join(2)


def flow(path):
    return [json.loads(line) for line in path.read_text().splitlines()]


class HealthwatchTest(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        for folder in ("run", "logs/healthwatch", "secrets"):
            (self.root / folder).mkdir(parents=True)
        self.alerts = watch.Alerts(self.root/"alerts.jsonl")
        self.dt = datetime(2026, 1, 5, 6, tzinfo=timezone.utc)

    def sample_sources(self, reports):
        (self.root / "current").symlink_to("releases/" + "a" * 40)
        env = {"FERTILE_PROFILE": "cloudbox", "FERTILE_MARKET_SOURCE": "ib"}
        with (patch.dict(os.environ, env, clear=True), patch.object(watch.signal, "signal"),
              patch.object(watch, "market", return_value=watch.result("ok", "fixture")),
              patch.object(watch, "services", side_effect=reports) as status,
              patch("builtins.print")):
            conf = watch.settings(self.root)
            for index in range(len(reports)):
                at = self.dt + timedelta(seconds=conf["interval_seconds"] * index)
                with patch.object(watch, "now", return_value=at):
                    watch.run(self.root, conf, once=True)
            self.assertEqual(status.call_count, len(reports))
        return self.root / "logs/healthwatch/samples.jsonl"

    def test_sample_source_does_not_fall_back_to_local_env_or_link(self):
        report = {"supervisor": "RUNNING", "services": {"web": {"enabled": True, "pid": 1,
                                                               "state": "RUNNING"}}}
        identity = {"profile": "stable", "market_source": "replay", "release": "b" * 40}
        samples = self.sample_sources([
            dict(report, deployment=dict(identity, extra="unrelated-value")), report,
            dict(report, deployment=["not-an-object"]),
            dict(report, deployment=dict(profile={}, market_source=2, release="unrelated-value")),
            OSError("status error"), RuntimeError("observer error"),
        ])
        lines = samples.read_text()
        self.assertNotIn("unrelated-value", lines)
        rows = [json.loads(line) for line in lines.splitlines()]
        self.assertEqual([{key: row[key] for key in identity} for row in rows],
                         [identity] + [dict.fromkeys(identity)] * 5)
        self.assertEqual(rows[1]["checks"]["supervisor:process"]["state"], "ok")
        self.assertEqual(rows[-2]["checks"]["supervisor:process"]["state"], "failed")
        self.assertEqual(rows[-1]["checks"]["healthwatch:runtime"]["state"], "failed")

    def test_mixed_sample_breaks_only_strict_source_gate(self):
        identity = {"profile": "stable", "market_source": "replay", "release": "b" * 40}
        report = {"supervisor": "RUNNING", "deployment": identity, "services": {
            "web": {"enabled": True, "pid": 1, "state": "RUNNING"}}}
        samples = self.sample_sources([report, report, dict(report, deployment=dict(identity, release=None))])
        end = json.loads(samples.read_text().splitlines()[1])["timestamp"]
        command = [sys.executable, "-B", str(watch.SCRIPTS / "soak_report.py"),
                   "--samples", str(samples), "--alerts", str(self.root / "logs/alerts/alerts.jsonl"),
                   "--output", str(self.root / "report.md"), "--require-hours", "0.001"]
        for flags, code in [(["--require-single-source", "--end", end], 0),
                            (["--require-single-source"], 1), ([], 0)]:
            result = subprocess.run(command + flags, text=True, capture_output=True)
            self.assertEqual(result.returncode, code, result.stderr)

    def tls(self):
        cert, key = (self.root / s for s in ("cert.pem", "key.pem"))
        subprocess.run(["openssl", "req", "-x509", "-newkey", "rsa:2048", "-days", "1", "-nodes",
                        "-subj", "/CN=127.0.0.1", "-addext", "subjectAltName=IP:127.0.0.1",
                        "-keyout", key, "-out", cert], check=True, capture_output=True)
        context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
        context.load_cert_chain(cert, key)
        env = patch.dict(os.environ, {"SSL_CERT_FILE": str(cert), "no_proxy": "127.0.0.1,localhost"})
        env.start()
        self.addCleanup(env.stop)
        return context

    def test_torn_utf8_tail_is_preserved_outside_the_journal_and_unblocks_replay(self):
        sender = watch.Delivery(self.root, self.alerts.path)
        self.alerts.notify(self.dt, {"api": watch.measured(False, "失败")})
        original = self.alerts.path.read_bytes()
        fragment = '{"detail":"中'.encode()[:-1]
        with self.alerts.path.open("ab") as output:
            output.write(fragment)
        restarted = watch.Alerts(self.alerts.path)
        self.assertEqual(restarted.published, {"api": "failed"})
        self.assertEqual(self.alerts.path.read_bytes(), original)
        archived, = self.root.glob("alerts.jsonl.partial-*")
        self.assertEqual(archived.read_bytes(), fragment)
        self.assertEqual(archived.stat().st_mode & 0o777, 0o600)
        restarted.notify(self.dt + timedelta(seconds=1), {"api": watch.measured(True, "就绪")})
        with (patch.object(watch, "webhook_url", return_value="https://example.invalid/events"),
              patch.object(watch, "build_opener") as opener):
            sender.drain(self.root, 1)
            self.assertEqual(sender.result["state"], "ok")
            posted = [json.loads(c.args[0].data)["event"] for c in opener.return_value.open.call_args_list]
            self.assertEqual(posted, ["failure", "recovery"])
        self.assertEqual(sender.offset, self.alerts.path.stat().st_size)

    def test_tail_repair_does_not_modify_linked_files(self):
        for link in ("hardlink_to", "symlink_to"):
            with self.subTest(link=link):
                target = self.root / (link + ".original")
                target.write_bytes(b'{"detail":"unfinished')
                journal = self.root / (link + ".jsonl")
                getattr(journal, link)(target)
                with self.assertRaises((OSError, ValueError)):
                    watch.prepare_journal(journal)
                self.assertEqual(target.read_bytes(), b'{"detail":"unfinished')

    def test_journal_keeps_original_bytes_when_archiving_fails(self):
        path = self.alerts.path
        self.alerts.notify(self.dt, {"test": watch.measured(False, "outage")})
        committed = path.read_bytes()
        tail = b'{"checks": "' + b'a' * 18000
        path.write_bytes(committed + tail)
        with patch.object(watch, "sync_dir", side_effect=OSError("storage unavailable")):
            with self.assertRaises(OSError):
                watch.prepare_journal(path)
        self.assertEqual(path.read_bytes(), committed + tail)
        watch.prepare_journal(path)
        self.assertEqual(path.read_bytes(), committed)
        self.assertTrue(all(p.read_bytes() == tail for p in self.root.glob("*.partial-*")))

    def test_invalid_cursor_cannot_silently_skip_records_or_disable_sampling(self):
        self.alerts.notify(self.dt, {"a": watch.measured(False, "outage")})
        cursor = self.root / "run/healthwatch-webhook.cursor"
        with (patch.object(watch, "webhook_url", return_value="https://example.invalid/events"),
              patch.object(watch, "build_opener") as opener):
            for text in ["invalid", "-1", "3"]:
                with self.subTest(cursor=text):
                    cursor.write_text(text)
                    sender = watch.Delivery(self.root, self.alerts.path)
                    sender.drain(self.root, 1)
                    self.assertEqual(sender.result["state"], "failed")
                    self.assertEqual(cursor.read_text(), text)
            opener.assert_not_called()
            self.alerts.notify(self.dt + timedelta(seconds=5), {"a": watch.measured(True, "ok")})
            cursor.write_text("0")
            sender.drain(self.root, 1)
            self.assertEqual(sender.result["state"], "ok")
            self.assertEqual(opener.return_value.open.call_count, 2)

    def test_cursor_reset_after_rotation_is_durable_even_with_no_new_entries(self):
        self.alerts.notify(self.dt, {"a": watch.measured(False, "outage")})
        sender = watch.Delivery(self.root, self.alerts.path)
        self.assertGreater(sender.offset, 0)
        self.alerts.path.rename(self.root / "previous.jsonl")
        self.alerts.path.touch()
        sender.drain(self.root, 1)
        self.assertEqual(int(sender.cursor.read_text()), 0)

    def test_valid_cursor_reopens_without_replacing_the_checkpoint(self):
        sender = watch.Delivery(self.root, self.alerts.path)
        with patch.object(watch, "atomic_text", wraps=watch.atomic_text) as replace:
            reopened = watch.Delivery(self.root, self.alerts.path)
            self.assertEqual(sender.offset, reopened.offset)
            replace.assert_not_called()

    def test_invalid_supervisor_reply_does_not_cancel_backup_or_disk_probes(self):
        conf = watch.settings(self.root)
        with patch.object(watch, "services", return_value={"supervisor": "RUNNING", "services": []}):
            checks, _ = watch.observe(self.root, conf, watch.Backup(self.root),
                                   watch.Delivery(self.root, self.alerts.path), True)
        self.assertEqual(checks["supervisor:process"]["state"], "failed")
        self.assertIn("disk:free", checks)
        self.assertEqual(checks["backup:schedule"]["state"], "skipped")

    def test_complete_json_without_newline_keeps_the_record_separate(self):
        self.alerts.notify(self.dt, {"api": watch.measured(False, "outage")})
        path = self.alerts.path
        initial = path.read_bytes()
        path.write_bytes(initial[:-1])
        restarted = watch.Alerts(path)
        self.assertEqual(path.read_bytes(), initial)
        restarted.notify(self.dt + timedelta(seconds=1), {"api": watch.measured(True, "restored")})
        self.assertEqual([r["event"] for r in flow(path)], ["failure", "recovery"])
        self.assertEqual(list(self.root.glob("*.partial-*")), [])

    def test_complete_corrupt_lines_are_not_silently_dropped(self):
        path = self.alerts.path
        path.write_bytes(b'{"event":\n')
        with self.assertRaises(ValueError):
            watch.Alerts(path)
        self.assertEqual(path.read_bytes(), b'{"event":\n')

    def test_transitions_share_one_flush_and_do_not_publish_on_write_error(self):
        failures = {str(i): watch.measured(False, "down") for i in range(25)}
        with patch.object(watch.os, "fsync", wraps=os.fsync) as sync:
            self.alerts.notify(self.dt, failures)
            self.assertEqual(sync.call_count, 1)
            self.alerts.notify(self.dt, failures)
            self.assertEqual(sync.call_count, 1)
        self.assertEqual([r["check"] for r in flow(self.alerts.path)], list(failures))
        self.assertEqual(watch.Alerts(self.alerts.path).sent, self.alerts.sent)
        with patch.object(watch.os, "fsync", side_effect=OSError("disk unavailable")):
            with self.assertRaises(OSError):
                self.alerts.notify(self.dt, {"api": watch.measured(False, "unavailable")})
        self.assertNotIn("api", self.alerts.published)

    def test_wall_clock_correction_does_not_hide_a_new_outage(self):
        ahead = self.dt + timedelta(days=2)
        self.alerts.notify(ahead, {"a": watch.measured(False, "outage")})
        self.alerts.notify(ahead + timedelta(seconds=1), {"a": watch.measured(True, "restored")})
        restarted = watch.Alerts(self.alerts.path)
        restarted.notify(self.dt, {"a": watch.measured(False, "second outage")})
        restarted.notify(self.dt + timedelta(seconds=1), {"a": watch.measured(True, "ok")})
        self.assertEqual([r["event"] for r in flow(self.alerts.path)],
                         ["failure", "recovery", "failure", "recovery"])

    def test_http_protocol_failure_is_local_and_retries_the_same_alert(self):
        sender = watch.Delivery(self.root, self.alerts.path)
        self.alerts.notify(self.dt, {"test": watch.measured(False, "unreachable")})
        with (patch.object(watch, "webhook_url", return_value="https://example.invalid/events"),
              patch.object(watch, "build_opener") as opener):
            send = opener.return_value.open
            send.side_effect = BadStatusLine("private-endpoint")
            sender.drain(self.root, 1)
            self.assertEqual(sender.result["state"], "failed")
            self.assertNotIn("private-endpoint", str(sender.result))
            self.assertEqual(sender.offset, 0)
            self.assertEqual(watch.public_ready("https://example.invalid", 1)["state"], "failed")
            send.side_effect = None
            sender.drain(self.root, 1)
            self.assertEqual(sender.result["state"], "ok")
            self.assertEqual(send.call_args_list[0].args[0].data, send.call_args.args[0].data)

    def test_failed_cursor_commit_is_retried_before_advancing(self):
        sender = watch.Delivery(self.root, self.alerts.path)
        self.alerts.notify(self.dt, {"a": watch.measured(False, "outage")})
        with (patch.object(watch, "webhook_url", return_value="https://example.invalid/events"),
              patch.object(watch, "build_opener") as opener):
            with patch.object(watch, "atomic_text", side_effect=OSError("storage unavailable")):
                sender.drain(self.root, 1)
            self.assertEqual(sender.result["state"], "failed")
            self.assertEqual(sender.offset, 0)
            self.assertEqual(int(sender.cursor.read_text()), 0)
            sender.drain(self.root, 1)
            first, second = opener.return_value.open.call_args_list
            self.assertEqual(first.args[0].headers, second.args[0].headers)
            self.assertEqual(sender.offset, self.alerts.path.stat().st_size)
            self.assertEqual(int(sender.cursor.read_text()), sender.offset)

    def test_failed_http_responses_are_closed(self):
        sender = watch.Delivery(self.root, self.alerts.path)
        self.alerts.notify(self.dt, {"api": watch.measured(False, "outage")})
        with (patch.object(watch, "webhook_url", return_value="https://example.invalid/events"),
              patch.object(watch, "build_opener") as opener):
            for action in (lambda: watch.public_ready("https://example.invalid", 1),
                           lambda: sender.drain(self.root, 1)):
                body = BytesIO(b"unavailable")
                opener.return_value.open.side_effect = HTTPError(
                    "https://example.invalid", 503, "unavailable", {}, body)
                action()
                self.assertTrue(body.closed)
            self.assertEqual(sender.offset, 0)

    def test_invalid_backup_time_fails_before_scheduling(self):
        config = self.root / "health.yaml"
        for value in ('"3:00"', '"24:00"', 'false'):
            with self.subTest(value=value), patch.dict(os.environ, {"FERTILE_HEALTH_CONFIG": str(config)}):
                config.write_text(f"backup_at_utc: {value}\n")
                with self.assertRaisesRegex(ValueError, "backup_at_utc"):
                    watch.settings(self.root)

    def test_durable_transition_dedup_and_recovery(self):
        key = "service:finance-api:ready"
        def step(seconds, ok, journal):
            journal.notify(self.dt + timedelta(seconds=seconds), {key: watch.measured(ok, "fixture")})
        step(0, True, self.alerts)
        step(1, False, self.alerts)
        step(31, False, self.alerts)
        restarted = watch.Alerts(self.alerts.path)
        step(50, False, restarted)
        step(55, True, restarted)
        step(60, False, restarted)
        step(61, True, restarted)
        step(62, False, restarted)
        step(901, False, restarted)
        step(910, True, restarted)
        step(960, True, restarted)
        alerts = flow(self.alerts.path)
        self.assertEqual([r["event"] for r in alerts], ["failure", "recovery", "failure", "recovery"])
        self.assertEqual(len({r["id"] for r in alerts}), 4)

    def test_ib_key_waiting_status_notifies_once_and_clears_when_ready(self):
        key = "service:ib-gateway:ib-key"
        row = {"enabled": True, "state": "RUNNING", "pid": 123,
               "application_state": "waiting_for_2fa", "application_code": "fixture-private-value"}
        report = {"supervisor": "RUNNING", "services": {"ib-gateway": row}}
        checks = watch.service_checks(report)
        self.assertEqual(checks["service:ib-gateway:process"]["state"], "ok")
        self.assertEqual(checks[key], watch.result("failed", "waiting_for_2fa (ib_key_confirmation_required)",
                                                  code="ib_key_confirmation_required"))
        self.alerts.notify(self.dt, checks)
        self.alerts.notify(self.dt + timedelta(seconds=1), checks)
        row["application_state"] = "ready"
        checks = watch.service_checks(report)
        self.assertEqual(checks[key], watch.result("ok", "ready"))
        self.alerts.notify(self.dt + timedelta(seconds=2), checks)
        self.assertEqual([(x["check"], x["event"], x["detail"]) for x in flow(self.alerts.path)],
                         [(key, "failure", "waiting_for_2fa (ib_key_confirmation_required)"),
                          (key, "recovery", "ready")])
        row.update(state="disabled", application_state="waiting_for_2fa")
        self.assertEqual(watch.service_checks(report)[key], watch.result("skipped", "disabled"))

    def test_public_https_failure_is_independent_and_requires_a_real_json_ready(self):
        tls = self.tls()
        with serving() as local:
            rows = {"finance-api": {"enabled": True, "ready_url": f"http://127.0.0.1:{local.server_port}/healthz/ready",
                                    "state": "RUNNING", "pid": 123, "live_url": None, "ready": 200}}
            def sample(origin):
                checks = watch.service_checks({"supervisor": "RUNNING", "services": rows})
                checks["public:ready"] = watch.public_ready(origin, timeout=1)
                self.assertEqual(checks["service:finance-api:ready"]["state"], "ok")
                self.alerts.notify(watch.now(), checks)
                return checks["public:ready"]["state"]
            with serving(tls) as public:
                port = public.server_port
                origin = f"https://127.0.0.1:{port}"
                self.assertEqual(sample(origin), "ok")
            self.assertEqual(sample(origin), "failed")
            self.assertEqual(sample(origin), "failed")
            with serving(tls, port) as public:
                self.assertEqual(sample(origin), "ok")
                public.redirect = True
                self.assertEqual(watch.public_ready(origin, timeout=1)["state"], "failed")
            self.assertEqual([(x["check"], x["event"]) for x in flow(self.alerts.path)],
                             [("public:ready", "failure"), ("public:ready", "recovery")])
            self.assertEqual(watch.public_ready(None, 1)["state"], "skipped")

    def test_settings_and_independent_disk_failure(self):
        config = self.root / "watch.yaml"
        config.write_text("public_origin: https://test.invalid\nbackup_at_utc: null\n")
        with patch.dict(os.environ, {"FERTILE_HEALTH_CONFIG": str(config)}, clear=True):
            self.assertEqual(watch.settings(self.root)["public_origin"], "https://test.invalid")
        with patch.dict(os.environ, {"FERTILE_HEALTH_CONFIG": str(config),
                                    "FERTILE_PUBLIC_ORIGIN": "https://chosen.invalid"}, clear=True):
            conf = watch.settings(self.root)
        self.assertEqual(conf["public_origin"], "https://chosen.invalid")
        conf.update(disk_path=str(self.root / "missing"), public_origin=None)
        observer = watch.Delivery(self.root, self.alerts.path)
        rows = {
            "supervisor": "RUNNING", "services": {"web": {"enabled": True, "state": "RUNNING",
                "pid": 100, "live_url": "http://localhost/healthz/live", "live": 200,
                "ready_url": "http://localhost/healthz/ready", "ready": 200}}}
        with patch("healthwatch.services", return_value=rows):
            checks, _ = watch.observe(self.root, conf, watch.Backup(self.root), observer, once=True)
        self.assertEqual(checks["disk:free"]["state"], "failed")
        self.assertEqual(checks["service:web:ready"]["state"], "ok")
        self.assertEqual(checks["public:ready"]["state"], "skipped")
        self.assertEqual(checks["backup:age"]["state"], "failed")
        self.assertEqual(checks["healthwatch:runtime"]["state"], "ok")

    def test_default_settings_skip_public_http_and_alerts(self):
        with patch.dict(os.environ, {}, clear=True):
            conf = watch.settings(self.root)
        self.assertIsNone(conf["public_origin"])
        services = {"supervisor": "RUNNING", "services": {}}
        delivery = watch.Delivery(self.root, self.alerts.path)
        with patch.object(watch, "services", return_value=services), \
             patch.object(watch, "build_opener") as build_opener:
            checks, _ = watch.observe(self.root, conf, watch.Backup(self.root), delivery, once=True)
        build_opener.assert_not_called()
        self.assertEqual(checks["public:ready"], {"state": "skipped", "detail": "public origin not configured"})
        self.alerts.notify(self.dt, {"public:ready": checks["public:ready"]})
        self.assertEqual(flow(self.alerts.path), [])

    def test_explicit_settings_probe_public_readiness(self):
        origin = "https://production.example.test:8443/"
        config = self.root / "watch.yaml"
        config.write_text(f"public_origin: {origin}\n")
        sources = ({"FERTILE_PUBLIC_ORIGIN": origin}, {"FERTILE_HEALTH_CONFIG": str(config)})
        services = {"supervisor": "RUNNING", "services": {}}
        delivery = watch.Delivery(self.root, self.alerts.path)
        for env in sources:
            with self.subTest(source=next(iter(env))):
                with patch.dict(os.environ, env, clear=True):
                    conf = watch.settings(self.root)
                with patch.object(watch, "services", return_value=services), \
                     patch.object(watch, "http_json", return_value=(200, {
                         "status": "ready", "checks": [{"ok": True, "required": True}],
                     })) as http_json:
                    checks, _ = watch.observe(self.root, conf, watch.Backup(self.root), delivery, once=True)
                http_json.assert_called_once_with(origin.rstrip("/") + "/healthz/ready", conf["timeout_seconds"])
                self.assertEqual(checks["public:ready"]["state"], "ok")

    def test_invalid_public_origin_is_rejected_before_sampling(self):
        for origin in ("http://test.invalid", "https://", "https://test.invalid/path", "https://test.invalid?",
                       "https://test.invalid#", "https://@test.invalid", "https://test.invalid:",
                       "https://test.invalid:0", "https://test.invalid:65536", "https://test.invalid:abc",
                       "https://test.invalid\\other", "https://test.invalid/%20", "https://test.invalid\n",
                       "https://[::1]test.invalid"):
            with self.subTest(origin=origin), patch.dict(os.environ, {"FERTILE_PUBLIC_ORIGIN": origin}, clear=True):
                with self.assertRaisesRegex(ValueError, "public_origin must be an HTTPS origin"):
                    watch.settings(self.root)

    def test_research_export_reads_real_journal_without_transferring_service_details(self):
        import research_signal_export as export

        samples = self.root / "logs/healthwatch/samples.jsonl"
        approval = self.root / "secrets/monitor.json"
        shared = self.root / "signals"
        shared.mkdir()
        shared.chmod(0o2750)
        instant = watch.now()
        permit = {
            "schema": "research-monitor.v1", "profile": "development", "authorized": True,
            "expires_at": int(instant.timestamp()) + 600, "max_age": 60, "max_feed_age_ms": 240000,
        }
        approval.write_text(json.dumps(permit))
        approval.chmod(0o600)
        with serving() as local:
            address = f"http://127.0.0.1:{local.server_port}/healthz/ready"
            rows = {
                name: {"enabled": True, "ready_url": address, "ready": 200,
                       "state": "RUNNING", "pid": 123}
                for name in ("finance-api", "finance-collector")
            }
            for name in ("ib-gateway", "finance-live-decision", "finance-accounts"):
                rows[name] = {"enabled": False, "state": "disabled"}
            checks = watch.service_checks({"supervisor": "RUNNING", "services": rows})
            checks["healthwatch:runtime"] = watch.result("ok", "sample recorded")
            checks["market:fresh"] = watch.market(rows, timeout=1)
            watch.append_records(samples, [{
                "timestamp": watch.iso(instant), "interval_seconds": 30, "checks": checks,
            }])
        before = samples.read_bytes()
        with patch.object(export, "active", return_value=False), patch.object(export, "clock_error", return_value=0):
            self.assertTrue(export.refresh(shared, approval, samples))
            value = json.loads((shared / "signals.json").read_bytes())
            self.assertEqual(value["schema"], "research-signals.v2")
            self.assertEqual(value["feed_age_ms"], 120000)
            self.assertEqual(value["observed"], int(instant.timestamp()))
            self.assertNotIn("checks", value)
            self.assertNotIn("source", value)
            self.assertNotIn("pid", value)
            with patch.object(export, "clock_error", side_effect=export.Blocked("clock_unsynchronized")):
                self.assertFalse(export.refresh(shared, approval, samples))
                self.assertEqual(json.loads((shared / "signals.json").read_bytes())["reason"], "clock_unsynchronized")
        self.assertEqual(samples.read_bytes(), before)
        # The installed entry point must replace any previously valid grant by
        # a veto if the independent business permission is removed.
        approval.unlink()
        result = subprocess.run(
            [sys.executable, "-I", "-B", export.__file__, "--samples", samples, "--approval", approval,
             "--output", shared], capture_output=True, timeout=10,
        )
        self.assertEqual((result.returncode, result.stdout, result.stderr), (2, b"", b""))
        self.assertFalse(json.loads((shared / "signals.json").read_bytes())["authorized"])

    def test_market_age_missing_endpoint_and_disabled_collector(self):
        with serving() as api:
            rows = {"finance-api": {"enabled": True, "state": "RUNNING",
                                    "ready_url": f"http://127.0.0.1:{api.server_port}/healthz/ready"}}
            self.assertEqual(watch.market(rows, 1)["max_age_seconds"], 120)
            self.assertEqual(watch.market(rows, 1)["state"], "ok")
            api.stale = True
            self.assertEqual(watch.market(rows, 1)["state"], "failed")
            api.missing = True
            self.assertEqual(watch.market(rows, 1)["state"], "skipped")
            rows["finance-collector"] = {"enabled": False, "state": "disabled"}
            self.assertEqual(watch.market(rows, 1)["state"], "skipped")

    def test_optional_webhook_uses_tls_replays_cursor_and_never_logs_secret(self):
        tls = self.tls()
        sender = watch.Delivery(self.root, self.alerts.path)
        with serving(tls) as remote:
            path = self.root/"secrets/alerts.env"
            path.write_text(f"ALERT_WEBHOOK_URL=https://127.0.0.1:{remote.server_port}/private-token\n")
            path.chmod(0o644)
            self.alerts.notify(self.dt, {"test": watch.measured(False, "unreachable")})
            sender.drain(self.root, 1)
            self.assertEqual(sender.result["state"], "failed")
            self.assertEqual(remote.posts, [])
            path.chmod(0o600)
            restarted = watch.Delivery(self.root, self.alerts.path)
            restarted.drain(self.root, 1)
            restarted.drain(self.root, 1)
            self.assertEqual(len(remote.posts), 1)
            self.assertEqual(remote.posts[0][0], flow(self.alerts.path)[0]["id"])
            path.unlink()
            self.alerts.notify(self.dt + timedelta(seconds=1), {"test": watch.measured(True, "restored")})
            restarted.drain(self.root, 1)
            self.assertEqual(restarted.result["state"], "skipped")
            self.assertNotIn("private-token", self.alerts.path.read_text())

    def test_backup_scheduler_only_counts_finished_snapshots(self):
        root = self.root
        due = self.dt
        dated = root/"backups"/due.strftime("%Y%m%dT%H%M%S.%fZ")
        dated.mkdir(parents=True)
        (dated/"snapshot.json").write_text("{}")
        self.assertIsNone(watch.latest_backup(root))
        (dated/"SHA256SUMS").write_text("fixture")
        self.assertIsNone(watch.latest_backup(root))
        box = watch.Box(monitor_root=root)
        (dated/"snapshot.json").write_text(json.dumps(dict(
            stamp=dated.name, purpose="scheduled-or-manual", has_database=True,
            database=box.db, source=box.source, instance_id=box.snapshot_id())))
        self.assertEqual(watch.latest_backup(root), due)
        b = watch.Backup(root)
        with patch("healthwatch.subprocess.Popen") as launch:
            self.assertEqual(b.schedule({"backup_at_utc": "03:00"}, due, due, False)["state"], "ok")
            launch.assert_not_called()
            later = due + timedelta(days=1)
            b.schedule({"backup_at_utc": "03:00"}, later, due, False)
            launch.assert_called_once()
            launch.return_value.poll.return_value = 2
            self.assertEqual(b.schedule({"backup_at_utc": "03:00"}, later, due, False)["state"], "failed")
            b.schedule({"backup_at_utc": "03:00"}, later + timedelta(seconds=60), due, False)
            self.assertEqual(launch.call_count, 1)


if __name__ == "__main__":
    unittest.main()
