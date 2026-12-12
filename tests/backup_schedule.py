"""Check the backup schedule and deployment command without starting services."""

from datetime import datetime, timedelta, timezone
import json
import os
from pathlib import Path
import shlex
import sys
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import Mock, patch

import yaml

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "scripts"))
import backup
import backup_remote
import healthwatch


class BackupManifest(unittest.TestCase):
    def test_offsite_restore_example_parses_with_explicit_targets(self):
        manifest = yaml.safe_load((ROOT / "deploy/service.yaml").read_text(encoding="utf-8"))
        command = shlex.split(manifest["backups"]["offsite"]["restore"])
        self.assertEqual(command[:3], ["python3", "scripts/backup_remote.py", "restore"])
        values = {
            "<point>": "latest",
            "<temporary-file>": "/tmp/fixture-identity",
            "<empty-data-root>": "/tmp/fixture-empty-data",
            "<empty-database>": "fixture_empty_db",
        }
        with patch.object(sys, "argv", [values.get(token, token) for token in command[1:]]):
            args = backup_remote.parse_args()
        self.assertEqual(args.action, "restore")
        self.assertEqual(args.point, "latest")
        self.assertEqual(args.identity, Path(values["<temporary-file>"]))
        self.assertEqual(args.target_data_root, Path(values["<empty-data-root>"]))
        self.assertEqual(args.target_database, values["<empty-database>"])
        self.assertIsNone(args.snapshot_to)


class LocalSchedule(unittest.TestCase):
    def test_recovery_other_instance_and_future_points_do_not_displace_the_daily_backup(self):
        with TemporaryDirectory() as tmp, patch.dict(os.environ, {"FERTILE_ROOT": tmp}, clear=True):
            root = Path(tmp)
            for name in ("run", "logs/healthwatch", "data"):
                (root / name).mkdir(parents=True)
            now = datetime(2026, 1, 2, 5, tzinfo=timezone.utc)
            box = backup.Box()
            due = now - timedelta(hours=1)

            def take(box, instant, recovery=False):
                def dump(*args):
                    args[-1].write_bytes(b"mock dump")
                with (patch.object(backup, "utc_stamp", return_value=instant.strftime(backup.STAMP)),
                      patch.object(box, "exists", return_value=not recovery),
                      patch.object(box, "command", side_effect=dump)):
                    return backup.backup(box, recovery=recovery)

            precise = take(box, due - timedelta(days=1))
            target = backup.Box(restoring=True)
            target.select_targets(root / "rollback", "empty_web", None)
            empty = take(target, due, recovery=True)
            self.assertFalse(backup.verify(empty)["has_database"])
            with patch.dict(os.environ, {"PGDATABASE": "other_db"}):
                other = take(backup.Box(), due + timedelta(minutes=1))
            future = take(box, datetime(2999, 1, 1, tzinfo=timezone.utc))
            latest = healthwatch.latest_backup(root, now)
            self.assertEqual(latest, due - timedelta(days=1))
            with patch.object(healthwatch.subprocess, "Popen") as launch:
                healthwatch.Backup(root).schedule({"backup_at_utc": "03:00"}, now, latest, False)
                launch.assert_called_once()
            today = take(box, due + timedelta(minutes=5))
            second = take(target, due + timedelta(minutes=6), recovery=True)
            backup.prune(box, set())
            self.assertFalse(empty.exists())
            self.assertTrue(all(path.exists() for path in (precise, today, other, future, second)))
            self.assertEqual(healthwatch.latest_backup(root, now), due + timedelta(minutes=5))
            self.assertEqual(healthwatch.latest_backup(root, now - timedelta(days=2)), None)


class RemoteSchedule(unittest.TestCase):
    def setUp(self):
        temp = TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        for directory in ("config", "run", "logs/healthwatch"):
            (self.root / directory).mkdir(parents=True)
        self.name = "fixture:backup"
        self.config = self.root / "config/backup.conf"
        self.config.write_text(f"FERTILE_BACKUP_REMOTE={self.name}\n")
        self.instant = datetime(2026, 11, 27, 3, 0, tzinfo=timezone.utc)
        self.settings = {"backup_at_utc": "03:00"}
        self.scheduler = healthwatch.RemoteBackup(self.root)
        self.children = []
        env = patch.dict(os.environ, {"FERTILE_ROOT": "/tmp/unrelated-fixture"}, clear=True)
        env.start()
        self.addCleanup(env.stop)
        launch = patch.object(healthwatch.subprocess, "Popen", side_effect=self.child)
        self.launch = launch.start()
        self.addCleanup(launch.stop)

    def child(self, *_args, **_kwargs):
        child = Mock()
        child.poll.return_value = None
        self.children.append(child)
        return child

    def set_state(self, **keys):
        state = {"remote_id": backup_remote.reference_id(self.name)}
        for key, value in keys.items():
            state[key] = value.strftime(backup_remote.STAMP) if isinstance(value, datetime) else value
        backup_remote.state_path(self.root).write_text(json.dumps(state))

    def observe(self, instant=None, *, once=False):
        return self.scheduler.observe(self.settings, instant or self.instant, once)

    def commands(self):
        return [call.args[0][-1] for call in self.launch.call_args_list]

    def test_missing_external_target_fails_both_schedulers_before_starting_a_child(self):
        conf = dict(self.settings, disk_path=self.root, timeout_seconds=1, public_origin=None,
                    disk_min_free_bytes=1, backup_max_age_seconds=3600)
        with (patch.dict(os.environ, {"FERTILE_BACKUP_WEB_ENV": "web-database.env"}),
              patch.object(healthwatch, "services", side_effect=OSError)):
            checks, _ = healthwatch.observe(self.root, conf, healthwatch.Backup(self.root), Mock(), False)
        self.launch.assert_not_called()
        for key in ("backup:age", "backup:schedule", "backup:remote_full", "backup:remote_hourly"):
            self.assertEqual(checks[key]["state"], "failed")
            self.assertIn("PostgreSQL", checks[key]["detail"])

    def test_hourly_does_not_wait_for_running_full(self):
        before_full = self.instant - timedelta(hours=1)
        self.set_state(full=before_full, hourly=self.instant - timedelta(minutes=1), last_point=before_full)
        checks = self.observe(self.instant - timedelta(seconds=1))
        self.assertEqual(checks["backup:remote_full"]["state"], "ok")
        self.launch.assert_not_called()

        self.observe()
        self.assertEqual(self.commands(), ["full", "hourly"])
        self.assertEqual(self.launch.call_args.kwargs["env"]["FERTILE_ROOT"], str(self.root))
        self.assertEqual(self.launch.call_args.args[0][1], healthwatch.SCRIPTS / "backup_remote.py")
        checks = self.observe(self.instant + timedelta(minutes=1))
        self.assertEqual(checks["backup:remote_full"]["detail"], "encrypted backup running")
        self.assertEqual(checks["backup:remote_hourly"]["detail"], "encrypted backup running")
        self.assertEqual(self.commands(), ["full", "hourly"])

    def test_remote_retry_recovers_after_clock_is_corrected_backwards(self):
        self.observe(self.instant + timedelta(days=2))
        self.assertEqual(self.commands(), ["full", "hourly"])
        self.scheduler = healthwatch.RemoteBackup(self.root)
        self.observe()
        self.assertEqual(self.commands(), ["full", "hourly", "full", "hourly"])
        self.scheduler = healthwatch.RemoteBackup(self.root)
        self.observe(self.instant + timedelta(seconds=1))
        self.assertEqual(self.commands(), ["full", "hourly", "full", "hourly"])

    def test_retry_cooldown_is_durable_and_per_job(self):
        self.observe()
        self.set_state(hourly=self.instant, last_point=self.instant)
        self.children[0].poll.return_value = 1
        self.children[1].poll.return_value = 0
        self.assertEqual(self.observe(self.instant + timedelta(minutes=1))["backup:remote_full"]["state"], "failed")
        self.scheduler = healthwatch.RemoteBackup(self.root)
        checks = self.observe(self.instant + timedelta(minutes=14))
        self.assertEqual(checks["backup:remote_full"]["state"], "failed")
        self.assertEqual(checks["backup:remote_hourly"]["state"], "ok")
        self.assertEqual(self.commands(), ["full", "hourly"])
        self.observe(self.instant + timedelta(minutes=15))
        self.assertEqual(self.commands(), ["full", "hourly", "full"])

    def test_missed_hour_catches_up_and_old_full_counts_for_its_own_day(self):
        last_full = self.instant - timedelta(days=1)
        self.set_state(full=last_full, hourly=last_full, last_point=last_full)
        self.observe(self.instant - timedelta(minutes=10))
        self.assertEqual(self.commands(), ["hourly"])
        self.children[0].poll.return_value = 0
        self.set_state(full=last_full, hourly=self.instant - timedelta(minutes=10), last_point=self.instant - timedelta(minutes=10))
        self.observe(self.instant)
        self.assertEqual(self.commands(), ["hourly", "full", "hourly"])

    def test_rpo_bound_and_degradation_use_cached_recoverable_point(self):
        first = self.observe(once=True)["backup:remote_age"]
        self.assertTrue(first["alert"])
        self.assertIsNone(first["last_recoverable_at"])
        previous = self.instant - timedelta(hours=1)
        self.set_state(full=previous, last_point=previous)
        fresh = self.observe(once=True)["backup:remote_age"]
        self.assertEqual(fresh["state"], "ok")
        self.assertEqual(fresh["age_seconds"], 3600)
        self.assertEqual(fresh["last_recoverable_at"], "2026-11-27T02:00:00Z")
        stale = self.observe(self.instant + timedelta(seconds=1), once=True)["backup:remote_age"]
        self.assertEqual(stale["state"], "failed")
        self.assertEqual(stale["age_seconds"], 3601)
        self.set_state(full=self.instant, last_point=self.instant, degraded=True)
        degraded = self.observe(once=True)["backup:remote_age"]
        self.assertTrue(degraded["alert"])
        self.assertTrue(degraded["degraded"])
        self.launch.assert_not_called()

    def test_confirmed_remote_loss_reschedules_todays_full(self):
        self.set_state(full=self.instant, hourly=self.instant, last_point=self.instant)
        self.observe()
        self.launch.assert_not_called()

        found = backup_remote.Inventory({}, set(), set())
        before = backup_remote.read_state(self.root, self.name)
        backup_remote.record_observation(self.root, self.name, found, {}, before)
        checks = self.observe(self.instant + timedelta(minutes=1))
        self.assertIsNone(checks["backup:remote_age"]["last_recoverable_at"])
        self.assertTrue(checks["backup:remote_age"]["alert"])
        self.assertEqual(self.commands(), ["full", "hourly"])

    def test_disaster_age_uses_the_independent_watermark(self):
        self.set_state(full=self.instant, hourly=self.instant, last_point=self.instant)
        checks = self.observe()
        self.assertEqual(checks["backup:remote_age"]["state"], "ok")
        self.assertEqual(checks["backup:disaster_age"]["state"], "failed")
        self.assertIsNone(checks["backup:disaster_age"]["last_disaster_recoverable_point"])

        outdated = self.instant - timedelta(hours=2)
        for point, alert in ((outdated, True), (self.instant, False)):
            with self.subTest(point=point):
                point_id = point.strftime(backup_remote.STAMP)
                disaster_fields = {
                    "last_disaster_recoverable_at": backup_remote.iso_point(point_id),
                    "last_disaster_recoverable_point": point_id,
                    "disaster_age_seconds": int((self.instant - point).total_seconds()),
                    "disaster_alert": alert,
                    "disaster_verified_at": "2026-11-27T03:00:00Z",
                }
                with patch.object(healthwatch, "disaster_status_fields", return_value=disaster_fields) as verified:
                    checks = self.observe()
                verified.assert_called_once_with(
                    self.root, self.name, {"FERTILE_BACKUP_REMOTE": self.name}, self.instant,
                )
                self.assertEqual(checks["backup:remote_age"]["state"], "ok")
                self.assertEqual(checks["backup:disaster_age"]["last_disaster_recoverable_point"], point_id)
                self.assertEqual(checks["backup:disaster_age"]["state"], "failed" if alert else "ok")
        self.launch.assert_not_called()

    def test_disaster_status_read_error_does_not_block_backup_schedule(self):
        with patch.object(healthwatch, "disaster_status_fields", side_effect=OSError("replica unavailable")):
            checks = self.observe()
        self.assertEqual(checks["backup:disaster_age"]["state"], "failed")
        self.assertEqual(checks["backup:disaster_age"]["detail"], "whole-disk recovery status unavailable")
        self.assertEqual(self.commands(), ["full", "hourly"])

    def test_disabled_or_one_shot_does_not_launch_uploads(self):
        checks = self.observe(once=True)
        self.assertEqual(checks["backup:remote_full"]["state"], "skipped")
        self.assertEqual(checks["backup:remote_hourly"]["state"], "skipped")
        self.settings["backup_at_utc"] = None
        checks = self.observe()
        self.assertEqual(checks["backup:remote_full"]["state"], "skipped")
        self.assertEqual(checks["backup:remote_hourly"]["state"], "skipped")
        self.config.write_text("FERTILE_BACKUP_REMOTE=\n")
        checks = self.observe()
        self.assertEqual(checks["backup:remote_age"]["state"], "skipped")
        self.assertEqual(checks["backup:disaster_age"]["state"], "skipped")
        self.launch.assert_not_called()


if __name__ == "__main__":
    unittest.main(verbosity=2)
