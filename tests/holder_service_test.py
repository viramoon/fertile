"""Synthetic Web holder socket, with no external services or credentials."""

import json
from pathlib import Path
import secrets
import socket
import sys
import unittest
from unittest.mock import Mock

sys.path.insert(0, str(Path(__file__).resolve().parent))
import host_setup_test as fixtures
from host_config import Refused, initialize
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


if __name__ == "__main__":
    unittest.main()
