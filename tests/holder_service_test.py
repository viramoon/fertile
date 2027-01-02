"""Synthetic Web holder socket, with no external services or credentials."""

import json
from pathlib import Path
import secrets
import socket
import sys
import unittest
from unittest.mock import Mock, patch

sys.path.insert(0, str(Path(__file__).resolve().parent))
import host_setup_test as fixtures
import production_test
from host_config import Refused, initialize, read, write
from host_drive import seal, unseal
from smtp_fixture import send_local
from host_holder import holder_service, invoke


class Holder(unittest.TestCase):
    def setUp(self):
        self.setup = fixtures.Setup()
        self.addCleanup(self.setup.doCleanups)
        self.setup.setUp()
        self.setup.console()
        self.app = self.setup.app
        self.request = {
            "action": "status",
            "args": {},
            "revision": self.app.config.revision(),
            "binding": secrets.token_hex(32),
            "confirmation": None,
        }

    def test_holder_session_and_credential_lifecycle(self):
        self.assertFalse(invoke(self.app, self.request)["status"]["theta"])
        value = secrets.token_urlsafe(20)
        action = {**self.request, "action": "theta", "args": {"value": value}}
        for invalid in (None, "incorrect"):
            with self.assertRaises(Refused):
                invoke(self.app, dict(action, confirmation=invalid))
        self.assertFalse(self.app.config.theta.exists())
        response = invoke(self.app, dict(action, confirmation=self.setup.key))
        self.assertTrue(response["status"]["theta"])
        self.assertNotIn(value, json.dumps(response))
        remove = dict(
            self.request,
            action="remove-credential",
            args={"source": "theta"},
            confirmation=self.setup.key,
        )
        with self.assertRaisesRegex(Refused, "changed"):
            invoke(self.app, remove)
        remove["revision"] = response["status"]["revision"]
        with self.assertRaises(Refused):
            invoke(self.app, dict(remove, args={"source": "../web.env"}))
        self.assertFalse(invoke(self.app, remove)["status"]["theta"])
        self.assertFalse(self.app.config.theta.exists())
        self.assertFalse(self.app.strategy.children)
        initialize(self.setup.private, "rotate", fixtures.Terminal())
        with self.assertRaisesRegex(Refused, "auth"):
            invoke(self.app, self.request)

    def test_only_production_has_a_private_socket(self):
        path = self.app.root / "run/production/holder.sock"
        with holder_service(self.app):
            self.assertFalse(path.exists())
        self.app.production = Mock()
        self.app.production.summary.return_value = {"enabled": False}
        with holder_service(self.app):
            self.assertEqual(path.stat().st_mode & 0o777, 0o600)
            for update, allowed in [
                ({}, True),
                ({"action": "login"}, False),
                ({"binding": ""}, False),
                ({"extra": "field"}, False),
            ]:
                with socket.socket(socket.AF_UNIX) as client:
                    client.settimeout(3)
                    client.connect(str(path))
                    client.sendall(json.dumps({**self.request, **update}).encode())
                    client.shutdown(socket.SHUT_WR)
                    with client.makefile("rb") as response:
                        body = json.load(response)
                self.assertEqual("status" in body, allowed, body)
                self.assertNotIn(self.setup.key, json.dumps(body))
        self.assertFalse(path.exists())

    def test_drive_migration_readonly_actions_allowed(self):
        from host_holder import ALLOWED, SENSITIVE

        for action in ("drive-migration-preflight", "drive-migration-status"):
            self.assertIn(action, ALLOWED)
            self.assertNotIn(action, SENSITIVE)
        status_reply = invoke(
            self.app, {**self.request, "action": "drive-migration-status", "args": {}}
        )
        self.assertIn("status", status_reply)
        with self.assertRaisesRegex(Refused, "^drive$"):
            invoke(self.app, {**self.request, "action": "drive-migration-preflight", "args": {}})


class Mail(unittest.TestCase):
    def setUp(self):
        production_test.Production.setUp(self)
        self.mail = self.app.mail
        self.binding = secrets.token_hex(32)
        self.account = {
            "host": "smtp.example.test",
            "tls": "implicit",
            "port": 465,
            "username": "sender-account",
            "password": 'synthetic "pass" = \\',
            "from": "sender@example.test",
            "to": "owner@example.test",
        }

    def call(self, operation, **kwargs):
        payload = dict(
            action="production",
            args={"smtp": {"operation": operation, **kwargs}},
            confirmation=self.key,
            binding=self.binding,
            revision=self.cfg.revision(),
        )
        if operation == "remove":
            payload.update(action="remove-credential", args={"source": "smtp"})
        result = invoke(self.app, payload)["status"]
        for secret in (
            self.key,
            self.account["host"],
            self.account["username"],
            self.account["from"],
            self.account["to"],
            self.account["password"],
        ):
            self.assertNotIn(json.dumps(secret), json.dumps(result))
        return result

    def attempt(self, outcome):
        with patch("host_smtp.send_test", return_value=outcome) as test:
            self.call("test")
            self.mail.worker.join(3)
            test.assert_called_once()
        return self.app.status()["mail"]["test"]

    def test_auth_input_and_legacy_files(self):
        req = dict(
            action="production",
            args={"smtp": {"operation": "save", "account": self.account}},
            confirmation=None,
            binding=self.binding,
            revision=self.cfg.revision(),
        )
        with self.assertRaisesRegex(Refused, "auth"):
            invoke(self.app, req)
        with self.assertRaisesRegex(Refused, "auth"):
            self.app.dispatch("production", req["args"], req["revision"], self.session)
        with self.assertRaises(Refused):
            invoke(self.app, dict(req, confirmation=self.key, args=dict(req["args"], value={})))
        for invalid in (
            {"host": "localhost"},
            {"host": "smtp.example.test:465"},
            {"host": "127.0.0.1"},
            {"port": 25},
            {"port": True},
            {"tls": "none"},
            {"username": "a:b"},
            {"to": "a@b.example,c@d.example"},
            {"from": "a@b.example\nTo:c@d.example"},
            {"password": ""},
            {"password": "\r"},
            {"path": "/tmp/a"},
        ):
            with self.subTest(invalid=invalid), self.assertRaises(Refused):
                self.call("save", account=dict(self.account, **invalid))
        self.assertFalse(self.cfg.smtp.exists())
        write(self.mail.env, b"WEB_SMTP_HOST=manual.example.test")
        with self.assertRaisesRegex(Refused, "smtp_manual"):
            self.call("save", account=self.account)
        with self.assertRaisesRegex(Refused, "smtp_manual"):
            self.call("remove")
        self.assertEqual(read(self.mail.env), b"WEB_SMTP_HOST=manual.example.test")

    def test_lifecycle_and_test_binding(self):
        with (
            patch("host_smtp.send_test") as transport,
            patch.object(self.owner, "changed") as change,
        ):
            state = self.call("save", account=self.account)
            self.assertTrue(state["smtp"])
            self.assertNotIn("smtp", self.cfg.market_paths)
            self.assertEqual(self.cfg.smtp.stat().st_mode & 0o777, 0o600)
            transport.assert_not_called()
            change.assert_not_called()
        self.assertFalse(self.mail.env.exists())
        with self.assertRaisesRegex(Refused, "smtp_test"):
            self.call("apply")
        self.assertEqual(self.attempt("accepted"), "accepted")
        with self.assertRaisesRegex(Refused, "smtp_wait"):
            self.call("test")
        self.assertTrue(self.call("apply")["mail"]["current"])
        first = read(self.mail.env)
        path = self.mail.active_file()
        self.assertNotIn(self.account["username"].encode(), first)
        self.assertEqual(
            json.loads(read(path)), {k: self.account[k] for k in ("username", "password")}
        )
        self.call("save", account=dict(self.account, password="rotated"))
        with self.assertRaisesRegex(Refused, "smtp_test"):
            self.call("apply")
        self.mail.next_test = 0
        self.assertEqual(self.attempt("login_failed"), "login_failed")
        with self.assertRaisesRegex(Refused, "smtp_test"):
            self.call("apply")
        self.assertEqual(read(self.mail.env), first)
        self.mail.next_test = 0
        self.attempt("accepted")
        self.call("apply")
        self.assertFalse(path.exists())
        second = self.mail.active_file()
        self.assertEqual(json.loads(read(second))["password"], "rotated")
        runtime = self.root / "config/runtime.env"
        previous = runtime.read_text()
        runtime.write_text(previous + "FERTILE_ENABLE_WEB_NOTIFIER=1\n")
        with self.assertRaisesRegex(Refused, "smtp_stop"):
            self.call("remove")
        runtime.write_text(previous)
        self.assertFalse(self.call("remove")["smtp"])
        self.assertFalse(self.mail.env.exists() or second.exists() or self.cfg.smtp.exists())

    def test_failed_publication_preserves_working_identity(self):
        self.call("save", account=self.account)
        self.attempt("accepted")
        self.call("apply")
        before = read(self.mail.env)
        active = self.mail.active_file()
        self.call("save", account=dict(self.account, username="another-sender"))
        self.mail.next_test = 0
        self.attempt("accepted")

        def interrupted(path, raw):
            if path == self.mail.env:
                raise OSError
            write(path, raw)

        with patch("host_smtp.write", side_effect=interrupted), self.assertRaises(OSError):
            self.call("apply")
        self.assertEqual(read(self.mail.env), before)
        self.assertEqual(list(self.cfg.directory.glob("web-smtp-*.json")), [active])

    def test_restore_carries_only_draft_and_invalidates_test(self):
        self.call("save", account=self.account)
        self.attempt("accepted")
        passphrase = secrets.token_urlsafe(32)
        raw = seal("fixture", self.cfg.export(), passphrase)
        restored = unseal("fixture", raw, passphrase)
        self.assertEqual(restored, {"smtp": self.account})
        self.assertNotIn(self.account["username"].encode(), raw)
        self.app.save(restored)
        self.assertEqual(self.app.status()["mail"]["test"], "untested")
        with self.assertRaisesRegex(Refused, "smtp_test"):
            self.call("apply")
        self.assertFalse(self.mail.env.exists())

    def test_loopback_tls_and_starttls(self):
        for tls, port in (("implicit", 465), ("starttls", 587)):
            with self.subTest(tls=tls):
                result, body = send_local(self.root, dict(self.account, tls=tls, port=port))
                self.assertEqual(result, "accepted")
                self.assertIn(b"Subject: Fertile SMTP test", body)
                self.assertNotIn(self.account["password"].encode(), body)

    def test_private_destination_rejected(self):
        self.call("save", account=self.account)
        with (
            patch("host_smtp.socket.getaddrinfo", return_value=[(0, 0, 0, "", ("127.0.0.1", 465))]),
            patch("host_smtp.subprocess.run") as send,
        ):
            self.call("test")
            self.mail.worker.join(3)
            send.assert_not_called()
        self.assertEqual(self.app.status()["mail"]["test"], "unreachable")


if __name__ == "__main__":
    unittest.main()
