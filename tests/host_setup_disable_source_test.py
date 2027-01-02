"""Offline regression tests for #312: disabling a source while preserving archive/legacy options and pinpointed save-failure feedback."""

import json
import socket
import sqlite3
import subprocess
import sys
import tempfile
import threading
import unittest
from hashlib import sha256
from io import StringIO
from pathlib import Path
from unittest.mock import Mock, patch
from urllib.error import HTTPError
from urllib.request import Request, urlopen

REPO = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO / "scripts"))

import production_policy as policy
from host_config import Refused, admin_token, initialize, private_dir, read, write
from host_drive import Drive
from host_holder import holder_service
from host_setup import Console, Server

DRIVE = (
    b"[setup]\n"
    b"type = drive\n"
    b"root_folder_id = test-folder-only\n"
    b'token = {"access_token":"example","refresh_token":"fake-token"}\n'
)
ROSTER = "EXAMPLE,XNYS,etf,2024-01-01,,1710000000000000000,d1"
RESEARCH = {
    "drive_colab_enabled": True,
    "approved_research_data": True,
    "research_in": "synthetic-input",
    "research_data": "synthetic-pool",
    "research_out": "synthetic-output",
    "colab_account_sha256": "b" * 64,
    "colab_env": "cli-synthetic",
}


class DisableSourcePreservationTest(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        for name in (
            "run",
            "config",
            "cache",
            "data/replay",
            "data/research/research-v2",
        ):
            (self.root / name).mkdir(parents=True)
        (self.root / "run/control.lock").touch(mode=0o600)
        (self.root / "config/runtime.env").write_text(
            "FERTILE_MARKET_SOURCE=replay\nFERTILE_ENABLE_STRATEGY_SYNC=0\n"
        )
        self.secrets = private_dir(self.root / "secrets")
        initialize(self.secrets, "production", StringIO())
        self.key = admin_token(self.secrets)
        self.app = Console(self.root, REPO)
        self.session = self.app.authenticate("login", self.key)
        self.owner = self.app.production
        assert self.owner is not None
        self.cfg = self.app.config
        self.addCleanup(self.owner.close)

    def invoke(self, action, **args):
        return self.app.dispatch(action, args, self.cfg.revision(), self.session)[
            "status"
        ]

    def update(self, **kw):
        cfg = policy.current(self.cfg)
        values = {k: cfg[k] for k in policy.DEFAULT}
        return self.invoke("production", value={**values, **kw})

    def seed_all_sources(self):
        self.invoke(
            "ibkr",
            value={
                "mode": "paper",
                "account": "DU1324",
                "username": "synthetic",
                "password": "test login",
            },
        )
        self.invoke("theta", value="synthetic-theta-key")
        self.invoke("databento", value="synthetic-databento-key")
        write(self.app.drive.path, DRIVE)
        with (
            patch(
                "production_policy.subprocess.run", return_value=Mock(stdout=b"a" * 45)
            ),
            patch.object(Drive, "run", return_value=b""),
        ):
            self.invoke(
                "production",
                value=dict(
                    policy.DEFAULT,
                    databento=True,
                    eq_archive=True,
                    eq_mini=True,
                    eq_live=True,
                    eq_unmetered=True,
                    eq_start="2024-01-01",
                    eq_definitions=ROSTER,
                    eq_cross_device=True,
                    eq_hosted_colab=False,
                    references_only=True,
                    ib=True,
                    archive_ib=True,
                    ib_cross_device=True,
                    ib_hosted_colab=True,
                    theta="pro",
                    archive_theta=True,
                    theta_cross_device=True,
                    theta_hosted_colab=True,
                    primary="history-primary-folder",
                    backup="history-backup-folder",
                    research_snapshot=True,
                    research_dev="synthetic-dev-folder",
                    research_holdout="synthetic-holdout-folder",
                    budget_gib=32,
                ),
            )
        # Seed synthetic local SQLite ledgers to verify disabling never deletes historical data.
        for name, ddl, row in (
            (
                "minutes-v1.sqlite",
                "CREATE TABLE handoff(id INTEGER, ib_license TEXT)",
                (1, "private-underlying"),
            ),
            (
                "options-v1.sqlite",
                "CREATE TABLE option_owner(id INTEGER, license TEXT)",
                (1, "private-options"),
            ),
            (
                "tape-v1.sqlite",
                "CREATE TABLE tape_owner(id INTEGER, license TEXT)",
                (1, "private-options"),
            ),
            (
                "databento-v1.sqlite",
                (
                    "CREATE TABLE received(feed TEXT, day TEXT, symbol TEXT); "
                    "CREATE TABLE definitions(symbol TEXT, venue TEXT, asset TEXT, since TEXT, until_day TEXT, available INTEGER, version TEXT)"
                ),
                None,
            ),
        ):
            with sqlite3.connect(self.owner.ledger / name) as db:
                db.executescript(ddl)
                if row is not None:
                    db.execute(
                        f"INSERT INTO {ddl.split()[2].split('(')[0]} VALUES (?, ?)", row
                    )
        return policy.current(self.cfg)

    def test_disable_theta_with_archive_and_legacy_cross_hosted_preserves_and_pauses(
        self,
    ):
        before = self.seed_all_sources()

        # Disable ONLY ThetaData while keeping archive_theta, theta_cross_device, theta_hosted_colab True.
        status = self.update(theta="off")
        after = policy.current(self.cfg)
        self.assertEqual(after["theta"], "off")
        self.assertEqual(status["production"]["theta"], "off")
        # Original archive, cross-device, hosted options, vault keys, credentials & ledgers preserved.
        self.assertTrue(after["archive_theta"])
        self.assertTrue(after["theta_cross_device"])
        self.assertTrue(after["theta_hosted_colab"])
        self.assertEqual(after["key"], before["key"])
        self.assertEqual(after["primary"], before["primary"])
        self.assertEqual(after["backup"], before["backup"])
        self.assertTrue(self.cfg.theta.exists())
        self.assertTrue((self.owner.ledger / "options-v1.sqlite").exists())
        self.assertTrue((self.owner.ledger / "tape-v1.sqlite").exists())
        # Other sources unaffected.
        self.assertTrue(after["ib"] and after["archive_ib"] and after["databento"])
        self.assertFalse(after["eq_hosted_colab"])
        self.assertFalse(after["drive_colab_enabled"])

        # Runtime effective permissions pause ThetaData tasks while keeping IBKR & Databento active.
        self.assertFalse(policy.effective_archive_theta(after))
        self.assertTrue(policy.effective_archive_ib(after))
        perms = policy.market_permissions(after)
        self.assertFalse(perms["thetadata"])
        self.assertTrue(perms["databento"])
        self.assertTrue(perms["ibkr"])

        private = policy.materialize(self.cfg, after)
        self.assertFalse((private / "options.json").exists())
        history = json.loads(read(private / "history.json"))
        self.assertIn("ib-bars", history["series"])
        self.assertIn("mini", history["series"])
        self.assertFalse(any(k.startswith("theta-") for k in history["series"]))
        snapshot = json.loads(read(private / "research-snapshot.json"))
        self.assertNotIn("thetadata", snapshot["sources"])
        self.assertIn("databento", snapshot["sources"])

        # Scheduler does not start any ThetaData terminal, options, or archive jobs.
        scheduled = []

        def fake_job(name, *args, **kwargs):
            scheduled.append(name)
            return "running"

        with (
            patch.object(self.owner, "job", side_effect=fake_job),
            patch.object(self.owner, "done", return_value=True),
            patch("production_market.supported", return_value=True),
            patch("production_service.listening", return_value=False),
            patch.object(self.owner, "radar", return_value="running"),
            patch.object(self.owner.backfill, "sample"),
        ):
            states = self.owner.schedule(after, private, self.root / "cache/history")
        self.assertEqual(states["theta"], "unconfigured")
        self.assertEqual(states["options"], "unconfigured")
        self.assertFalse(
            any(
                "theta" in name or name in ("terminal", "options") for name in scheduled
            )
        )
        self.assertIn("archive-ib", scheduled)
        self.assertIn("equities", scheduled)

        # Re-enabling ThetaData seamlessly restores archiving without silently enabling other rights.
        self.update(theta="standard")
        resumed = policy.current(self.cfg)
        self.assertEqual(resumed["theta"], "standard")
        self.assertTrue(policy.effective_archive_theta(resumed))
        self.assertFalse(resumed["eq_hosted_colab"])
        self.assertFalse(resumed["drive_colab_enabled"])
        private2 = policy.materialize(self.cfg, resumed)
        self.assertTrue((private2 / "options.json").exists())
        options_cfg = json.loads(read(private2 / "options.json"))
        self.assertEqual(options_cfg["archive_config"], str(private2 / "history.json"))
        history2 = json.loads(read(private2 / "history.json"))
        self.assertIn("theta-index", history2["series"])
        snapshot2 = json.loads(read(private2 / "research-snapshot.json"))
        self.assertIn("thetadata", snapshot2["sources"])

    def test_disable_ibkr_with_archive_and_legacy_cross_hosted_preserves_and_pauses(
        self,
    ):
        before = self.seed_all_sources()

        # Disable ONLY IBKR while keeping archive_ib, ib_cross_device, ib_hosted_colab True.
        status = self.update(ib=False)
        after = policy.current(self.cfg)
        self.assertFalse(after["ib"])
        self.assertFalse(status["production"]["ib"])
        self.assertTrue(after["archive_ib"])
        self.assertTrue(after["ib_cross_device"])
        self.assertTrue(after["ib_hosted_colab"])
        self.assertEqual(after["key"], before["key"])
        self.assertTrue(self.cfg.ib.exists())
        self.assertTrue((self.owner.ledger / "minutes-v1.sqlite").exists())
        # ThetaData and Databento untouched.
        self.assertEqual(after["theta"], "pro")
        self.assertTrue(after["databento"])

        self.assertFalse(policy.effective_archive_ib(after))
        self.assertTrue(policy.effective_archive_theta(after))
        self.assertFalse(policy.market_permissions(after)["ibkr"])
        self.assertTrue(policy.market_permissions(after)["thetadata"])

        private = policy.materialize(self.cfg, after)
        history = json.loads(read(private / "history.json"))
        self.assertFalse(any(k.startswith("ib-") for k in history["series"]))
        self.assertIn("theta-index", history["series"])
        self.assertIn("mini", history["series"])
        snapshot = json.loads(read(private / "research-snapshot.json"))
        self.assertNotIn("ibkr", snapshot["sources"])
        self.assertIn("thetadata", snapshot["sources"])

        scheduled = []

        def fake_job(name, *args, **kwargs):
            scheduled.append(name)
            return "running"

        with (
            patch.object(self.owner, "job", side_effect=fake_job),
            patch.object(self.owner, "done", return_value=True),
            patch("production_market.supported", return_value=True),
            patch("production_service.listening", return_value=True),
            patch.object(self.owner, "radar", return_value="running"),
            patch.object(self.owner.backfill, "sample"),
        ):
            states = self.owner.schedule(after, private, self.root / "cache/history")
        self.assertEqual(states["ibkr"], "unconfigured")
        self.assertFalse(
            any(
                name in ("resume-ib", "checkpoint-ib", "archive-ib", "universe")
                for name in scheduled
            )
        )
        self.assertIn("archive-theta", scheduled)

        # Re-enabling IBKR restores archiving seamlessly.
        self.update(ib=True)
        resumed = policy.current(self.cfg)
        self.assertTrue(policy.effective_archive_ib(resumed))
        history2 = json.loads(
            read(policy.materialize(self.cfg, resumed) / "history.json")
        )
        self.assertIn("ib-bars", history2["series"])

    def test_disable_databento_and_disable_all_sources_preserves_vault_and_reenables(
        self,
    ):
        before = self.seed_all_sources()

        # Disable Databento while keeping eq_archive, eq_cross_device, eq_definitions.
        self.update(databento=False)
        after_eq = policy.current(self.cfg)
        self.assertFalse(after_eq["databento"])
        self.assertTrue(after_eq["eq_archive"] and after_eq["eq_cross_device"])
        self.assertEqual(after_eq["eq_definitions"], ROSTER)
        self.assertTrue(self.cfg.databento.exists())
        private_eq = policy.materialize(self.cfg, after_eq)
        self.assertFalse((private_eq / "equities.json").exists())
        self.assertNotIn(
            "mini", json.loads(read(private_eq / "history.json"))["series"]
        )
        self.assertNotIn(
            "databento",
            json.loads(read(private_eq / "research-snapshot.json"))["sources"],
        )

        # Now disable IBKR and ThetaData too while keeping archive_ib and archive_theta True.
        self.update(ib=False, theta="off")
        all_off = policy.current(self.cfg)
        self.assertFalse(policy.remote_enabled(all_off))
        self.assertEqual(all_off["key"], before["key"])
        self.assertEqual(all_off["primary"], before["primary"])
        self.assertEqual(all_off["backup"], before["backup"])
        private_off = policy.materialize(self.cfg, all_off)
        self.assertFalse((private_off / "history.json").exists())
        self.assertFalse((private_off / "history.conf").exists())
        self.assertFalse((private_off / "options.json").exists())

        # Re-enabling ThetaData restores history.json with the exact same catalog key.
        self.update(theta="value")
        private_back = policy.materialize(self.cfg, policy.current(self.cfg))
        history_back = json.loads(read(private_back / "history.json"))
        self.assertEqual(history_back["catalog_key"], before["key"])
        self.assertIn("theta-index", history_back["series"])
        self.assertFalse(any(k.startswith("ib-") for k in history_back["series"]))

    def test_consistency_checks_remain_strict_for_enabled_and_newly_granted_disabled_flags(
        self,
    ):
        self.seed_all_sources()
        # Turn off ThetaData and uncheck its archive/cross-device/hosted flags.
        self.update(
            theta="off",
            archive_theta=False,
            theta_cross_device=False,
            theta_hosted_colab=False,
            ib=False,
            archive_ib=False,
            ib_cross_device=False,
            ib_hosted_colab=False,
        )
        before_bytes = read(self.cfg.production)

        # Newly enabling archive on a disabled source MUST be refused with exact field.
        for bad_field in (
            "archive_theta",
            "archive_ib",
        ):
            with self.subTest(bad_field=bad_field):
                with self.assertRaises(Refused) as ctx:
                    self.update(**{bad_field: True})
                self.assertEqual(str(ctx.exception), "license")
                self.assertIn(bad_field, [d["field"] for d in ctx.exception.details])
                self.assertIsNotNone(ctx.exception.current_state)
                self.assertFalse(ctx.exception.current_state["saved"])
        self.assertEqual(read(self.cfg.production), before_bytes)

        # Live MBP-1 without MINI live on an enabled Databento source MUST fail with exact field.
        with self.assertRaises(Refused) as ctx:
            self.update(
                databento=True,
                eq_mini_mode="history_only",
                eq_mini_start="2024-01-01",
                eq_tick_mbp1_mode="live",
            )
        self.assertEqual(str(ctx.exception), "license")
        self.assertEqual(
            [d["field"] for d in ctx.exception.details], ["eq_tick_mbp1_mode"]
        )

        # Databento enabled without any product (neither MINI nor SUMMARY) MUST fail with exact field.
        with self.assertRaises(Refused) as ctx:
            self.update(databento=True, eq_mini_mode="off", eq_daily=False)
        self.assertEqual(str(ctx.exception), "market_grant")
        self.assertEqual([d["field"] for d in ctx.exception.details], ["eq_mini_mode"])

        # Disabling the ONLY source backing market_requests_enabled MUST fail with exact field & running state.
        self.update(
            market_requests_enabled=True,
            market_requests_in="synthetic-market-in",
            market_requests_out="synthetic-market-out",
        )
        with self.assertRaises(Refused) as ctx:
            self.update(databento=False)
        self.assertEqual(str(ctx.exception), "market_requests_market")
        self.assertEqual(
            [d["field"] for d in ctx.exception.details], ["market_requests_enabled"]
        )
        self.assertTrue(ctx.exception.current_state["databento"])

        # Disabling the ONLY archived source backing drive_colab_enabled MUST fail with exact field.
        self.update(
            market_requests_enabled=False,
            theta="pro",
            archive_theta=True,
            **RESEARCH,
        )
        with self.assertRaises(Refused) as ctx:
            self.update(theta="off")
        self.assertEqual(str(ctx.exception), "research_grant")
        self.assertEqual(
            [d["field"] for d in ctx.exception.details], ["drive_colab_enabled"]
        )
        self.assertEqual(ctx.exception.current_state["theta"], "pro")

    def test_http_and_holder_sock_return_pinpointed_fields_and_current_running_state(
        self,
    ):
        self.seed_all_sources()
        self.owner.source_states = {
            "databento": "running",
            "ib": "running",
            "theta": "running",
        }
        before_bytes = read(self.cfg.production)
        cfg = policy.current(self.cfg)
        invalid_value = {k: cfg[k] for k in policy.DEFAULT}
        invalid_value.update(
            eq_mini_mode="history_only",
            eq_mini_start="2024-01-01",
            eq_tick_mbp1_mode="live",
        )

        # 1. Loopback HTTP :8091
        server = Server(self.app, 0)
        port = server.server_port
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        self.addCleanup(server.server_close)
        self.addCleanup(thread.join, 2)
        self.addCleanup(server.shutdown)

        req = Request(
            f"http://127.0.0.1:{port}/api",
            data=json.dumps(
                {
                    "action": "production",
                    "args": {"value": invalid_value},
                    "revision": self.cfg.revision(),
                }
            ).encode(),
            headers={
                "Content-Type": "application/json",
                "Origin": f"http://127.0.0.1:{port}",
                "Authorization": f"Bearer {self.session}",
            },
            method="POST",
        )
        with self.assertRaises(HTTPError) as http_err:
            urlopen(req, timeout=5)
        self.assertEqual(http_err.exception.code, 400)
        body = json.loads(http_err.exception.read().decode())
        self.assertEqual(body["error"], "license")
        self.assertEqual(body["fields"], ["eq_tick_mbp1_mode"])
        self.assertEqual(body["details"][0]["field"], "eq_tick_mbp1_mode")
        self.assertIn("MBP-1", body["details"][0]["label"])
        self.assertFalse(body["current_state"]["saved"])
        active_keys = {s["key"] for s in body["current_state"]["active_sources"]}
        self.assertEqual(active_keys, {"databento", "ib", "theta"})
        # Never leak secrets, paths, or Drive folder IDs in error payload.
        serialized = json.dumps(body, ensure_ascii=False)
        for forbidden in (
            cfg["key"],
            cfg["primary"],
            cfg["backup"],
            str(self.root),
            self.key,
        ):
            self.assertNotIn(forbidden, serialized)

        # 2. Same-origin holder.sock RPC
        with holder_service(self.app):
            sock_path = self.root / "run/production/holder.sock"
            with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as client:
                client.connect(str(sock_path))
                payload = {
                    "binding": sha256(b"synthetic-holder-session").hexdigest(),
                    "action": "production",
                    "args": {
                        "value": {
                            k: cfg[k]
                            for k in policy.DEFAULT
                            if k not in policy.RESEARCH
                        }
                        | {
                            "macro_source": "events",
                            "macro_license": "licensed",
                            "macro_until": "",
                        }
                    },
                    "revision": self.cfg.revision(),
                    "confirmation": self.key,
                }
                client.sendall(json.dumps(payload).encode())
                client.shutdown(socket.SHUT_WR)
                raw = b""
                while chunk := client.recv(65536):
                    raw += chunk
        holder_reply = json.loads(raw.decode())
        self.assertEqual(holder_reply["error"], "license")
        self.assertEqual(holder_reply["fields"], ["macro_until"])
        self.assertFalse(holder_reply["current_state"]["saved"])
        self.assertEqual(
            {s["key"] for s in holder_reply["current_state"]["active_sources"]},
            {"databento", "ib", "theta"},
        )
        self.assertEqual(read(self.cfg.production), before_bytes)

    def test_js_disable_source_and_error_pinpointing_suite(self):
        result = subprocess.run(
            ["node", str(REPO / "tests/host_setup_disable_source_js_test.mjs")],
            check=False,
            capture_output=True,
            text=True,
            timeout=30,
        )
        self.assertEqual(result.returncode, 0, msg=result.stdout + result.stderr)
        self.assertIn("PASS #312", result.stdout)


if __name__ == "__main__":
    unittest.main()
