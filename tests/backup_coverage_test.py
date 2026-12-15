"""Check current remote coverage without exposing a backup target or contacting Drive."""

from contextlib import contextmanager
from datetime import datetime, timedelta, timezone
import json
import os
from pathlib import Path
import shutil
import subprocess
from types import SimpleNamespace
import unittest
from unittest.mock import patch

import backup_remote_test as fixtures
import backup
from backup_crypt import BackupRemote
import backup_remote as remote
import backup_wal
import healthwatch


@unittest.skipUnless(
    fixtures.RCLONE and fixtures.AGE and fixtures.AGE_KEYGEN, "Install age and rclone"
)
class Coverage(unittest.TestCase):
    def setUp(self):
        self.f = f = fixtures.EncryptedRecovery()
        self.addCleanup(f.doCleanups)
        f.setUp()
        (f.box / "logs/healthwatch").mkdir(parents=True)
        self.config = {"backup_at_utc": "00:00"}
        self.scheduler = healthwatch.RemoteBackup(f.box)
        self.cache = remote.state_path(f.box)
        self.now = datetime.now(timezone.utc)
        if self.now.second < 20:
            self.now -= timedelta(seconds=20)

    def publish(self):
        full = self.f.success("full", cut=(self.now - timedelta(seconds=10)).strftime(backup.STAMP))
        hour = self.f.success(
            "hourly", cut=(self.now - timedelta(seconds=5)).strftime(backup.STAMP)
        )
        self.assertEqual(hour["current_recoverable_point"], hour["point"])
        self.assertEqual(hour["current_full_at"], remote.iso_point(full["point"]))
        self.assertFalse(hour["alert"])
        return full["point"], hour["point"]

    def cached(self):
        before = self.cache.read_bytes()
        with (
            patch.object(BackupRemote, "_run", side_effect=AssertionError("network access")),
            patch.object(subprocess, "Popen", side_effect=AssertionError("child launched")),
            patch.object(Path, "iterdir", side_effect=AssertionError("directory walk")),
            patch.object(Path, "rglob", side_effect=AssertionError("directory walk")),
        ):
            status = self.f.success("status", "--cached")
            checks = self.scheduler.observe(self.config, self.now, True)
        self.assertEqual(self.cache.read_bytes(), before)
        for key in ("coverage", "publication"):
            self.assertEqual(
                checks["backup:remote_" + key]["state"],
                "failed" if status[key + "_alert"] else "ok",
            )
        public = json.dumps([status, checks])
        for value in (
            self.f.recipient,
            str(self.f.root),
            self.f.remote_name,
            self.f.marker,
            "isolated_next",
            "synthetic_scope",
            "binance-spot-trades",
            backup.Box(monitor_root=self.f.box).snapshot_id(),
        ):
            self.assertNotIn(value, public)
        return status

    def assert_historical(self, status, known):
        self.assertEqual(status["last_recoverable_point"], known)
        self.assertTrue(status["alert"] and status["coverage_alert"])
        self.assertIsNone(status["current_recoverable_point"])
        self.assertIsNone(status["current_full_at"])
        self.assertIsNone(status["current_hourly_at"])

    def test_target_drift_invalidates_coverage_and_reschedules_due_jobs(self):
        f = self.f
        _, known = self.publish()
        alternate = f.root / "isolated-data"
        alternate.mkdir()
        for key, value in (
            ("FERTILE_WEB_DATABASE", "isolated_next"),
            ("FERTILE_DATA_ROOT", str(alternate)),
            ("FERTILE_BACKUP_CATALOG", str(alternate / "catalog")),
            ("FERTILE_RESEARCH_ROOT", str(f.box / "data/research/alternate")),
            ("PGHOST", str(alternate / "postgres")),
            ("PGPORT", "6543"),
            ("FERTILE_MARKET_SOURCE", "ib"),
        ):
            with self.subTest(key=key), patch.dict(os.environ, {key: value}):
                status = self.cached()
                self.assert_historical(status, known)
                self.assertFalse(status["publication_alert"])
        self.assertEqual(self.cached()["current_recoverable_point"], known)
        with patch.dict(os.environ, {"FERTILE_WEB_DATABASE": "isolated_next"}):
            self.assert_historical(f.success("status"), known)
            with patch.object(subprocess, "Popen") as launch:
                self.scheduler.observe(self.config, self.now, False)
                self.assertEqual([c.args[0][-1] for c in launch.call_args_list], ["full", "hourly"])
            self.assertIn("verified full recovery point", f.invoke("hourly")[0])
            current = f.success("full")["point"]
            self.assertIsNone(f.success("status", "--cached")["current_hourly_at"])
            next_hour = f.success("hourly")["point"]
            self.assertEqual(
                [p.id for p in f.read_inventory().chain(next_hour)], [current, next_hour]
            )
        original = f.success("status")
        self.assertEqual(original["last_recoverable_point"], next_hour)
        self.assertEqual(original["current_recoverable_point"], known)

    def test_wal_scope_normalizes_selection_and_rechecks_local_permissions(self):
        f = self.f
        old = f.success("full")["point"]
        policies = {}
        for product in ("a", "b"):
            path = f.data / backup_wal.WAL_ROOT / "synthetic_scope" / product
            path.mkdir(parents=True)
            (path / "checkpoint.json").touch()
            policies[product] = {
                "source": "synthetic_scope",
                "product": product,
                "license": "fixture",
                "record_local": True,
                "backup_personal_drive": True,
                "display_live": False,
                "derive_non_display": False,
            }
            backup.atomic_json(path / "access.json", policies[product])

        def cli(_binary, _root, action, *args):
            if action == "products":
                return json.dumps(list(policies.values())).encode()
            self.assertEqual(action, "manifest")
            access = policies[args[-1]]
            wal = dict(
                version=1,
                source=access["source"],
                product=access["product"],
                sealed_through="0",
                segments=[],
            )
            return json.dumps({"access": access, "wal": wal}).encode()

        self.assert_historical(self.cached(), old)
        os.environ["FERTILE_BACKUP_WAL_BIN"] = str(f.root / "missing-tool")
        self.assertEqual(self.cached()["publication_status"], "tools_unavailable")
        os.environ["FERTILE_BACKUP_WAL_BIN"] = str(fixtures.AGE)
        os.environ["FERTILE_BACKUP_WAL_PRODUCTS"] = "synthetic_scope/b,synthetic_scope/a"
        with patch.object(backup_wal, "cli", cli):
            self.assert_historical(f.success("status"), old)
            self.assertIn("verified full recovery point", f.invoke("hourly")[0])
            current = f.success("full")["point"]
            self.now = datetime.now(timezone.utc)
            os.environ["FERTILE_BACKUP_WAL_PRODUCTS"] = "synthetic_scope/a, synthetic_scope/b"
            os.environ["FERTILE_BACKUP_WAL_BIN"] = str(fixtures.RCLONE)
            self.assertFalse(self.cached()["alert"])
            for selection in ("synthetic_scope/a", "synthetic_scope/missing", "bad", None):
                with self.subTest(selection=selection), patch.dict(os.environ, {}):
                    if selection:
                        os.environ["FERTILE_BACKUP_WAL_PRODUCTS"] = selection
                    else:
                        del os.environ["FERTILE_BACKUP_WAL_PRODUCTS"]
                    self.assert_historical(self.cached(), current)
                    self.assert_historical(f.success("status"), current)
            self.assertEqual(f.success("status")["current_recoverable_point"], current)
            revoked = f.data / backup_wal.WAL_ROOT / "synthetic_scope/a/access.json"
            backup.atomic_json(revoked, dict(policies["a"], backup_personal_drive=False))
            self.assertEqual(self.cached()["publication_status"], "configuration_unavailable")
            self.assert_historical(f.success("status"), current)
            revoked.unlink()
            os.mkfifo(revoked)
            self.assertEqual(self.cached()["publication_status"], "configuration_unavailable")
            self.assertEqual(f.restore_snapshot(old, f.root / "prior")["point"], old)

    def test_historical_grants_require_a_new_full_and_protect_the_old_archive(self):
        f = self.f
        old = f.success("full", cut=(self.now - timedelta(days=8)).strftime(backup.STAMP))["point"]
        series = f.catalog / "historical/binance-spot-trades/synthetic"
        series.mkdir(parents=True)
        self.assertEqual(self.cached()["current_recoverable_point"], old)
        (series / ".writer.lock").touch()
        day = series / "2026-01-01.parquet"
        day.write_bytes(b"synthetic day")
        self.assert_historical(self.cached(), old)
        self.assertEqual(f.success("status")["publication_status"], "configuration_unavailable")
        self.assertIn("Encrypted backup failed", f.invoke("hourly")[0])
        os.environ["FERTILE_BACKUP_HISTORICAL_SOURCES"] = "binance-spot-trades,binance"
        self.assert_historical(f.success("status"), old)
        self.assertIn("verified full recovery point", f.invoke("hourly")[0])
        full = f.success("full")["point"]
        os.environ["FERTILE_BACKUP_HISTORICAL_SOURCES"] = "binance, binance-spot-trades"
        hour = f.success("hourly")["point"]
        self.now = datetime.now(timezone.utc)
        self.assertEqual(self.cached()["current_recoverable_point"], hour)
        self.assertEqual([p.id for p in f.read_inventory().chain(hour)], [full, hour])
        self.authorize_retention(hour)
        with patch.dict(os.environ, FERTILE_BACKUP_HISTORICAL_SOURCES="binance-spot-trades"):
            self.assert_historical(self.cached(), hour)
            self.assertIn("current target", f.invoke("prune")[0])
        with patch.dict(os.environ, FERTILE_BACKUP_DAYS="1", FERTILE_BACKUP_WEEKS="0"):
            self.assertEqual(f.success("prune"), {"pruned": 0, "retained": 3})
        f.restore_snapshot(old, f.root / "prior")
        f.restore_snapshot(hour, f.root / "latest")
        relative = day.relative_to(f.data)
        self.assertFalse((f.root / "prior" / relative).exists())
        self.assertEqual((f.root / "latest" / relative).read_bytes(), day.read_bytes())

    def test_empty_series_do_not_hide_unapproved_history_or_unsafe_metadata(self):
        f = self.f
        source = f.catalog / "historical/binance-spot-trades"
        for name in ("one", "two", "three", "four"):
            (source / name).mkdir(parents=True)
        old = f.success("full")["point"]
        self.now = datetime.now(timezone.utc)
        self.assertFalse(self.cached()["alert"])
        series = list(source.iterdir())
        scan = os.scandir
        opened = []

        @contextmanager
        def first_only(path):
            opened.append(path)
            with scan(path) as entries:

                def limited():
                    if (first := next(entries, None)) is not None:
                        yield first
                        self.fail("enumerated historical payloads")

                yield limited()

        def observe(path):
            if Path(path) in series:
                return first_only(Path(path))
            self.assertNotIn(source, Path(path).parents)
            return scan(path)

        for index in (len(series) - 1, 0):
            active = series[index]
            lock = active / ".writer.lock"
            day = active / "2026-01-01.parquet"
            lock.touch()
            day.write_bytes(b"synthetic")
            opened.clear()
            with patch.object(os, "scandir", observe):
                self.assertEqual(remote.active_target(f.box), (None, "configuration_unavailable"))
                self.assertEqual(opened, series[: index + 1])
            self.assert_historical(self.cached(), old)
            self.assert_historical(f.success("status"), old)
            self.assertIn("Encrypted backup failed", f.invoke("hourly")[0])
            day.unlink()
            lock.unlink()
        self.assertEqual(f.success("status")["current_recoverable_point"], old)

        broken = source / "malformed"
        broken.symlink_to(series[0])
        self.assert_historical(self.cached(), old)
        broken.unlink()
        os.mkfifo(broken)
        self.assert_historical(self.cached(), old)
        broken.unlink()

        def vanished(path):
            if Path(path) == series[-1]:
                raise FileNotFoundError
            return scan(path)

        with patch.object(os, "scandir", vanished):
            self.assert_historical(self.cached(), old)
        self.assertFalse(self.cached()["alert"])

    def test_cyclic_target_path_only_fails_the_affected_backup_checks(self):
        f = self.f
        _, known = self.publish()
        loop = f.root / "cyclic-target"
        loop.symlink_to(loop)
        with (
            patch.dict(os.environ, FERTILE_DATA_ROOT=str(loop)),
            patch.object(healthwatch, "services", side_effect=OSError),
            patch.object(BackupRemote, "_run", side_effect=AssertionError("network access")),
        ):
            status = f.success("status", "--cached")
            self.assert_historical(status, known)
            self.assertEqual(status["coverage_status"], "target_unavailable")
            checks, _ = healthwatch.observe(
                f.box,
                healthwatch.settings(f.box),
                healthwatch.Backup(f.box),
                SimpleNamespace(result={}),
                once=True,
            )
            self.assertEqual(checks["backup:age"]["state"], "failed")
            self.assertEqual(checks["backup:remote_coverage"]["state"], "failed")
            self.assertIn("disk:free", checks)
            self.assertNotIn(str(loop), json.dumps([status, checks]))

    def test_profile_changes_and_missing_tools_are_distinct_from_recovery_history(self):
        f = self.f
        _, known = self.publish()
        previous = f.secret_settings.read_bytes()
        other = f.generate_identity(f.root / "second-identity")
        f.secret_settings.write_text(f"AGE_RECIPIENT={other}\nDRIVE_ACCOUNT=\n")
        changed = self.cached()
        self.assert_historical(changed, known)
        self.assertEqual(changed["publication_status"], "profile_changed")
        self.assertIn("remote recipient binding differs", f.invoke("hourly")[0])
        self.assert_historical(f.success("status"), known)
        f.secret_settings.write_text("")
        missing = self.cached()
        self.assert_historical(missing, known)
        self.assertEqual(missing["publication_status"], "configuration_unavailable")
        f.secret_settings.write_bytes(previous)
        with patch.dict(os.environ, {"FERTILE_BACKUP_AGE": str(f.root / "missing-age")}):
            unavailable = self.cached()
            self.assertEqual(unavailable["current_recoverable_point"], known)
            self.assertEqual(unavailable["publication_status"], "tools_unavailable")
            self.assertTrue(unavailable["publication_alert"] and unavailable["alert"])
        config = f.config.read_bytes()
        f.config.write_bytes(config + b"description = isolated profile change\n")
        self.assert_historical(self.cached(), known)
        f.config.write_bytes(config)
        self.assertEqual(self.cached()["current_recoverable_point"], known)
        with patch.dict(os.environ, {"FERTILE_BACKUP_REMOTE": ""}):
            checks = self.scheduler.observe(self.config, self.now, False)
            self.assertTrue(all(item["state"] == "skipped" for item in checks.values()))

    def test_cached_hourly_ancestry_distinguishes_old_cache_and_missing_publication_record(self):
        f = self.f
        full, middle = self.publish()
        current = f.success("hourly")["point"]
        self.now = datetime.now(timezone.utc)
        state = json.loads(self.cache.read_bytes())
        self.assertEqual(state["coverage"].pop("hourly_parents"), [full, middle])
        backup.atomic_json(self.cache, state)
        old = self.cached()
        self.assert_historical(old, current)
        self.assertEqual(old["coverage_status"], "legacy")
        self.assertEqual(f.success("status")["current_recoverable_point"], current)

        journal = remote.journal_dir(f.box, f.transport())
        record = journal / (remote.point_key(middle) + ".json")
        saved = record.rename(f.root / "withheld.json")
        missing = self.cached()
        self.assert_historical(missing, current)
        self.assertEqual(missing["coverage_status"], "journal_unavailable")
        verified = f.success("status")
        self.assertTrue(verified["degraded"])
        self.assertEqual(verified["current_recoverable_point"], full)
        saved.rename(record)
        self.assertEqual(f.success("status")["current_recoverable_point"], current)
        self.assertFalse(self.cached()["alert"])

    def test_migration_to_a_new_recipient_keeps_the_old_key_and_archive_separate(self):
        f = self.f
        old = f.success("full")["point"]
        before = {p: p.read_bytes() for p in f.store.rglob("*") if p.is_file()}
        original = f.secret_settings.read_bytes()
        identity = f.root / "rotated-identity"
        recipient = f.generate_identity(identity)
        new_remote = f.root / "empty-remote"
        new_remote.mkdir()
        with patch.dict(os.environ, {"FERTILE_BACKUP_REMOTE": f"private:{new_remote}"}):
            f.secret_settings.write_text(f"AGE_RECIPIENT={recipient}\nDRIVE_ACCOUNT=\n")
            self.assertTrue(self.cached()["coverage_alert"])
            new = f.success("full")["point"]
            self.assertNotEqual(new, old)
            self.assertFalse(f.success("status")["alert"])
            target = f.root / "new-snapshot"
            error, _, _ = f.invoke_restore(new, "--snapshot-to", target)
            self.assertTrue(error)
            self.assertFalse(target.exists())
            f.success("restore", new, "--identity", identity, "--snapshot-to", target)
            self.assertEqual(backup.verify(target)["stamp"], new)
        f.secret_settings.write_bytes(original)
        self.assertEqual(before, {p: p.read_bytes() for p in f.store.rglob("*") if p.is_file()})
        self.assertEqual(f.success("status")["current_recoverable_point"], old)
        self.assertEqual(f.restore_snapshot(old, f.root / "old-snapshot")["point"], old)

    def test_transfer_stops_before_commit_if_configuration_changes_during_upload(self):
        f = self.f
        current = f.success("full")["point"]
        commits = f.transport().list_files(remote.COMMITS)
        upload = BackupRemote.upload_tree
        old = f.secret_settings.read_text()
        recipient = f.generate_identity(f.root / "other-identity")
        for key in ("target", "recipient", "historical"):

            def change(transport, source, destination):
                upload(transport, source, destination)
                if key == "target":
                    os.environ["FERTILE_WEB_DATABASE"] = "isolated_next"
                elif key == "historical":
                    os.environ["FERTILE_BACKUP_HISTORICAL_SOURCES"] = "binance"
                else:
                    f.secret_settings.write_text(f"AGE_RECIPIENT={recipient}\nDRIVE_ACCOUNT=\n")

            with (
                self.subTest(key=key),
                patch.dict(os.environ, {}),
                patch.object(BackupRemote, "upload_tree", change),
            ):
                self.assertIn("changed during transfer", f.invoke("full")[0])
            f.secret_settings.write_text(old)
            self.assertEqual(f.transport().list_files(remote.COMMITS), commits)
            self.assertEqual(f.success("status")["current_recoverable_point"], current)

    def authorize_retention(self, point):
        proof = self.f.read_inventory().points[point].reference()
        backup.atomic_json(
            remote.receipt_file(self.f.box),
            {
                "remote_id": remote.reference_id(self.f.remote_name),
                "restored_at": backup.utc_stamp(),
                "point": proof,
            },
        )

    def test_legacy_archive_is_recoverable_but_cannot_cover_or_anchor_the_current_target(self):
        f = self.f
        point = f.success("full", cut=(self.now - timedelta(days=10)).strftime(backup.STAMP))[
            "point"
        ]
        transport = f.transport()
        journal = remote.journal_dir(f.box, transport) / (remote.point_key(point) + ".json")
        record = json.loads(journal.read_bytes())
        # Older software must reject new commits before unscoped retention.
        manifest = json.loads(record["manifest"])
        self.assertEqual(manifest["format"], 3)
        legacy = dict(manifest, format=2)
        self.assertIsNone(remote.Point.read(json.dumps(legacy).encode()).instance_id)
        manifest.pop("instance_id")
        with self.assertRaisesRegex(remote.RecoveryError, "target identifier"):
            remote.Point.read(json.dumps(manifest).encode())
        # Re-seal this fixture in the original format with no target identifier.
        manifest["format"] = 2
        plain, sealed = f.root / "manifest", f.root / "commit.age"
        plain.write_text(json.dumps(manifest))
        transport.cipher.encrypt(plain, sealed)
        shutil.copyfile(sealed, f.store / remote.commit_path(point))
        backup.atomic_json(
            journal, {"manifest": plain.read_text(), "commit": remote.file_info(sealed)}
        )
        state = json.loads(self.cache.read_bytes())
        self.assertNotEqual(state["remote_id"], remote.reference_id(f.remote_name))
        self.assertEqual(state["remote_id"], remote.status_id(f.remote_name))
        state["remote_id"] = remote.reference_id(f.remote_name)
        state.pop("profile")
        state.pop("coverage")
        backup.atomic_json(self.cache, state)
        self.assertEqual(self.cached()["coverage_status"], "legacy")
        self.assert_historical(f.success("status"), point)
        self.assertEqual(
            json.loads(self.cache.read_bytes())["remote_id"], remote.status_id(f.remote_name)
        )
        self.assertIn("verified full recovery point", f.invoke("hourly")[0])
        self.authorize_retention(point)
        self.assertIn("current target", f.invoke("prune")[0])
        current = f.success("full")["point"]
        self.authorize_retention(current)
        with patch.dict(os.environ, {"FERTILE_BACKUP_DAYS": "1", "FERTILE_BACKUP_WEEKS": "0"}):
            self.assertEqual(f.success("prune"), {"pruned": 0, "retained": 2})
        self.assertEqual(f.restore_snapshot(point, f.root / "legacy")["point"], point)

    def test_retention_stops_before_the_next_destructive_step_after_reconfiguration(self):
        f = self.f
        points = [
            f.success("full", cut=(self.now - timedelta(days=day)).strftime(backup.STAMP))["point"]
            for day in (11, 9, 1)
        ]
        self.authorize_retention(points[-1])
        prior = f.secret_settings.read_bytes()
        new_key = f.generate_identity(f.root / "alternate-identity")
        journal = remote.journal_dir(f.box, f.transport())
        evidence = {
            path: path.read_bytes()
            for root in (journal, f.store)
            for path in root.rglob("*")
            if path.is_file()
        }
        for boundary in ("database", "recipient", "days", "weeks", "copy", "purge", "journal"):
            calls = []

            def remove(_remote, _key):
                calls.append("delete")
                if boundary in ("purge", "journal") and len(calls) == 1:
                    return
                if boundary == "database":
                    os.environ["PGDATABASE"] = "isolated_next"
                elif boundary == "recipient":
                    f.secret_settings.write_text(f"AGE_RECIPIENT={new_key}\nDRIVE_ACCOUNT=\n")
                elif boundary == "copy":
                    os.environ["FERTILE_BACKUP_JOURNAL_COPY"] = str(f.root / "replica")
                elif boundary != "journal":
                    os.environ[
                        "FERTILE_BACKUP_WEEKS" if boundary == "weeks" else "FERTILE_BACKUP_DAYS"
                    ] = "100"

            def purge(_remote, _key):
                calls.append("purge")
                os.environ["FERTILE_BACKUP_DAYS"] = "100"

            with (
                self.subTest(boundary=boundary),
                patch.dict(os.environ, FERTILE_BACKUP_DAYS="1", FERTILE_BACKUP_WEEKS="0"),
                patch.object(BackupRemote, "delete", remove),
                patch.object(BackupRemote, "purge", purge),
            ):
                try:
                    self.assertIn("changed", f.invoke("prune")[0])
                finally:
                    f.secret_settings.write_bytes(prior)
                expected = ["delete"] * (2 if boundary in ("purge", "journal") else 1)
                if boundary == "journal":
                    expected.append("purge")
                self.assertEqual(calls, expected)
                self.assertEqual({path: path.read_bytes() for path in evidence}, evidence)

    def test_prune_and_independent_copy_are_scoped_to_the_active_target(self):
        f = self.f
        full = f.success("full", cut=(self.now - timedelta(days=8)).strftime(backup.STAMP))["point"]
        old = f.success("hourly", cut=(self.now - timedelta(days=7)).strftime(backup.STAMP))[
            "point"
        ]
        original = remote.journal_dir(f.box, f.transport())
        replica = f.root / "replica"
        replica.mkdir(mode=0o700)
        shutil.copytree(original, replica / original.name)
        with (
            patch.dict(os.environ, {"FERTILE_BACKUP_JOURNAL_COPY": str(replica)}),
            patch.object(remote, "separate_filesystem", return_value=True),
        ):
            self.assertEqual(f.success("status")["last_disaster_recoverable_point"], old)
            self.assertEqual(self.cached()["last_disaster_recoverable_point"], old)
            with patch.dict(os.environ, FERTILE_BACKUP_HISTORICAL_SOURCES="binance"):
                self.assertIsNone(self.cached()["last_disaster_recoverable_point"])
            self.assertEqual(self.cached()["last_disaster_recoverable_point"], old)
            with patch.dict(
                os.environ,
                {
                    "FERTILE_WEB_DATABASE": "isolated_next",
                    "FERTILE_BACKUP_DAYS": "1",
                    "FERTILE_BACKUP_WEEKS": "0",
                },
            ):
                self.assertIsNone(self.cached()["last_disaster_recoverable_point"])
                self.assertIsNone(f.success("status")["last_disaster_recoverable_point"])
                retired = f.success(
                    "full", cut=(self.now - timedelta(days=3)).strftime(backup.STAMP)
                )["point"]
                fresh = f.success("full")["point"]
                self.authorize_retention(fresh)
                self.assertIn("independent publication record", f.invoke("prune")[0])
                shutil.copytree(original, replica / original.name, dirs_exist_ok=True)
                self.assertEqual(f.success("status")["last_disaster_recoverable_point"], fresh)
                self.assertEqual(f.success("prune"), {"pruned": 1, "retained": 3})
                found = f.read_inventory()
                self.assertNotIn(retired, found.points)
                self.assertEqual(set(found.points), {full, old, fresh})
        self.assertEqual(f.restore_snapshot(old, f.root / "prior")["point"], old)

    @unittest.skipUnless(
        fixtures.TEST_POSTGRES, "Set FERTILE_TEST_POSTGRES=1 for a private PG17 cluster"
    )
    def test_two_real_databases_never_share_an_hourly_base(self):
        f = self.f
        socket_dir, pg = f.root / "socket", f.root / "pg"
        socket_dir.mkdir()

        def command(*args):
            return subprocess.check_output(args, text=True, stderr=subprocess.STDOUT)

        command("initdb", "-D", pg, "--no-locale", "--auth=trust")
        command(
            "pg_ctl",
            "-D",
            pg,
            "-w",
            "-l",
            f.root / "postgres.log",
            "start",
            "-o",
            f"-c listen_addresses='' -c unix_socket_directories='{socket_dir}'",
        )
        self.addCleanup(command, "pg_ctl", "-D", pg, "-w", "stop", "-m", "immediate")
        os.environ.update(PGHOST=str(socket_dir), PGDATABASE="isolated_first")
        for db, value in (("isolated_first", 12), ("isolated_next", 23)):
            command("createdb", "--maintenance-db=postgres", db)
            command(
                "psql",
                "-Xq",
                "--dbname",
                db,
                "-c",
                f"CREATE TABLE fixture(n integer); INSERT INTO fixture VALUES ({value})",
            )
        old = f.success("full", real_pg=True)["point"]
        os.environ["PGDATABASE"] = "isolated_next"
        self.assert_historical(self.cached(), old)
        self.assert_historical(f.success("status"), old)
        self.assertIn("verified full recovery point", f.invoke("hourly", real_pg=True)[0])
        base = f.success("full", real_pg=True)["point"]
        hour = f.success("hourly", real_pg=True)["point"]
        self.assertEqual([p.id for p in f.read_inventory().chain(hour)], [base, hour])
        for selected, database, expected in (
            (old, "restored_first", "12"),
            (hour, "restored_next", "23"),
        ):
            error, _, _ = f.invoke_restore(
                selected,
                "--target-data-root",
                f.root / database,
                "--target-database",
                database,
                real_pg=True,
            )
            self.assertIsNone(error)
            self.assertEqual(
                command(
                    "psql", "-XAt", "--dbname", database, "-c", "SELECT n FROM fixture"
                ).strip(),
                expected,
            )


if __name__ == "__main__":
    unittest.main(verbosity=2)
