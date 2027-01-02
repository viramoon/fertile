"""Offline tests for the local console. No user configuration or broker credentials."""

import hashlib
import http.client
import io
import json
import os
from pathlib import Path
import secrets
import shutil
import sqlite3
import stat
import subprocess
import sys
from tempfile import TemporaryDirectory
import threading
import time
import unittest
from unittest.mock import patch

REPO = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO / "scripts"))
import fertile_admin
from host_config import (
    Config,
    Refused,
    admin_token,
    exclusive,
    initialize,
    private_dir,
    read,
    write,
)
from host_drive import profile, seal, unseal
from host_setup import Console, Server
from ibkr_config import load_ibkr
import systemd_units

PAPER = {
    "mode": "paper",
    "account": "DU" + str(1200),
    "username": "synthetic",
    "password": "test = access",
}
LIVE = {**PAPER, "mode": "live", "account": PAPER["account"][1:]}
API_KEY = secrets.token_urlsafe(32)
PASSWORD = secrets.token_urlsafe(32)
DRIVE = '[backup]\ntype = drive\nroot_folder_id = test-folder-only\ntoken = {"access_token":"example","refresh_token":"fake-token"}\n'


class Terminal(io.StringIO):
    def isatty(self):
        return True


class Setup(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(TemporaryDirectory())).resolve()
        for name in ("run", "config", "data/replay"):
            (self.root / name).mkdir(parents=True)
        self.runtime = self.root / "config/runtime.env"
        self.runtime.write_text(
            "FERTILE_MARKET_SOURCE=replay\nFERTILE_ENABLE_STRATEGY_SYNC=0\n"
        )
        self.control = self.root / "run/control.lock"
        self.control.touch(mode=0o600)
        self.private = private_dir(self.root / "secrets")
        self.release = self.root / "releases" / ("a" * 40)
        self.release.mkdir(parents=True)
        (self.release / "fertile").symlink_to(REPO)

    def console(self):
        initialize(self.private, "initialize", Terminal())
        self.key = admin_token(self.private)
        self.app = Console(self.root, self.release)
        self.session = self.app.authenticate("login", self.key)
        self.addCleanup(self.app.strategy.stop)

    def invoke(self, action, **kwargs):
        return self.app.dispatch(
            action, kwargs, self.app.config.revision(), self.session
        )

    def test_retired_stock_feed_cannot_start_or_resume_but_can_be_reconciled_and_disabled(self):
        self.console()
        self.invoke("ibkr", value=PAPER)
        self.invoke("strategy-source", enabled=True)
        module = self.release / "finance/python/fertile_finance/data_layer/databento.py"
        module.parent.mkdir(parents=True)
        module.touch()
        strategy = self.app.strategy
        self.assertTrue(strategy.status()["ibFeedRetired"])
        with patch("host_strategy.subprocess.Popen") as spawn:
            with self.assertRaisesRegex(Refused, "ib_retired"):
                self.invoke("start", auto=True)
            strategy.auto.write_text("prior-binding")
            strategy.resume()
            self.assertEqual(strategy.failure, "resume")
            self.assertFalse(strategy.children)
            spawn.assert_not_called()
        self.invoke("strategy-source", enabled=False)
        self.assertFalse(strategy.local_feed.exists())
        self.assertFalse(strategy.auto.exists())
        with self.assertRaisesRegex(Refused, "ib_retired"):
            self.invoke("strategy-source", enabled=True)
        self.assertEqual(strategy.source, "replay")

    def test_research_and_default_install_have_no_admin_or_listener(self):
        self.assertFalse(fertile_admin.parser().parse_args(["install"]).setup)
        self.assertTrue(fertile_admin.parser().parse_args(["install", "--setup"]).setup)
        self.assertEqual(fertile_admin.parser().parse_args(["setup"]).action, "setup")
        with self.assertRaises(FileNotFoundError):
            Console(self.root, self.release)
        self.assertFalse((self.private / "web.env").exists())
        with self.assertRaises(Refused):
            initialize(self.private, "initialize", io.StringIO())
        self.assertFalse((self.private / "web.env").exists())
        rendered = systemd_units.render(
            self.root, self.release.name, "fertile", "fertile", mounts=set()
        )
        systemd_units.validate_units(rendered)
        self.assertIn("User=fertile", rendered["fertile-host-setup.service"])
        self.assertIn("condition host-setup", rendered["fertile-host-setup.service"])

    def test_admin_only_once_rotation_logout_and_disable(self):
        tty = Terminal()
        initialize(self.private, "initialize", tty)
        self.console()
        self.assertIn(self.key, tty.getvalue())
        retry = Terminal()
        initialize(self.private, "initialize", retry)
        self.assertFalse(retry.getvalue())
        self.assertEqual(admin_token(self.private), self.key)
        self.app.authenticate("logout", self.session)
        with self.assertRaises(Refused):
            self.app.authenticate("status", self.session)
        session = self.app.authenticate("login", self.key)
        initialize(self.private, "rotate", Terminal())
        self.assertNotEqual(admin_token(self.private), self.key)
        with self.assertRaises(Refused):
            self.app.authenticate("status", session)
        initialize(self.private, "disable", Terminal())
        with self.assertRaises(FileNotFoundError):
            Console(self.root, self.release)

    def test_install_setup_prepares_only_an_explicit_gateway_without_login(self):
        cli = fertile_admin
        for gateway in (False, True):
            args = cli.parser().parse_args(
                ["install", "--setup"] + (["--with-gateway"] if gateway else [])
            )
            with (
                self.subTest(gateway=gateway),
                patch.object(cli.host, "ROOT", self.root),
                patch.object(cli.trx, "current", return_value=self.release.name),
                patch.object(cli.trx, "owned"), patch.object(cli.trx, "verify"),
                patch.object(cli.trx, "systemctl") as systemctl,
                patch.object(cli.host, "free_ports") as ports,
                patch.object(cli.host, "setup_packages", return_value=["synthetic"]) as packages,
                patch.object(cli.host, "install_dependencies") as install,
                patch.object(cli.host, "user", return_value="123") as user,
                patch.object(cli, "setup_pid", side_effect=["0", "123"]),
                patch.object(sys, "stdout", Terminal()),
            ):
                cli.setup_console(args)
                packages.assert_called_once_with(gateway)
                install.assert_called_once_with(["synthetic"])
                ports.assert_called_once_with([8091])
                helper = self.release / "fertile/scripts/host_setup.py"
                expected = [
                    (*cli.host.SYSTEM_PYTHON, helper, "initialize"),
                    (*cli.host.SYSTEM_PYTHON, helper, "ready"),
                ]
                if gateway:
                    expected.insert(0, ("/bin/bash", helper.with_name("install-ibgateway.sh")))
                self.assertEqual([row.args for row in user.call_args_list], expected)
                self.assertEqual([row.args for row in systemctl.call_args_list], [
                    ("restart", "fertile-web.service"), ("start", "fertile-host-setup.service"),
                ])
            self.assertFalse((self.root / "strategy-session/signals.enabled").exists())

    def test_auth_ttl_and_throttling(self):
        self.console()
        base = time.monotonic()
        with patch.object(time, "monotonic", return_value=base + 901):
            self.app.authenticate("status", self.session)
        with (
            patch.object(time, "monotonic", return_value=base + 3601),
            self.assertRaises(Refused),
        ):
            self.app.authenticate("status", self.session)
        for _ in range(8):
            with self.assertRaisesRegex(Refused, "auth"):
                self.app.authenticate("login", "wrong")
        with self.assertRaisesRegex(Refused, "rate"):
            self.app.authenticate("login", "wrong")

    def test_credentials_are_private_validated_and_never_reflected(self):
        self.console()
        for data, port in ((PAPER, 4002), (LIVE, 4001)):
            response = self.invoke("ibkr", value=data)
            self.assertEqual(response["status"]["mode"], data["mode"])
            self.assertEqual(load_ibkr(self.root).port, port)
            self.assertEqual(
                load_ibkr(self.root).values["IBKR_PASSWORD"], data["password"]
            )
            for key in ("password", "username", "account"):
                self.assertNotIn(data[key], json.dumps(response))
        before = read(self.app.config.ib)
        for bad in [
            dict(account=PAPER["account"]),
            dict(mode="test"),
            dict(account=""),
            dict(foo="x"),
            dict(username="name\nIB_ALLOWED_ACCOUNT=x"),
            dict(password="a\u2028x"),
            dict(password="a\x00b"),
        ]:
            with self.assertRaises(Refused):
                self.invoke("ibkr", value=dict(LIVE, **bad))
        self.assertEqual(before, read(self.app.config.ib))
        response = self.invoke("theta", value=API_KEY)
        self.assertNotIn(API_KEY, json.dumps(response))
        self.assertEqual(
            read(self.app.config.theta).decode(), "THETADATA_API_KEY=" + API_KEY + "\n"
        )
        for path in (
            self.app.config.theta,
            self.app.config.ib,
            self.private / "web.env",
        ):
            self.assertEqual(stat.S_IMODE(path.stat().st_mode), 0o600)
            self.assertEqual(stat.S_IMODE(path.parent.stat().st_mode), 0o700)
        with self.assertRaises(Refused):
            self.invoke("theta", value=API_KEY + "\nJAVA_TOOL_OPTIONS=x")

    def test_conflicting_maintenance_gateway_and_tab_are_rejected(self):
        self.console()
        rev = self.app.config.revision()
        self.invoke("theta", value=API_KEY)
        with self.assertRaisesRegex(Refused, "changed"):
            self.app.dispatch("ibkr", dict(value=LIVE), rev, self.session)
        with exclusive(self.control), self.assertRaisesRegex(Refused, "busy"):
            self.invoke("ibkr", value=LIVE)
        parent = self.root / "run/ibgateway"
        parent.mkdir(exist_ok=True)
        with (
            exclusive(parent / "launcher.lock", create=True),
            self.assertRaisesRegex(Refused, "busy"),
        ):
            self.invoke("ibkr", value=LIVE)
        self.assertFalse(self.app.config.ib.exists())

    def test_refuse_symlinks_hard_links_and_unsafe_modes(self):
        self.console()
        target = self.root / "unrelated"
        target.write_bytes(b"safe")
        target.chmod(0o600)
        path = self.app.config.ib
        path.symlink_to(target)
        with self.assertRaises(OSError):
            self.invoke("ibkr", value=LIVE)
        path.unlink()
        os.link(target, path)
        with self.assertRaises(Refused):
            self.invoke("ibkr", value=LIVE)
        self.assertEqual(target.read_bytes(), b"safe")
        self.private.chmod(0o755)
        with self.assertRaises(Refused):
            Config(self.root)

    def test_restore_rolls_back_interrupted_write_and_recovers_after_crash(self):
        self.console()
        config = self.app.config
        config.save({"ibkr": PAPER})
        before = read(config.ib)

        def fail(path, raw):
            if path == config.theta:
                raise OSError
            write(path, raw)

        with patch("host_config.write", side_effect=fail), self.assertRaises(OSError):
            config.save({"ibkr": LIVE, "theta": API_KEY})
        self.assertEqual(read(config.ib), before)
        self.assertFalse(config.theta.exists())
        write(
            config.journal,
            json.dumps({"ibkr": before.decode(), "theta": None}).encode(),
        )
        write(config.ib, b"interrupted")
        config.recover()
        self.assertEqual(read(config.ib), before)
        self.assertFalse(config.journal.exists())

    def test_drive_is_a_fixed_backend_not_an_arbitrary_rclone_profile(self):
        self.assertTrue(profile(DRIVE, "setup").startswith(b"[setup]"))
        self.assertEqual(profile(DRIVE + "team_drive = \n", "setup"), profile(DRIVE, "setup"))
        for bad in [
            DRIVE + "team_drive = external\n",
            DRIVE + "team_drive =\nteam_drive =\n",
            DRIVE.replace("drive", "local"),
            DRIVE + "[second]\n",
            DRIVE + "token_url = https://invalid\n",
            DRIVE + " service_account_file = x\n",
            DRIVE.replace("test-folder-only", "../outside"),
            DRIVE.replace("access_token", "refresh_token"),
            DRIVE + "type = drive\n",
        ]:
            with self.assertRaises(ValueError):
                profile(bad, "setup")
        self.console()
        with self.assertRaises(Refused):
            self.app.drive.get("../other")

    def test_authenticated_encryption_name_binding_and_allowlist(self):
        self.console()
        data = {"theta": API_KEY}
        blob = seal("name", data, PASSWORD)
        self.assertNotIn(API_KEY.encode(), blob)
        self.assertEqual(unseal("name", blob, PASSWORD), data)
        for name, raw, key in [
            ("other", blob, PASSWORD),
            ("name", blob, PASSWORD + "!"),
            ("name", blob[:-1] + bytes([blob[-1] ^ 1]), PASSWORD),
        ]:
            with self.assertRaises(Refused):
                unseal(name, raw, key)
        for invalid in [
            {"web.env": "bad"},
            {"orders": True},
            dict(data, auto=True),
            {"../path": "value"},
            {},
        ]:
            with self.assertRaises(Refused):
                self.app.config.save(invalid)
        with self.assertRaisesRegex(Refused, "password"):
            self.invoke("backup", password=self.key)

    @unittest.skipUnless(shutil.which("rclone"), "needs real rclone")
    def test_real_local_rclone_roundtrip_and_cross_machine_confirmation(self):
        self.console()
        self.invoke("ibkr", value=LIVE)
        self.invoke("theta", value=API_KEY)
        target = self.root / "cloud"
        target.mkdir()
        real = subprocess.run

        def transport(command, **options):
            # Replace only the allowed Drive destination by an isolated local directory.
            self.assertEqual(command[0], "/usr/bin/rclone")
            self.assertNotIn("fake-token", str(command))
            self.assertNotIn(PASSWORD, str(command))
            self.assertNotIn(API_KEY.encode(), options["input"])
            local = [shutil.which("rclone"), *command[1:]]
            local[2] = "/dev/null"
            return real(
                [
                    str(target / arg[6:])
                    if isinstance(arg, str) and arg.startswith("setup:")
                    else arg
                    for arg in local
                ],
                **options,
            )

        with patch("host_drive.subprocess.run", side_effect=transport):
            self.invoke("drive", profile=DRIVE)
            name = self.invoke("backup", password=PASSWORD)["saved"]
            self.assertEqual(self.invoke("list")["snapshots"], [name])
            blob = (target / name).read_bytes()
            self.assertFalse(
                any(
                    s.encode() in blob
                    for s in (LIVE["password"], API_KEY, self.key, "fake-token")
                )
            )
            self.assertEqual(
                unseal(name, blob, PASSWORD), {"ibkr": LIVE, "theta": API_KEY}
            )
            self.root = self.root / "new"
            for d in ("run", "config", "data/replay"):
                (self.root / d).mkdir(parents=True)
            (self.root / "run/control.lock").touch()
            (self.root / "config/runtime.env").write_text(self.runtime.read_text())
            self.private = private_dir(self.root / "secrets")
            previous = self.key
            self.console()
            self.assertNotEqual(self.key, previous)
            self.invoke("drive", profile=DRIVE)
            args = dict(name=name, password=PASSWORD)
            preview = self.invoke("preview", **args)["preview"]
            self.assertNotIn(API_KEY, json.dumps(preview))
            self.assertEqual(preview["mode"], "live")
            self.assertFalse(self.app.config.ib.exists())
            ticket = preview["ticket"]
            self.invoke("restore", ticket=ticket, **args)
            self.assertEqual(self.app.config.export(), {"ibkr": LIVE, "theta": API_KEY})
            self.assertEqual(admin_token(self.private), self.key)
            self.assertFalse(self.app.strategy.children)
            with self.assertRaisesRegex(Refused, "changed"):
                self.invoke("restore", ticket=ticket, **args)

    def test_setup_rebind_after_serving_page(self):
        self.console()
        with Server(self.app, 0) as server:
            port = server.server_port
            with self.assertRaises(ValueError):
                fertile_admin.host.free_ports([port])
            worker = threading.Thread(target=server.handle_request, daemon=True)
            worker.start()
            conn = http.client.HTTPConnection("127.0.0.1", port, timeout=4)
            conn.request("GET", "/")
            response = conn.getresponse()
            self.assertEqual(response.status, 200)
            response.read()
            conn.close()
            worker.join(4)
        fertile_admin.host.free_ports([port])
        with Server(self.app, port):
            self.assertRaises(ValueError, fertile_admin.host.free_ports, [port])

    def test_local_http_auth_csrf_no_cache_no_reflection(self):
        self.console()
        with Server(self.app, 0) as server:
            thread = threading.Thread(target=server.serve_forever, daemon=True)
            thread.start()
            host = f"127.0.0.1:{server.server_port}"

            def call(token, raw, **changes):
                conn = http.client.HTTPConnection(
                    "127.0.0.1", server.server_port, timeout=4
                )
                headers = {
                    "Authorization": "Bearer " + token,
                    "Origin": "http://" + host,
                    "Content-Type": "application/json",
                }
                conn.request("POST", "/api", raw, {**headers, **changes})
                response = conn.getresponse()
                result = response.read()
                self.assertEqual(response.getheader("Cache-Control"), "no-store")
                self.assertIn(
                    "frame-ancestors 'none'",
                    response.getheader("Content-Security-Policy"),
                )
                self.assertNotIn(self.key.encode(), result)
                self.assertNotIn(API_KEY.encode(), result)
                conn.close()
                return response.status, json.loads(result)

            try:
                raw = json.dumps(dict(action="login", args={}, revision=""))
                self.assertEqual(call("wrong", raw)[0], 401)
                for settings in [
                    {"Origin": "https://other.invalid"},
                    {"Host": "other.invalid"},
                    {"Sec-Fetch-Site": "cross-site"},
                ]:
                    self.assertEqual(call(self.key, raw, **settings)[0], 403)
                token = call(self.key, raw)[1]["session"]
                payload = json.dumps(
                    dict(
                        action="theta",
                        args={"value": API_KEY},
                        revision=self.app.config.revision(),
                    )
                )
                self.assertEqual(
                    call(token, payload, **{"Content-Type": "text/plain"})[0], 400
                )
                self.assertEqual(call(token, payload)[0], 200)
                self.assertEqual(call(token, '{"action":"x","action":"y"}')[0], 400)
                self.assertEqual(call(token, raw.replace("login", "logout"))[0], 200)
                self.assertEqual(call(token, payload)[0], 401)
            finally:
                server.shutdown()
                thread.join(timeout=3)

    def setup_channel(self, value, *, dedicated=False):
        sys.path.insert(0, str(REPO / "tests"))
        from legacy_binding import select
        if not dedicated:
            self.runtime.write_text(
                "FERTILE_MARKET_SOURCE=ib\nFERTILE_ENABLE_STRATEGY_SYNC=0\n"
            )
        self.console()
        self.invoke("ibkr", value=value)
        s = self.app.strategy
        if dedicated:
            self.invoke("strategy-source", enabled=True)
            self.assertEqual(s.data, self.root / "data")
            self.assertIn("FERTILE_MARKET_SOURCE=replay", self.runtime.read_text())
        s.bin.mkdir(parents=True)
        s.sdk.parent.mkdir(parents=True)
        s.sdk.touch()
        # Real process groups and pipes, deterministic stand-ins with no broker or network.
        worker = """#!/usr/bin/env python3
from pathlib import Path
import hashlib, json, os, sqlite3, sys, time
path=Path(sys.argv[0])
session=Path(os.environ['FERTILE_ROOT'])/'strategy-session'
options=sys.argv
def arg(k):
    return Path(options[options.index(k)+1])
assert not {'WEB_ADMIN_TOKEN','IBKR_PASSWORD','IBKR_USERNAME','THETADATA_API_KEY'}.intersection(os.environ)
assert os.environ['FERTILE_MARKET_SOURCE']=='ib'
if path.name=='finance-strategies':
    assert '--allow-untested' not in options
    arg('--output').write_bytes(arg('--input').read_bytes())
    arg('--output').chmod(0o600)
    sys.exit(0)
mode=os.environ["IB_ACCOUNT_MODE"]
assert "--reconcile-only" in options and "--follow" not in options
if mode=="live":
    assert path.name=="finance-execute-live"
    assert os.environ["IB_LIVE_GATEWAY_ADDRESS"]=="127.0.0.1:4004"
else:
    assert mode=="paper" and path.name=="finance-execute"
    assert os.environ["IB_PAPER_GATEWAY_ADDRESS"]=="127.0.0.1:4003"
(session/"reconciled").write_text(mode)
"""
        for name in ("finance-strategies", "finance-execute", "finance-execute-live"):
            path = s.bin / name
            path.write_text(worker)
            path.chmod(0o700)
        python = self.release / "runtime/venv/bin/python"
        python.parent.mkdir(parents=True)
        python.symlink_to(sys.executable)
        grant = self.release / "finance/python/fertile_finance/runtime/paper_feed.py"
        grant.parent.mkdir(parents=True)
        grant.write_text(
            "def grant_label(path):\n    assert path.read_bytes() == b'{}'\n"
        )
        binding = json.dumps(
            dict(kind="PaperBinding", instruments={"target": "TEST.ARCA"})
        )
        args = dict(binding=binding, grant="{}", asset="etf", policy="")
        select(s, args)
        summary = s.summary()
        self.assertIsNone(summary["limits"])
        policy = dict(
            plan_sha256=summary["plan"],
            contracts={"TEST.ARCA": 31},
            max_order_usd="12.34",
            max_shares=5,
            max_session_buys=2,
            max_session_buy_usd="14.0001",
            max_deviation_bps=10,
            max_signal_age_seconds=90,
        )
        with self.assertRaisesRegex(Refused, "policy"):
            select(s, dict(args, policy=json.dumps(dict(policy, plan_sha256="0" * 64))))
        select(s, dict(args, policy=json.dumps(policy)))
        self.assertEqual(
            self.app.status()["summary"]["limits"]["max_session_buy_usd"], "14.0001"
        )
        self.auth = dict(
            mode=value["mode"], account=value["account"], confirm=value["mode"].upper()
        )
        return s

    def test_legacy_live_cannot_arm_or_resume_but_can_reconcile(self):
        s = self.setup_channel(LIVE, dedicated=True)
        self.check_retired(s)
        self.invoke("strategy-source", enabled=False)
        self.assertEqual(s.source, "replay")

    def test_legacy_paper_cannot_arm_or_resume_but_can_reconcile(self):
        self.check_retired(self.setup_channel(PAPER))

    def check_retired(self, s):
        with patch("host_strategy.subprocess.Popen") as spawn:
            for action in ("probe", "orders", "select", "start"):
                with self.assertRaisesRegex(Refused, "ib_retired"):
                    self.invoke(action, key=self.key, **self.auth)
            write(s.auto, b"previously-authorized")
            s.resume()
            spawn.assert_not_called()
            self.assertFalse(s.children)
            self.assertFalse(s.auto.exists())
        with self.assertRaisesRegex(Refused, "confirm"):
            self.invoke("reconcile", **self.auth)
        self.invoke("reconcile", **dict(self.auth, confirm="RECONCILE"))
        self.assertEqual((s.session / "reconciled").read_text(), self.auth["mode"])

    def test_invalid_order_confirmations_share_budget_and_do_not_disable_stopping(self):
        s = self.setup_channel(LIVE)
        with patch("builtins.print") as audit:
            for _ in range(8):
                with self.assertRaisesRegex(Refused, "auth"):
                    self.invoke("arm-channel-orders", channel="live", key=API_KEY, **self.auth)
            with self.assertRaisesRegex(Refused, "rate"):
                self.invoke("arm-channel-orders", channel="live", key=self.key, **self.auth)
            with self.assertRaisesRegex(Refused, "rate"):
                self.app.authenticate("login", self.key)
            self.app.closing = True
            self.invoke("stop")
            self.assertFalse(s.children)
            with self.assertRaisesRegex(Refused, "busy"):
                self.invoke("start", auto=True)
            for secret in [self.key, API_KEY, LIVE["account"], self.session]:
                self.assertNotIn(secret, str(audit.call_args_list))

    def test_private_library_and_snapshot_folder_must_differ(self):
        self.console()
        self.invoke("library", profile=DRIVE)
        with self.assertRaisesRegex(Refused, "drive_folder"):
            self.invoke("drive", profile=DRIVE)

    def test_snapshot_restore_requires_fresh_research_authorization(self):
        import production_policy as policy

        (self.root / "cache").mkdir()
        initialize(self.private, "production", Terminal())
        self.console()
        write(self.app.drive.path, profile(DRIVE, "setup"))
        cfg = dict(
            policy.DEFAULT,
            key="d" * 64,
            password="z" * 45,
            theta="standard",
            archive_theta=True,
            primary="synthetic-main",
            backup="synthetic-backup",
            drive_colab_enabled=True,
            approved_research_data=True,
            research_in="synthetic-tasks",
            research_data="synthetic-data",
            research_out="synthetic-output",
            colab_account_sha256="b" * 64,
            colab_env="cli-synthetic",
        )
        name = "fertile-v1-20000101T010000Z-" + "c" * 24 + ".bin"
        blob = seal(name, {"production": cfg}, PASSWORD)
        with (
            patch.object(self.app.drive, "listing", return_value=[name]),
            patch.object(self.app.drive, "get", return_value=blob),
            patch("production_service.subprocess.Popen") as spawn,
        ):
            preview = self.invoke("preview", name=name, password=PASSWORD)["preview"]
            restored = self.invoke(
                "restore", name=name, password=PASSWORD, ticket=preview["ticket"]
            )
            spawn.assert_not_called()
        self.assertTrue(preview["production"])
        self.assertFalse(restored["status"]["production"]["drive_colab_enabled"])
        self.assertEqual(
            policy.current(self.app.config),
            dict(cfg, drive_colab_enabled=False, approved_research_data=False),
        )
        for field in (
            "key",
            "password",
            "research_in",
            "research_data",
            "research_out",
            "colab_account_sha256",
            "colab_env",
        ):
            self.assertNotIn(cfg[field], json.dumps([preview, restored]))

    def test_manual_strategy_profile_and_pull_require_exclusive_read_only_mode(self):
        path = self.private / "paper-strategies.conf"
        for sync in (None, "0", "1", ""):
            for publish in (None, "0", "1", ""):
                with self.subTest(sync=sync, publish=publish), patch("host_strategy.command") as call:
                    self.runtime.write_text(
                        "FERTILE_MARKET_SOURCE=ib\n"
                        + ("" if sync is None else f"FERTILE_ENABLE_STRATEGY_SYNC={sync}\n")
                        + ("" if publish is None else f"FERTILE_ENABLE_STRATEGY_PUBLISH={publish}\n")
                    )
                    self.console()
                    self.invoke("ibkr", value=PAPER)
                    write(path, profile(DRIVE, "strategies"))
                    other = DRIVE.replace("test-folder-only", "replacement-folder")
                    allowed = sync == "0" and publish in (None, "0")
                    self.assertEqual(self.app.status()["manualSync"], allowed)
                    if allowed:
                        self.invoke("library", profile=other)
                        self.assertEqual(read(path), profile(other, "strategies"))
                        self.invoke("pull")
                        call.assert_called_once()
                        self.assertEqual(call.call_args.args[0][1:], ["sync", "--config", path, "--pull-only"])
                        self.assertNotIn("FERTILE_ENABLE_STRATEGY_PUBLISH", call.call_args.args[1])
                    else:
                        with self.assertRaisesRegex(Refused, "sync_mode"):
                            self.invoke("library", profile=other)
                        with self.assertRaisesRegex(Refused, "sync_mode"):
                            self.invoke("pull")
                        self.assertEqual(read(path), profile(DRIVE, "strategies"))
                        call.assert_not_called()
                    self.assertFalse(self.app.strategy.children)

    def test_running_console_cannot_change_a_new_publisher_or_a_restored_instance(self):
        self.console()
        old = self.runtime.read_text()
        path = self.private / "paper-strategies.conf"
        with patch("host_strategy.command") as call:
            for change in ("manager", "file", "database", "data", "rollback"):
                self.runtime.write_text(old)
                if change in ("database", "data"):
                    key = (
                        "FERTILE_WEB_DATABASE=web_rollback_"
                        if change == "database"
                        else f"FERTILE_DATA_ROOT={self.root}/data-paper-rollback-"
                    )
                    self.runtime.write_text(old + key + "a" * 40 + "\n")
                self.console()
                if change == "file":
                    self.runtime.write_text(
                        old + "FERTILE_ENABLE_STRATEGY_SYNC=1\nFERTILE_ENABLE_STRATEGY_PUBLISH=1\n"
                    )
                if change == "rollback":
                    (self.root / "migration-rollback.sha").touch()
                with self.subTest(change=change), patch.dict(
                    os.environ, FERTILE_HOST_SYNC_MANAGED="1" if change == "manager" else "0"
                ):
                    self.assertFalse(self.app.status()["manualSync"])
                    with self.assertRaisesRegex(Refused, "sync_mode"):
                        self.invoke("library", profile=DRIVE)
                    with self.assertRaisesRegex(Refused, "sync_mode"):
                        self.invoke("pull")
                    self.assertFalse(path.exists())
                    self.assertFalse(self.app.strategy.children)
            call.assert_not_called()

    def test_controller_denies_scoped_ipv6_before_manual_write_or_pull(self):
        import supervision as ctl

        self.runtime.write_text("FERTILE_MARKET_SOURCE=ib\nFERTILE_ENABLE_STRATEGY_SYNC=0\n")
        self.console()
        self.invoke("ibkr", value=PAPER)
        library = self.private / "paper-strategies.conf"
        original = profile(DRIVE, "strategies")
        write(library, original)
        for host in ("[fe80::1%25eth0]", "[::1%25lo]", "[::1%25lo]:5432"):
            with self.subTest(host=host), patch.object(ctl, "ROOT", self.root), patch.object(
                ctl, "RUN", self.root / "run"
            ):
                uri = "postgresql://synthetic:never-disclose@" + host + "/web"
                write(self.private / "web-database.env", f"DATABASE_URL={uri}\n".encode())
                row = ctl.build_plan(release=self.release, names={"host-setup"})["services"]["host-setup"]
                self.assertFalse(row["skip"])
                self.assertFalse(row["env_file"])
                self.assertNotIn("DATABASE_URL", row["env"])
                with patch.dict(os.environ, row["env"], clear=True), patch("host_strategy.command") as call:
                    status = self.app.status()
                    self.assertFalse(status["manualSync"])
                    self.assertNotIn("never-disclose", json.dumps(status))
                    with self.assertRaisesRegex(Refused, "sync_mode"):
                        self.invoke("library", profile=DRIVE.replace("test-folder-only", "other-folder"))
                    with self.assertRaisesRegex(Refused, "sync_mode"):
                        self.invoke("pull")
                    self.assertEqual(read(library), original)
                    call.assert_not_called()

    def test_manual_sync_requires_the_same_external_target_checked_by_the_controller(self):
        from runtime_root import host_database_binding, strategy_database_version

        self.runtime.write_text("FERTILE_MARKET_SOURCE=ib\nFERTILE_ENABLE_STRATEGY_SYNC=0\n")
        self.console()
        self.invoke("ibkr", value=PAPER)
        library = self.private / "paper-strategies.conf"
        original = profile(DRIVE, "strategies")
        replacement = DRIVE.replace("test-folder-only", "replacement-folder")
        web = self.private / "web-database.env"
        normal = b"DATABASE_URL=postgresql://synthetic.invalid/web\n"
        recovered = normal.rstrip() + b"_rollback_" + b"a" * 40 + b"\n"
        for change in ("create", "replace", "rewrite", "in-place", "remove", "during-check"):
            with self.subTest(change=change), patch("host_strategy.command") as call:
                write(library, original)
                web.unlink(missing_ok=True)
                env = {"FERTILE_HOST_SYNC_MANAGED": "0"}
                if change != "create":
                    write(web, normal)
                    env["FERTILE_HOST_SYNC_DB_VERSION"] = host_database_binding(
                        strategy_database_version(self.root)
                    )
                with patch.dict(os.environ, env, clear=True):
                    self.assertTrue(self.app.status()["manualSync"])
                    self.invoke("pull")
                    call.assert_called_once()
                    self.assertNotIn("FERTILE_HOST_SYNC_DB_VERSION", call.call_args.args[1])
                    call.reset_mock()
                    if change == "remove":
                        web.unlink()
                    elif change == "rewrite":
                        write(web, normal)
                    elif change == "in-place":
                        web.write_bytes(recovered)
                    elif change == "during-check":
                        ready = self.app.strategy.ready

                        def replace_during_check():
                            result = ready()
                            write(web, recovered)
                            return result

                        with patch.object(self.app.strategy, "ready", replace_during_check):
                            with self.assertRaisesRegex(Refused, "sync_mode"):
                                self.invoke("pull")
                    else:
                        write(web, recovered)
                    status = self.app.status()
                    self.assertFalse(status["manualSync"])
                    self.assertNotIn("synthetic.invalid", json.dumps(status))
                    with self.assertRaisesRegex(Refused, "sync_mode"):
                        self.invoke("library", profile=replacement)
                    with self.assertRaisesRegex(Refused, "sync_mode"):
                        self.invoke("pull")
                    self.assertEqual(read(library), original)
                    call.assert_not_called()

    def test_readonly_gateway_requires_explicit_login_and_blocks_account_change(self):
        self.console()
        self.invoke("ibkr", value=LIVE)
        tool = self.root / "tools/ibgateway/loopback.so"
        tool.parent.mkdir(parents=True)
        tool.touch()
        gateway = self.app.gateway
        # No contact with the broker. Exercise lifecycle, mode checks and secret scoping.
        gateway.bin = self.root / "fake-readonly"
        gateway.bin.write_text("""#!/usr/bin/env python3
from pathlib import Path
import json,os,sys,time
assert "IBKR_PASSWORD" not in os.environ and "IBKR_USERNAME" not in os.environ
assert sys.argv[1] in ("xvfb","run","reset")
root=Path(os.environ["FERTILE_ROOT"])
if sys.argv[1]=="run":
    path=root/"run/ibgateway/state.json"
    path.write_text(json.dumps(dict(state="ready")))
    path.chmod(0o600)
time.sleep(120)
""")
        gateway.bin.chmod(0o700)
        self.addCleanup(gateway.stop)
        with self.assertRaisesRegex(Refused, "ib_source"):
            self.invoke("login-gateway", mode="live")
        self.invoke("strategy-source", enabled=True)
        self.assertFalse(gateway.processes)
        with self.assertRaisesRegex(Refused, "account"):
            self.invoke("login-gateway", mode="paper")
        status = self.invoke("login-gateway", mode="live")["status"]
        self.assertEqual(status["gateway"], "ready")
        self.assertFalse(status["signals"] or status["orders"])
        self.assertEqual(len(gateway.processes), 2)
        for action, payload in [
            ("ibkr", dict(value=PAPER)),
            ("strategy-source", dict(enabled=False)),
            ("retry-gateway", dict(mode="live")),
        ]:
            with self.assertRaisesRegex(Refused, "gateway"):
                self.invoke(action, **payload)
        self.invoke("stop-gateway")
        self.assertFalse(gateway.processes)
        self.invoke("ibkr", value=PAPER)

    def test_replacing_paper_credentials_does_not_move_the_old_policy_to_live(self):
        s = self.setup_channel(PAPER)
        self.invoke("stop")
        self.invoke("ibkr", value=LIVE)
        self.assertFalse(self.app.status()["selected"])
        self.assertIsNone(self.app.status()["summary"])
        with self.assertRaisesRegex(Refused, "ib_retired"):
            self.invoke("start", auto=True)
        self.assertFalse(s.children)
        self.assertFalse(s.auto.exists())

    def test_replay_cannot_execute_or_restore_an_authorization(self):
        self.console()
        self.invoke("ibkr", value=LIVE)
        with self.assertRaisesRegex(Refused, "ib_retired"):
            self.invoke("start", auto=True)
        with self.assertRaises(Refused):
            self.invoke(
                "orders",
                mode="live",
                account=LIVE["account"],
                confirm="LIVE",
                key=self.key,
            )
        self.assertFalse(self.app.strategy.children)
        self.assertFalse(self.app.strategy.auto.exists())

    def test_pending_or_locked_ledger_prevents_leaving_the_previous_account(self):
        self.console()
        self.invoke("ibkr", value=LIVE)
        self.invoke("strategy-source", enabled=True)
        directory = self.root / "data/finance-state/decisions"
        directory.mkdir(parents=True)
        stem = hashlib.sha256(LIVE["account"].encode()).hexdigest()[:24]
        ledger = directory / f"live-{stem}.sqlite3"
        db = sqlite3.connect(ledger)
        self.addCleanup(db.close)
        with db:
            db.execute("CREATE TABLE executions(status TEXT)")
            db.execute("INSERT INTO executions VALUES('pending')")
        with self.assertRaisesRegex(Refused, "pending"):
            self.invoke("ibkr", value=PAPER)
        with self.assertRaisesRegex(Refused, "pending"):
            self.invoke("strategy-source", enabled=False)
        self.assertEqual(load_ibkr(self.root).mode, "live")
        self.invoke("ibkr", value=dict(LIVE, password="new synthetic value"))
        with db:
            db.execute("UPDATE executions SET status='filled'")
        with exclusive(ledger), self.assertRaisesRegex(Refused, "busy"):
            self.invoke("ibkr", value=PAPER)
        self.invoke("ibkr", value=PAPER)
        self.assertEqual(load_ibkr(self.root).mode, "paper")

    def test_admin_key_ssh_copy_guidance_rotation_effects_and_plain_terminal(self):
        first_tty = Terminal()
        initialize(self.private, "initialize", first_tty)
        first_out = first_tty.getvalue()
        first_key = admin_token(self.private)
        self.assertEqual(first_out.count(first_key), 1)
        for expected in (
            "云主机网页控制台",
            "macOS 终端",
            "Windows Terminal",
            "SSH",
            "截图",
            "在线 OCR",
            "日志",
        ):
            self.assertIn(expected, first_out)
        self.assertNotIn("轮换影响", first_out)

        app = Console(self.root, self.release)
        old_session = app.authenticate("login", first_key)
        self.addCleanup(app.strategy.stop)
        session_dir = private_dir(self.root / "strategy-session")
        signals_flag = session_dir / "signals.enabled"
        ib_flag = session_dir / "ib.enabled"
        write(signals_flag, b"enabled\n")
        write(ib_flag, b"enabled\n")

        rot_tty = Terminal()
        initialize(self.private, "rotate", rot_tty)
        rot_out = rot_tty.getvalue()
        rotated_key = admin_token(self.private)
        self.assertNotEqual(rotated_key, first_key)
        self.assertEqual(rot_out.count(rotated_key), 1)
        self.assertNotIn(first_key, rot_out)
        self.assertFalse(signals_flag.exists())
        self.assertTrue(ib_flag.exists())
        with self.assertRaises(Refused):
            app.authenticate("status", old_session)
        for expected in (
            "macOS 终端",
            "Windows Terminal",
            "SSH",
            "重启 Web",
            "使旧会话失效",
            "清除信号自启选择",
        ):
            self.assertIn(expected, rot_out)

        plain_tty = Terminal()
        with patch.dict(os.environ, {"FERTILE_PLAIN_TERMINAL": "1"}):
            initialize(self.private, "rotate", plain_tty)
        plain_out = plain_tty.getvalue()
        self.assertTrue(plain_out.isascii())
        for expected in (
            "macOS Terminal",
            "Windows Terminal",
            "SSH",
            "screenshots",
            "online OCR",
            "restarts Web",
            "invalidates previous login sessions",
            "clears the signal auto-start selection",
        ):
            self.assertIn(expected, plain_out)

        cli = fertile_admin
        args = cli.parser().parse_args(["install", "production"])
        args.setup = args.with_gateway = True
        out_buf = io.StringIO()
        with (
            patch.object(cli.host, "ROOT", self.root),
            patch.object(cli.trx, "current", return_value=self.release.name),
            patch.object(cli.trx, "owned"),
            patch.object(cli.trx, "verify"),
            patch.object(cli.trx, "systemctl") as systemctl,
            patch.object(cli.host, "free_ports"),
            patch.object(cli.host, "setup_packages", return_value=[]),
            patch.object(cli.host, "install_dependencies"),
            patch.object(cli.host, "user", return_value="321"),
            patch.object(cli, "setup_pid", side_effect=["0", "321"]),
            patch.object(cli.host, "plain_terminal", return_value=False),
            patch.object(sys, "stdout", out_buf),
        ):
            cli.setup_console(args)
        text = out_buf.getvalue()
        self.assertIn("macOS 终端", text)
        self.assertIn("Windows Terminal", text)
        self.assertIn("sudo fertile setup --rotate", text)
        self.assertIn("重启 Web", text)
        self.assertIn("首页 → 管理 → 生产机管理密钥", text)
        self.assertIn("数据链路与运维 → 接口设置 → 管理生产机 → 连接与凭据", text)
        self.assertIn(("restart", "fertile-web.service"), [c.args for c in systemctl.call_args_list])


    def test_migrated_shared_root_lists_and_restores_legacy_subdirectory_snapshots_and_auto_macro(
        self,
    ):
        import production_policy as policy

        (self.root / "cache").mkdir()
        initialize(self.private, "production", Terminal())
        self.console()
        self.invoke("theta", value=API_KEY)
        fertile_root = self.root / "fertile-drive"
        (fertile_root / "config").mkdir(parents=True)
        (fertile_root / "data").mkdir(parents=True)
        active_target = {"dir": fertile_root / "config"}
        real = subprocess.run

        def transport(command, **options):
            self.assertEqual(command[0], "/usr/bin/rclone")
            local = [shutil.which("rclone"), *command[1:]]
            local[2] = "/dev/null"
            return real(
                [
                    str(active_target["dir"] / arg[6:])
                    if isinstance(arg, str) and arg.startswith("setup:")
                    else arg
                    for arg in local
                ],
                **options,
            )

        def save_macro_policy(src):
            cfg = dict(
                policy.DEFAULT,
                primary="folder-history-main",
                backup="folder-history-copy",
                macro_source=src,
                macro_license="licensed" if src else "",
                macro_until="2099-12-31" if src else "",
            )
            with (
                patch(
                    "production_policy.subprocess.run",
                    return_value=unittest.mock.Mock(stdout=b"a" * 45),
                ),
                patch("production_restore.empty_folders"),
            ):
                self.invoke("production", value=cfg)

        with (
            patch.object(self.app.production, "tick"),
            patch("host_drive.subprocess.run", side_effect=transport),
        ):
            self.invoke("drive", profile=DRIVE.replace("test-folder-only", "folder-config-only"))
            save_macro_policy("fed")
            snap_cfg = self.invoke("backup", password=PASSWORD)["saved"]
            self.assertTrue((fertile_root / "config" / snap_cfg).is_file())

            active_target["dir"] = fertile_root / "data"
            self.invoke("drive", profile=DRIVE.replace("test-folder-only", "folder-data-only"))
            save_macro_policy("nasdaq")
            snap_data = self.invoke("backup", password=PASSWORD)["saved"]
            self.assertTrue((fertile_root / "data" / snap_data).is_file())

            # Migrate setup once to shared fertile/ root: both legacy snapshots remain listable & restorable.
            active_target["dir"] = fertile_root
            listed = self.invoke(
                "drive",
                profile=DRIVE.replace("test-folder-only", "folder-fertile-root"),
            )["snapshots"]
            self.assertIn(snap_cfg, listed)
            self.assertIn(snap_data, listed)

            for snap_name, expected_source in (
                (snap_cfg, "fed"),
                (snap_data, "nasdaq"),
            ):
                preview = self.invoke("preview", name=snap_name, password=PASSWORD)["preview"]
                self.invoke(
                    "restore",
                    name=snap_name,
                    password=PASSWORD,
                    ticket=preview["ticket"],
                )
                self.assertEqual(policy.current(self.app.config)["macro_source"], expected_source)

            # New auto multi-source policy backs up to shared root top-level and restores identically.
            save_macro_policy("auto")
            snap_root = self.invoke("backup", password=PASSWORD)["saved"]
            self.assertTrue((fertile_root / snap_root).is_file())
            save_macro_policy("bls")
            self.assertEqual(policy.current(self.app.config)["macro_source"], "bls")
            preview = self.invoke("preview", name=snap_root, password=PASSWORD)["preview"]
            self.invoke("restore", name=snap_root, password=PASSWORD, ticket=preview["ticket"])
            self.assertEqual(policy.current(self.app.config)["macro_source"], "auto")


if __name__ == "__main__":
    unittest.main()
