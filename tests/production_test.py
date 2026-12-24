"""Offline installation, private configuration and host orchestration contracts."""

from contextlib import redirect_stdout
from datetime import date
from io import StringIO
import json
import os
from pathlib import Path
import sqlite3
import sys
import tempfile
import unittest
from unittest.mock import Mock, patch

REPO = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO / "scripts"))
import fertile_admin as cli
import production_policy as policy
import production_service as service
from host_config import Refused, admin_token, initialize, private_dir, read, write
from host_drive import Drive, seal, unseal
from host_setup import Console
from production_jobs import vx_expirations
from production_status import observe

DRIVE = b'[setup]\ntype = drive\nroot_folder_id = test-folder-only\ntoken = {"access_token":"example","refresh_token":"fake-token"}\n'


class Production(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        for name in ("run", "config", "cache", "data/replay", "data/research/research-v2"):
            (self.root / name).mkdir(parents=True)
        (self.root / "run/control.lock").touch(mode=0o600)
        (self.root / "config/runtime.env").write_text(
            "FERTILE_MARKET_SOURCE=replay\nFERTILE_ENABLE_STRATEGY_SYNC=0\n"
        )
        self.secrets = private_dir(self.root / "secrets")
        self.log = StringIO()
        initialize(self.secrets, "production", self.log)
        self.key = admin_token(self.secrets)
        self.app = Console(self.root, REPO)
        self.session = self.app.authenticate("login", self.key)
        self.owner = self.app.production
        self.cfg = self.app.config
        self.addCleanup(self.owner.close)

    def invoke(self, name, **args):
        return self.app.dispatch(name, args, self.cfg.revision(), self.session)["status"]

    def policy(self, **kw):
        return self.invoke("production", value=dict(policy.DEFAULT, **kw))

    def accounts(self):
        self.invoke(
            "ibkr",
            value=dict(
                mode="paper", account="DU" + str(1324), username="synthetic", password="test login"
            ),
        )
        self.invoke("theta", value="synthetic-only")

    def remote(self):
        write(self.app.drive.path, DRIVE)
        with (
            patch("production_policy.subprocess.run", return_value=Mock(stdout=b"a" * 45)),
            patch.object(Drive, "run", return_value=b""),
        ):
            return self.policy(
                ib=True,
                theta="pro",
                archive_ib=True,
                archive_theta=True,
                primary="https://drive.google.com/drive/folders/history-only?usp=sharing",
                backup="second-folder",
                macro_source="events",
                macro_license="licensed",
                macro_until="2099-12-31",
                budget_gib=16,
            )

    def test_role_entry_and_protected_legacy_upgrade(self):
        record = {"root": str(self.root)}
        cli.check_role(record, "production", self.root)
        with self.assertRaisesRegex(ValueError, "另一角色"):
            cli.check_role(record, "research", self.root)
        with self.assertRaisesRegex(ValueError, "另一角色"):
            cli.check_role(dict(record, role="research"), "production", self.root)
        with self.assertRaisesRegex(ValueError, "其他安装根"):
            cli.check_role(record, "production", self.root / "other")
        with (
            patch.object(sys, "argv", ["fertile", "install", "production", "--dry-run"]),
            patch.object(cli.host, "check_os"),
            patch.object(cli, "ROOT_RECORD", self.root / "absent"),
            patch.object(cli.host, "safe_root", return_value=self.root),
            patch.object(cli.host, "ROOT", self.root),
            patch.object(cli, "preflight") as preflight,
            patch.object(os, "umask"),
            patch.object(cli.trx, "PENDING", self.root / "pending"),
            redirect_stdout(self.log),
        ):
            cli.main()
            args = preflight.call_args.args[0]
            self.assertTrue(args.setup and args.with_gateway)
            self.assertFalse(args.from_source)
            self.assertIsNone(args.commit)
        with (
            patch.object(sys, "argv", ["fertile", "install", "research", "--setup"]),
            patch.object(os, "umask"),
            self.assertRaisesRegex(ValueError, "研究机"),
        ):
            cli.main()

    def test_non_tty_login_survives_reinstall_without_exposing_the_key(self):
        self.assertFalse(self.log.getvalue())
        self.accounts()
        before = self.cfg.export()
        initialize(self.secrets, "production", self.log)
        self.assertEqual(self.key, admin_token(self.secrets))
        self.assertEqual(before, self.cfg.export())
        self.assertFalse(self.log.getvalue())
        self.assertEqual(self.app.strategy.source, "replay")
        self.assertFalse(self.app.strategy.auto.exists())
        self.assertFalse(self.app.strategy.local_feed.exists())
        self.assertFalse(self.app.gateway.processes)
        self.assertFalse(self.app.strategy.children)

    def test_no_account_starts_installers_but_no_provider_or_strategy(self):
        with patch("production_service.subprocess.Popen") as spawn:
            self.owner.tick()
            self.owner.monitor()
        self.assertEqual(spawn.call_count, 2)
        self.assertEqual(set(self.owner.jobs), {"install-terminal", "install-gateway"})
        status = read(self.owner.run / "status.json")
        self.assertNotIn(self.key.encode(), status)
        self.assertNotIn(os.fsencode(self.root), status)
        self.assertFalse(self.app.strategy.children)
        services = {s["component"]: s["state"] for s in json.loads(status)["services"]}
        self.assertEqual(services["ibkr"], "unconfigured")
        self.assertEqual(services["theta"], "unconfigured")
        self.assertEqual(services["drive"], "unconfigured")
        self.assertEqual(self.app.status()["production"]["theta"], "off")

    def test_permissions_and_disk_budget_cannot_be_inferred_or_supplied_as_paths(self):
        for values in (
            dict(archive_ib=True),
            dict(archive_theta=True),
            dict(indexes=["SPX"]),
            dict(ib=True, indexes=["UNKNOWN"]),
            dict(news_text=True),
            dict(cache="/etc"),
            dict(ib=1),
            dict(theta="free"),
            dict(theta="pro", budget_gib=0),
            dict(cache="/mnt/store/../secret"),
            dict(cache="/srv/this-does-not-exist"),
            dict(macro_source="x", macro_license="test", macro_until="2020-01-01"),
        ):
            with self.subTest(values), self.assertRaises(Refused):
                self.policy(**values)
        self.assertFalse(self.cfg.production.exists())
        self.accounts()
        self.assertFalse(self.owner.collect_ib())
        self.assertFalse(self.app.gateway.processes)

    def test_independent_tiers_and_vx_contract_dates(self):
        for tier, start in policy.START.items():
            self.policy(theta=tier)
            cfg = policy.current(self.cfg)
            folder = policy.materialize(self.cfg, cfg)
            options = json.loads(read(folder / "options.json"))
            self.assertEqual(options["history_start"], start)
            self.assertEqual(options["minutes"], tier == "pro")
            self.assertEqual(options["trade_quotes"], tier != "value")
            self.assertEqual(options["daily_greeks"], tier != "value")
            self.assertEqual(options["ohlc"], "all")
            self.assertTrue(options["all_roots"] and options["all_details"])
            radar = policy.radar(cfg, False, True, {})
            self.assertNotIn("ib", radar)
            self.assertEqual(radar["theta"]["history_only"], tier != "pro")
            self.assertEqual(radar["theta"]["capture_trades"], tier == "pro")
            self.assertNotIn("archive_config", options)
        self.policy(ib=True, indexes=["SPX", "VIX"], vx=True)
        contracts = vx_expirations(
            date(2025, 2, 3), lambda day: day.weekday() < 5 and day != date(2025, 4, 18)
        )
        self.assertIn("VX-20250318", contracts)  # Good Friday
        self.assertIn("VX-20250219", contracts)
        radar = policy.radar(policy.current(self.cfg), True, False, contracts)
        self.assertNotIn("theta", radar)
        self.assertEqual(set(radar["ib"]["full_market"]["references"]), {"SPX", "VIX", *contracts})
        self.assertEqual(radar["ib"]["full_market"]["max_in_flight"], 3)

    def test_backup_preserves_both_crypt_roots_and_recovery_key_without_ui_leak(self):
        self.accounts()
        result = self.remote()
        cfg = policy.current(self.cfg)
        private = policy.materialize(self.cfg, cfg)
        before = read(private / "history.json")
        storage = json.loads(before)
        macro = json.loads(read(private / "macro.json"))
        self.assertEqual(len(storage["series"]), 7)
        self.assertEqual(storage["max_bytes"] + macro["max_bytes"], 16 * policy.GIB)
        self.assertNotEqual(storage["cache"], macro["cache"])
        raw = read(private / "history.conf").decode()
        for key in ("primary", "backup", "key", "password"):
            self.assertNotIn(cfg[key], json.dumps(result))
        self.assertNotIn("example", json.dumps(result))
        self.assertIn("[history-backup-drive]", raw)
        self.assertIn("[history-drive]", raw)
        self.assertEqual(raw.count("type = crypt"), 2)
        self.assertEqual(raw.count("password = "), 2)
        self.assertNotIn("test-folder-only", raw)
        self.assertFalse(self.app.strategy.children)
        with self.assertRaisesRegex(Refused, "drive_folder"):
            self.owner.check_drive(DRIVE.replace(b"test-folder-only", b"history-only"))
        backup = seal("synthetic", self.cfg.export(), "this is a test only")
        self.assertNotIn(cfg["key"].encode(), backup)
        self.cfg.production.unlink()
        self.app.save(unseal("synthetic", backup, "this is a test only"))
        self.assertEqual(policy.current(self.cfg), cfg)
        policy.materialize(self.cfg, cfg)
        self.assertEqual(read(private / "history.json"), before)
        with self.assertRaisesRegex(Refused, "drive_folder"):
            self.policy(ib=True, archive_ib=True, primary="another-folder")
        with self.assertRaisesRegex(Refused, "drive_folder"):
            self.policy(ib=True, archive_ib=True, backup="history-only")

    def test_migrate_history_identities_without_old_credentials_or_local_paths(self):
        self.accounts()
        self.remote()
        original = policy.current(self.cfg)
        private = policy.materialize(self.cfg, original)
        old = json.loads(read(private / "history.json"))
        old["series"]["ib-bars"]["version"] = "legacy.3"
        old["series"]["ib-bars"]["hot_sessions"] = 31
        old["protected"] = ["SPY"]
        old["cache"] = "/opt/no-longer-mounted"
        remotes = read(private / "history.conf").decode().replace("example", "old-token")
        remotes += "password2 = " + "b" * 45 + "\n"
        self.cfg.production.unlink()
        cfg = dict(policy.DEFAULT, ib=True, archive_ib=True, theta="pro", archive_theta=True)
        upload = {"history": json.dumps(old), "remotes": remotes}
        with patch(
            "production_restore.empty_folders", side_effect=AssertionError("not a new disk")
        ):
            result = self.invoke("production", value=cfg, restore=upload)
        migrated = policy.current(self.cfg)
        self.assertNotIn(original["key"], json.dumps(result))
        policy.materialize(self.cfg, migrated)
        updated = json.loads(read(private / "history.json"))
        self.assertNotEqual(updated["cache"], old["cache"])
        self.assertEqual(updated["series"], old["series"])
        self.assertEqual(updated["catalog_key"], old["catalog_key"])
        self.assertEqual(updated["protected"], ["SPY"])
        combined = read(private / "history.conf")
        self.assertNotIn(b"old-token", combined)
        self.assertIn(b"password2 = " + b"b" * 45, combined)
        with self.assertRaises(Refused):
            self.invoke("production", value=cfg, restore=upload)
        before = read(self.cfg.production)
        with self.assertRaisesRegex(Refused, "drive_folder"):
            self.app.save({"production": dict(migrated, key="f" * 64)})
        self.assertEqual(before, read(self.cfg.production))

    def test_new_archive_must_have_two_empty_folders_and_conflicting_roots_fail_closed(self):
        write(self.app.drive.path, DRIVE)
        with (
            patch("production_policy.subprocess.run", return_value=Mock(stdout=b"y" * 45)),
            patch.object(Drive, "run", side_effect=[b"", b"opaque-old-root/\n"]) as listing,
        ):
            with self.assertRaisesRegex(Refused, "archive_exists"):
                self.policy(
                    ib=True, archive_ib=True, primary="first-folder", backup="second-folder"
                )
            self.assertFalse(self.cfg.production.exists())
            self.assertEqual(listing.call_count, 2)
        with patch.object(Drive, "run", side_effect=AssertionError("no Drive")):
            with self.assertRaisesRegex(Refused, "drive_folder"):
                self.policy(ib=True, archive_ib=True, primary="same-folder", backup="same-folder")

    def test_same_folder_link_and_id_are_rejected_before_key_generation(self):
        write(self.app.drive.path, DRIVE)
        with (
            patch.object(policy.secrets, "token_hex", side_effect=AssertionError("no new key")),
            patch("production_policy.subprocess.run", side_effect=AssertionError("no rclone")),
            self.assertRaisesRegex(Refused, "drive_folder"),
        ):
            self.policy(
                ib=True,
                archive_ib=True,
                primary="https://drive.google.com/drive/folders/same-folder?usp=sharing",
                backup="same-folder",
            )
        self.assertFalse(self.cfg.production.exists())

    def test_ledger_licenses_preserved_and_cold_study_count_uses_its_own_receipts(self):
        with sqlite3.connect(self.owner.ledger / "options-v1.sqlite") as db:
            db.executescript("""
                CREATE TABLE option_owner(id INTEGER, license TEXT);
                CREATE TABLE work(day TEXT, state TEXT);
                CREATE TABLE source_days(released INTEGER);
                CREATE TABLE cold_study(day TEXT,root TEXT);
            """)
            db.execute("INSERT INTO option_owner VALUES (?,?)", (1, "approved-existing"))
            db.execute("INSERT INTO work VALUES (?,?)", ("2000-01-03", "done"))
            db.execute("INSERT INTO source_days VALUES (?)", (1,))
            db.executemany(
                "INSERT INTO cold_study VALUES (?,?)",
                [("2000-01-03", code) for code in ("EXAMPLE", "TEST")],
            )
        self.assertEqual(self.owner.summary()["theta_license"], "approved-existing")
        with self.assertRaisesRegex(Refused, "license"):
            self.policy(theta="standard")
        self.policy(theta="standard", theta_license="approved-existing")
        data, errors = observe(self.owner.ledger, self.root / "cache", 32)
        self.assertEqual(errors, set())
        self.assertEqual(data["coverage"][0]["archived"], 2)

    def test_gaps_storage_and_symbols_do_not_include_an_account_or_raw_records(self):
        with sqlite3.connect(self.owner.ledger / "minutes-v1.sqlite") as db:
            db.executescript("""
                CREATE TABLE listings(until_day);
                CREATE TABLE jobs(day,state,source,actual,archive);
            """)
            db.executemany("INSERT INTO listings VALUES (?)", [(None,), (None,), ("2024-12-31",)])
            db.executemany(
                "INSERT INTO jobs VALUES (?,?,?,?,?)",
                [
                    ("2025-01-02", "complete", "ibkr", 390, "private-digest"),
                    ("2025-01-03", "retry", "ibkr", 20, None),
                    ("2025-01-06", "blocked", "ibkr", 0, None),
                    ("2025-01-07", "complete", "databento", 390, None),
                ],
            )
        cache = policy.cache_directory(self.cfg, policy.current(self.cfg))
        detail, errors = observe(self.owner.ledger, cache, 32)
        self.assertFalse(errors)
        self.assertEqual(detail["symbols"], 2)
        self.assertEqual(
            detail["coverage"],
            [
                dict(
                    product="ibkr",
                    first_day="2025-01-02",
                    last_day="2025-01-03",
                    completed=1,
                    pending=1,
                    gaps=1,
                    blocked=1,
                    archived=1,
                )
            ],
        )
        self.assertEqual(detail["storage"]["budget_mib"], 32768)
        self.assertNotIn("private-digest", json.dumps(detail))
        (self.owner.ledger / "options-v1.sqlite").symlink_to(self.cfg.directory / "web.env")
        self.assertIn("options", observe(self.owner.ledger, cache, 32)[1])

    def test_manual_writers_keep_the_original_market_owner(self):
        self.accounts()
        self.policy(ib=True, theta="standard")
        for flag in ("FERTILE_ENABLE_MARKET_RADAR", "FERTILE_ENABLE_OPTION_HISTORY"):
            with self.subTest(flag=flag), patch.dict(self.app.strategy.settings, {flag: "1"}):
                manual = service.Production(self.app)
                self.assertEqual(manual.summary(), {"manual": True})
                with (
                    patch.object(manual.thread, "start") as start,
                    patch.object(self.app.gateway, "login") as login,
                ):
                    manual.start()
                    manual.monitor()
                    start.assert_not_called()
                    login.assert_not_called()
                with self.assertRaisesRegex(Refused, "manual_collection"):
                    manual.check_settings(policy.current(self.cfg))

    def test_job_order_drive_retry_and_theta_independence(self):
        self.accounts()
        self.remote()
        owner = self.owner

        def spawn(argv, **kwargs):
            child = Mock(args=list(map(str, argv)))
            child.poll.return_value = None
            return child

        with (
            patch("production_service.subprocess.Popen", side_effect=spawn),
            patch("production_service.signal_group"),
            patch("production_service.listening", return_value=False) as listening,
        ):
            owner.tick()
            jobs = owner.jobs
            self.assertNotIn("radar", jobs)
            self.assertNotIn("universe", jobs)
            self.assertNotIn("options", jobs)
            for key in ("ib", "theta"):
                self.assertIn("--recover-legacy", jobs["resume-" + key].process.args)
                self.assertNotIn("checkpoint-" + key, jobs)
            for key in ("install-terminal", "resume-theta"):
                jobs[key].process.poll.return_value = 0
            jobs["resume-ib"].process.poll.return_value = 1
            jobs["install-gateway"].process.poll.return_value = 1
            owner.tick()
            self.assertNotIn("universe", jobs)
            self.assertIn("terminal", jobs)
            self.assertIn("checkpoint-theta", jobs)
            self.assertIn("macro", jobs)
            listening.return_value = True
            owner.tick()
            self.assertIn("options", jobs)
            self.assertIn("--follow", jobs["options"].process.args)
            options = jobs["options"].process
            self.assertNotIn("ib", json.loads(read(owner.private / "radar.json")))
            # IB recovery may briefly need the shared radar directory lock,
            # but never owns or restarts the independent Theta history loop.
            jobs["resume-ib"].next = 0
            owner.tick()
            jobs["resume-ib"].process.poll.return_value = 0
            owner.tick()
            self.assertIn("automatic", jobs["universe"].process.args)
            self.assertIn("--approved", jobs["universe"].process.args)
            self.assertNotIn("--input", jobs["universe"].process.args)
            self.assertIn("checkpoint-ib", jobs)
            self.assertNotIn("archive-ib", jobs)
            (owner.ledger / "minutes-v1.sqlite").touch(mode=0o600)
            jobs["universe"].process.poll.return_value = 0
            owner.tick()
            self.assertIn("archive-ib", jobs)
            self.assertIn("--release", jobs["archive-ib"].process.args)
            self.assertIn("ib", json.loads(read(owner.private / "radar.json")))
            jobs["archive-ib"].process.poll.return_value = 1
            owner.tick()
            self.assertTrue(jobs["archive-ib"].failed)
            self.assertIs(options, jobs["options"].process)
            jobs["archive-ib"].next = 0
            owner.tick()
            self.assertIn("archive", jobs["archive-ib"].process.args)
            self.assertIs(options, jobs["options"].process)
            self.assertFalse(self.app.strategy.children)
            self.assertFalse(self.app.gateway.processes)
            owner.stop(*jobs)

    def test_explicit_gateway_stop_survives_unrelated_settings_and_restart(self):
        self.accounts()
        self.policy(ib=True)
        self.invoke("stop-gateway")
        self.assertTrue(self.owner.paused.exists())
        self.policy(ib=True, theta="value", budget_gib=12)
        restarted = service.Production(self.app)
        restarted.gateway_installed = True
        with patch.object(self.app.gateway, "login") as login:
            restarted.monitor()
            login.assert_not_called()
            self.assertEqual(restarted.gateway_status, "disabled")
            self.invoke("login-gateway", mode="paper")
            login.assert_called_once_with("paper", False, collection=True)
        self.assertFalse(self.owner.paused.exists())
        self.assertFalse(self.app.strategy.local_feed.exists())
        self.assertFalse(self.app.strategy.auto.exists())

    def test_start_errors_back_off_and_only_log_safe_fields(self):
        job = service.Job("archive-ib")
        logs = StringIO()
        with (
            redirect_stdout(logs),
            patch.object(service.time, "monotonic", return_value=0) as clock,
            patch.object(service.subprocess, "Popen", side_effect=OSError("private path")) as spawn,
        ):
            for now, delay in ((0, 60), (60, 120), (180, 240), (420, 480), (900, 900), (1800, 900)):
                clock.return_value = now
                self.assertEqual(job.tick({}, self.root, ["private argument"]), "retrying")
                self.assertEqual(job.next, now + delay)
                clock.return_value = job.next - 1
                self.assertEqual(job.tick({}, self.root, ["private argument"]), "retrying")
        self.assertEqual(spawn.call_count, 6)
        self.assertIn("production archive-ib start_failed retry_in=900s", logs.getvalue())
        self.assertNotIn("private", logs.getvalue())

    def test_failing_job_retries_without_busy_loop_or_duplicate_workers(self):
        now = 1
        child = Mock()
        child.poll.return_value = 1
        job = service.Job("history")
        with (
            patch.object(service.time, "monotonic", side_effect=lambda: now),
            patch.object(service.subprocess, "Popen", return_value=child) as spawn,
        ):
            self.assertEqual(job.tick({}, self.root, ["synthetic"], interval=0), "starting")
            self.assertEqual(job.tick({}, self.root, ["synthetic"], interval=0), "retrying")
            self.assertEqual(job.tick({}, self.root, ["synthetic"], interval=0), "retrying")
            self.assertEqual(spawn.call_count, 1)
            now += service.RETRY
            self.assertEqual(job.tick({}, self.root, ["synthetic"], interval=0), "starting")
            child.poll.return_value = 0
            self.assertEqual(job.tick({}, self.root, ["synthetic"], interval=0), "running")
            self.assertTrue(job.success)
            now += 9999
            self.assertEqual(job.tick({}, self.root, ["synthetic"], interval=0), "running")
            self.assertEqual(spawn.call_count, 2)


if __name__ == "__main__":
    unittest.main()
