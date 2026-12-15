"""Exercise scheduled backup process trees against a private Linux fixture."""

import ctypes
from datetime import datetime, timedelta, timezone
import fcntl
import json
import os
from pathlib import Path
import signal
import subprocess
import sys
from tempfile import TemporaryDirectory
import time
import unittest
from unittest.mock import patch

import backup_remote_test as fixtures
import backup
import backup_job
import backup_remote as remote
import healthwatch as watch

SCRIPTS = Path(__file__).resolve().parents[1] / "scripts"

UTC = timezone.utc

# A synthetic pg_dump can finish, block until explicitly released, or leave an
# uncooperative child outside the worker's process group. Never contact a server.
DUMP = r"""#!/usr/bin/env python3
import json, os, signal, subprocess, sys, time
from pathlib import Path
root = Path(__file__).resolve().parents[1]
mode = (root / "mode").read_text()
assert "FERTILE_HEALTHWATCH_BACKUP_JOB" not in os.environ
target = Path(sys.argv[sys.argv.index("--file") + 1])
target.write_bytes(b"synthetic dump")
if mode == "finish":
    sys.exit(0)
if mode == "fail":
    sys.exit(2)
worker = os.getppid()
guardian = int(Path(f"/proc/{worker}/stat").read_bytes().rpartition(b") ")[2].split()[1])
pids = [guardian, worker, os.getpid()]
if mode == "stubborn":
    signal.signal(signal.SIGTERM, signal.SIG_IGN)
    helper = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(90)"], start_new_session=True)
    pids.append(helper.pid)
with (root / "workers").open("a") as out:
    print(json.dumps(pids), file=out)
while not (root / "release").exists():
    time.sleep(0.02)
"""

SAMPLER = r"""
import os, sys
from pathlib import Path
sys.path.insert(0,sys.argv[1])
import healthwatch as watch
def unavailable():
    raise OSError
watch.services = unavailable
root = Path(os.environ["FERTILE_ROOT"])
config = watch.settings(root)
config.update(backup_at_utc="00:00", interval_seconds=30, backup_timeout_seconds=60)
watch.run(root, config)
"""


@unittest.skipUnless(sys.platform == "linux", "scheduled backups use Linux process supervision")
class Jobs(unittest.TestCase):
    def setUp(self):
        temporary = TemporaryDirectory(prefix="fertile-jobs-", dir="/tmp")
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)
        for name in ("run", "logs/healthwatch", "config", "tools", "data/replay/catalog"):
            (self.root / name).mkdir(parents=True)
        for name, body in (("psql", "#!/bin/sh\ncat >/dev/null\necho t\n"), ("pg_dump", DUMP)):
            path = self.root / "tools" / name
            path.write_text(body)
            path.chmod(0o700)
        self.mode = self.root / "mode"
        self.mode.write_text("hold")
        self.workers = self.root / "workers"
        self.env = dict(
            FERTILE_ROOT=str(self.root),
            FERTILE_MARKET_SOURCE="replay",
            PATH=str(self.root / "tools") + os.pathsep + os.environ["PATH"],
        )
        context = patch.dict(os.environ, self.env, clear=True)
        context.start()
        self.addCleanup(context.stop)
        self.config = watch.settings(self.root)
        self.config.update(backup_at_utc="00:00", backup_timeout_seconds=10)
        self.when = datetime.now(UTC)
        self.jobs = self.backup()

    def backup(self):
        jobs = watch.Backup(self.root)
        self.addCleanup(jobs.close)
        return jobs

    def wait_until(self, condition, timeout=6):
        end = time.monotonic() + timeout
        while not condition():
            if time.monotonic() >= end:
                log = self.root / "logs/healthwatch/backup.log"
                self.fail(log.read_text() if log.exists() else "timeout waiting for fixture")
            time.sleep(0.025)

    def pids(self):
        self.wait_until(lambda: self.workers.exists() and self.workers.read_text().endswith("\n"))
        return json.loads(self.workers.read_text().splitlines()[0])

    def assert_gone(self, pids):
        for pid in pids:
            self.assertFalse(Path(f"/proc/{pid}").exists(), f"unreaped PID {pid}")

    def schedule(self, when=None, *, jobs=None, latest=None):
        return (jobs or self.jobs).schedule(self.config, when or self.when, latest, False)

    def test_job_settings_require_positive_integers_and_distinct_defaults(self):
        defaults = watch.settings(self.root)
        self.assertEqual(len(watch.JOB_TIMEOUTS), 3)
        overlay = self.root / "health.yaml"
        for key, seconds in watch.JOB_TIMEOUTS.values():
            self.assertEqual(defaults[key], seconds)
            for bad in ("false", "0", "-1", "0.5"):
                overlay.write_text(f"{key}: {bad}\n")
                with patch.dict(os.environ, FERTILE_HEALTH_CONFIG=str(overlay)):
                    with self.assertRaisesRegex(ValueError, key):
                        watch.settings(self.root)
        self.assertFalse(self.workers.exists())

    def test_stubborn_dump_and_detached_descendant_are_reaped_before_retry(self):
        self.mode.write_text("finish")
        stamp = (self.when - timedelta(days=1)).strftime(backup.STAMP)
        with patch.object(backup, "utc_stamp", return_value=stamp):
            previous = backup.backup(backup.Box())
        before = backup.verify(previous)
        self.mode.write_text("stubborn")
        self.config["backup_timeout_seconds"] = 2
        self.assertEqual(self.schedule()["state"], "ok")
        pids = self.pids()
        guardian = self.jobs.local.child
        self.assertEqual(guardian.pid, pids[0])
        self.assertEqual(len(pids), 4)
        self.wait_until(lambda: time.monotonic() >= self.jobs.local.deadline)
        pending = self.schedule()
        self.assertEqual(pending["state"], "failed")
        self.assertIn("timed out", pending["detail"])
        self.assertIs(self.jobs.local.child, guardian)
        self.assertEqual(guardian.wait(timeout=7), backup_job.TIMEOUT)
        self.assert_gone(pids)
        self.assertEqual(backup.verify(previous), before)
        self.assertEqual(list(backup.snapshots(previous.parent)), [previous])
        self.assertEqual(len(self.workers.read_text().splitlines()), 1)
        stopped = self.when + timedelta(hours=2)
        self.assertIn("timed out", self.schedule(stopped)["detail"])
        self.mode.write_text("finish")
        restarted = self.backup()
        waiting = self.schedule(stopped + timedelta(seconds=899), jobs=restarted)
        self.assertEqual(waiting["state"], "failed")
        self.assertIsNone(restarted.local.child)
        self.assertEqual(
            self.schedule(stopped + timedelta(seconds=900), jobs=restarted)["state"], "ok"
        )
        self.assertEqual(restarted.local.child.wait(timeout=5), 0)
        current = next(backup.snapshots(previous.parent))
        self.assertNotEqual(current, previous)
        self.assertEqual(backup.verify(current)["stamp"], current.name)
        self.assertEqual(backup.verify(previous), before)

    def test_wall_clock_jump_and_sampler_restart_never_duplicate_a_live_writer(self):
        self.schedule()
        pids = self.pids()
        later = self.when + timedelta(days=2)
        self.assertEqual(self.schedule(later)["detail"], "backup running")
        self.assertEqual(self.schedule(self.when - timedelta(days=2))["detail"], "backup running")
        other = self.backup()
        self.schedule(later, jobs=other)
        self.assertEqual(other.local.child.wait(timeout=5), backup_job.INTERRUPTED)
        self.assertEqual(self.schedule(later, jobs=other)["state"], "failed")
        self.assertEqual(len(self.workers.read_text().splitlines()), 1)
        (self.root / "release").touch()
        self.assertEqual(self.jobs.local.child.wait(timeout=6), 0)
        self.assert_gone(pids)
        latest = watch.latest_backup(self.root)
        self.assertIsNotNone(latest)
        self.assertEqual(self.schedule(datetime.now(UTC), latest=latest)["state"], "ok")
        self.assertIsNone(self.jobs.local.child)

    def test_timeout_independent_of_sampling_and_completed_point_stops_duplicate(self):
        self.config["backup_timeout_seconds"] = 2
        self.schedule()
        pids = self.pids()
        self.assertEqual(self.jobs.local.child.wait(timeout=6), backup_job.TIMEOUT)
        self.assert_gone(pids)
        # A completed point can become visible while a post-publish step hangs.
        self.assertEqual(self.schedule(latest=self.when)["state"], "failed")
        self.assertEqual(self.schedule(latest=self.when)["state"], "ok")
        self.assertIsNone(self.jobs.local.child)

    def test_worker_loss_reaps_its_helper_and_failed_exit_is_visible_even_with_a_point(self):
        self.schedule()
        pids = self.pids()
        os.kill(pids[1], signal.SIGKILL)
        self.assertEqual(self.jobs.local.child.wait(timeout=6), backup_job.INTERRUPTED)
        self.assert_gone(pids)
        self.assertIn("interrupted", self.schedule()["detail"])
        self.mode.write_text("fail")
        retry = self.when + timedelta(minutes=15)
        self.schedule(retry)
        self.assertNotEqual(self.jobs.local.child.wait(timeout=6), 0)
        self.assertIn("exited", self.schedule(retry, latest=retry)["detail"])
        self.assertEqual(self.schedule(retry, latest=retry)["state"], "ok")
        self.assertIsNone(self.jobs.local.child)

    def test_remote_jobs_have_independent_budgets_and_are_closed_together(self):
        secrets = self.root / "secrets"
        secrets.mkdir(mode=0o700)
        for name, text in (
            ("backup.env", "AGE_RECIPIENT=age1" + "q" * 58 + "\nDRIVE_ACCOUNT=\n"),
            ("backup-rclone.conf", "[fixture]\ntype = local\n"),
        ):
            path = secrets / name
            path.write_text(text)
            path.chmod(0o600)
        tool = self.root / "tools/rclone"
        tool.write_text(r"""#!/usr/bin/env python3
from pathlib import Path
import os,time
worker = os.getppid()
kind = Path(f"/proc/{worker}/cmdline").read_bytes().strip(b"\0").split(b"\0")[-1].decode()
assert kind in ("full","hourly")
(Path(__file__).resolve().parents[1] / "run" / kind).write_text(str(os.getpid()))
time.sleep(90)
""")
        tool.chmod(0o700)
        settings = self.root / "config/backup.conf"
        settings.write_text(
            f"FERTILE_BACKUP_REMOTE=fixture:{self.root / 'encrypted'}\n"
            f"FERTILE_BACKUP_RCLONE={tool}\nFERTILE_BACKUP_AGE={tool}\n"
        )
        self.config.update(
            backup_remote_full_timeout_seconds=20, backup_remote_hourly_timeout_seconds=2
        )
        checks = self.jobs.remote.observe(self.config, self.when, False)
        full, hourly = (self.jobs.remote.jobs[key].child for key in ("full", "hourly"))
        for kind in ("full", "hourly"):
            self.assertEqual(checks["backup:remote_" + kind]["state"], "ok")
        helpers = [self.root / "run" / kind for kind in ("full", "hourly")]
        self.wait_until(lambda: all(path.exists() and path.read_text() for path in helpers))
        self.assertEqual(hourly.wait(timeout=6), backup_job.TIMEOUT)
        self.assertIsNone(full.poll())
        checks = self.jobs.remote.observe(self.config, self.when, False)
        self.assertIn("timed out", checks["backup:remote_hourly"]["detail"])
        self.assertEqual(checks["backup:remote_full"]["detail"], "encrypted backup running")
        self.assertIsNone(self.jobs.remote.jobs["hourly"].child)
        settings.write_text("FERTILE_BACKUP_REMOTE=\n")
        self.jobs.close()
        self.assertEqual(full.returncode, backup_job.INTERRUPTED)
        self.assert_gone([full.pid, hourly.pid, *(int(path.read_text()) for path in helpers)])

    @unittest.skipUnless(
        fixtures.RCLONE and fixtures.AGE and fixtures.AGE_KEYGEN, "Install age and rclone"
    )
    def test_hung_encrypted_commit_preserves_old_point_and_retry_succeeds(self):
        f = fixtures.EncryptedRecovery()
        self.addCleanup(f.doCleanups)
        f.setUp()
        (f.box / "logs/healthwatch").mkdir(parents=True)
        settings = watch.settings(f.box)
        settings.update(
            backup_at_utc="00:00",
            backup_remote_hourly_timeout_seconds=12,
            backup_remote_full_timeout_seconds=12,
        )
        marker, wrapper = f.root / "commit", f.root / "transport"
        wrapper.write_text(f"""#!/usr/bin/env python3
from pathlib import Path
import os,subprocess,sys,time
marker = Path({str(marker)!r})
if sys.argv[1] == "copyto" and "/index/" in sys.argv[-1] and not marker.exists():
    if marker.with_suffix(".ack").exists():
        subprocess.run([{str(fixtures.RCLONE)!r}, *sys.argv[1:]], check=True)
    marker.write_text(str(os.getpid()))
    time.sleep(90)
os.execv({str(fixtures.RCLONE)!r}, [{str(fixtures.RCLONE)!r}, *sys.argv[1:]])
""")
        wrapper.chmod(0o700)
        old = f.success("full", cut=(self.when - timedelta(days=1)).strftime(backup.STAMP))["point"]
        commits = {path: path.read_bytes() for path in (f.store / remote.COMMITS).iterdir()}
        self.mode.write_text("finish")
        os.environ.update(PATH=self.env["PATH"], FERTILE_BACKUP_RCLONE=str(wrapper))
        jobs = watch.Backup(f.box)
        self.addCleanup(jobs.close)
        hourly = jobs.remote.jobs["hourly"]
        hourly.schedule(settings, self.when, self.when, None)
        self.wait_until(lambda: marker.exists() and marker.read_text(), timeout=13)
        self.assertEqual(hourly.child.wait(timeout=15), backup_job.TIMEOUT)
        self.assert_gone([int(marker.read_text())])
        self.assertEqual(hourly.poll(self.when)["state"], "failed")
        self.assertEqual(
            commits, {path: path.read_bytes() for path in (f.store / remote.COMMITS).iterdir()}
        )
        self.assertEqual(f.success("status", "--cached")["current_recoverable_point"], old)
        self.assertEqual(f.success("status")["current_recoverable_point"], old)
        self.assertEqual(f.restore_snapshot(old, f.root / "restored")["point"], old)
        hourly.schedule(settings, self.when + timedelta(minutes=15), self.when, None)
        self.assertEqual(hourly.child.wait(timeout=20), 0)
        latest = f.success("status")["current_recoverable_point"]
        self.assertGreater(latest, old)
        self.assertEqual([point.id for point in f.read_inventory().chain(latest)], [old, latest])

        # The commit reached storage but the caller never got its acknowledgement.
        marker.unlink()
        marker.with_suffix(".ack").touch()
        full = jobs.remote.jobs["full"]
        full.schedule(settings, self.when, self.when, None)
        self.wait_until(lambda: marker.exists() and marker.read_text(), timeout=13)
        self.assertEqual(full.child.wait(timeout=15), backup_job.TIMEOUT)
        self.assert_gone([int(marker.read_text())])
        self.assertEqual(f.success("status", "--cached")["current_recoverable_point"], latest)
        recovered = f.success("status")["current_recoverable_point"]
        self.assertGreater(recovered, latest)
        self.assertEqual(f.restore_snapshot(recovered, f.root / "received")["point"], recovered)

    @unittest.skipUnless(
        fixtures.TEST_POSTGRES, "Set FERTILE_TEST_POSTGRES=1 for private PostgreSQL"
    )
    def test_real_pg_dump_blocked_by_table_lock_exits_and_retries_without_losing_a_point(self):
        pg, socket = self.root / "pg", self.root / "socket"
        socket.mkdir()
        os.environ.update(
            PATH=self.env["PATH"].split(os.pathsep, 1)[1],
            PGHOST=str(socket),
            PGUSER="drill",
            PGDATABASE="isolated",
        )

        def run(*args):
            return subprocess.check_output(
                args, stderr=subprocess.STDOUT, text=True, timeout=30
            ).strip()

        def sql(query, database="isolated"):
            return run("psql", "-qXAt", "-v", "ON_ERROR_STOP=1", "-d", database, "-c", query)

        run(
            "initdb",
            "-D",
            pg,
            "--username=drill",
            "--no-locale",
            "--auth-local=trust",
            "--auth-host=reject",
        )
        run(
            "pg_ctl",
            "-D",
            pg,
            "-l",
            self.root / "pg.log",
            "-w",
            "start",
            "-o",
            f"-h '' -k '{socket}'",
        )
        self.addCleanup(run, "pg_ctl", "-D", pg, "-w", "stop", "-m", "immediate")
        run("createdb", "--maintenance-db=postgres", "isolated")
        sql("CREATE TABLE fixture(n integer); INSERT INTO fixture VALUES (12)")
        with patch.object(
            backup, "utc_stamp", return_value=(self.when - timedelta(days=1)).strftime(backup.STAMP)
        ):
            old = backup.backup(backup.Box())
        sql("UPDATE fixture SET n=23")
        self.config["backup_timeout_seconds"] = 4
        with subprocess.Popen(
            ["psql", "-qXAt", "-v", "ON_ERROR_STOP=1", "-d", "isolated"],
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            text=True,
        ) as blocker:
            try:
                blocker.stdin.write(
                    "BEGIN; LOCK TABLE fixture IN ACCESS EXCLUSIVE MODE; SELECT 42;\n"
                )
                blocker.stdin.flush()
                self.assertEqual(blocker.stdout.readline().strip(), "42")
                self.schedule(latest=watch.latest_backup(self.root))
                waiting = (
                    "SELECT count(*) FROM pg_stat_activity WHERE datname='isolated' "
                    "AND application_name='pg_dump' AND wait_event_type='Lock'"
                )
                self.wait_until(lambda: sql(waiting) == "1")
                self.assertEqual(self.jobs.local.child.wait(timeout=8), backup_job.TIMEOUT)
                self.wait_until(lambda: sql(waiting) == "0")
                self.assertEqual(self.schedule()["state"], "failed")
                self.assertEqual(list(backup.snapshots(old.parent)), [old])
            finally:
                blocker.communicate("ROLLBACK;\n\\q\n", timeout=5)
        self.schedule(self.when + timedelta(minutes=15))
        self.assertEqual(self.jobs.local.child.wait(timeout=8), 0)
        fresh = next(backup.snapshots(old.parent))
        self.assertNotEqual(fresh, old)
        for point, database, expected in (
            (old, "before_timeout", "12"),
            (fresh, "after_timeout", "23"),
        ):
            run(
                SCRIPTS / "restore.sh",
                point,
                "--target-data-root",
                self.root / database,
                "--target-database",
                database,
            )
            self.assertEqual(sql("SELECT n FROM fixture", database), expected)

    def adopt_orphans(self):
        libc = ctypes.CDLL(None)
        previous = ctypes.c_int()
        self.assertEqual(libc.prctl(37, ctypes.byref(previous), 0, 0, 0), 0)
        self.assertEqual(libc.prctl(36, 1, 0, 0, 0), 0)
        self.addCleanup(libc.prctl, 36, previous.value, 0, 0, 0)

    def test_worker_refuses_to_begin_after_losing_its_guardian_during_startup(self):
        self.mode.write_text("finish")
        process = subprocess.run(
            [SCRIPTS / "backup.sh"],
            env={**os.environ, backup_job.JOB_ENV: f"worker/{os.getpid() + 1}"},
            capture_output=True,
            timeout=5,
        )
        self.assertEqual(process.returncode, backup_job.INTERRUPTED)
        self.assertFalse((self.root / "backups").exists())

    def test_guardian_loss_reaps_detached_children_but_preserves_a_manual_backup(self):
        self.adopt_orphans()
        self.mode.write_text("stubborn")
        # A launcher may have blocked the worker's parent-death signal.
        previous = signal.pthread_sigmask(signal.SIG_BLOCK, {signal.SIGUSR1})
        try:
            self.schedule()
        finally:
            signal.pthread_sigmask(signal.SIG_SETMASK, previous)
        pids = self.pids()
        self.assertEqual(len(pids), 4)
        self.mode.write_text("finish")
        manual = subprocess.Popen(
            [SCRIPTS / "backup.sh"], stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True
        )
        try:
            # This writer is queued behind the scheduled backup's regular lock.
            self.assertIsNone(manual.poll())
            guardian = self.jobs.local.child
            self.assertEqual(guardian.pid, pids[0])
            guardian.kill()
            self.assertEqual(guardian.wait(timeout=4), -signal.SIGKILL)
            self.assertIn("interrupted", self.schedule()["detail"])
            with (self.root / "run/healthwatch-backup.lock").open("rb") as lease:
                with self.assertRaises(BlockingIOError):
                    fcntl.flock(lease, fcntl.LOCK_EX | fcntl.LOCK_NB)
                self.wait_until(lambda: os.waitpid(pids[1], os.WNOHANG)[0] == pids[1])
                self.assert_gone(pids)
                fcntl.flock(lease, fcntl.LOCK_EX | fcntl.LOCK_NB)
            output, errors = manual.communicate(timeout=6)
            self.assertEqual(manual.returncode, 0, errors)
            completed = Path(output.strip())
            self.assertEqual(list(backup.snapshots(self.root / "backups")), [completed])
            self.assertTrue(backup.verify(completed)["has_database"])
            self.assertEqual(len(self.workers.read_text().splitlines()), 1)
        finally:
            if manual.poll() is None:
                manual.terminate()
                manual.communicate(timeout=5)

    def test_stopping_or_losing_the_sampler_stops_its_private_job_tree(self):
        self.adopt_orphans()
        for sig in (signal.SIGTERM, signal.SIGKILL):
            with self.subTest(sig=sig):
                self.workers.unlink(missing_ok=True)
                self.jobs.local.attempt.unlink(missing_ok=True)
                owner = subprocess.Popen(
                    [sys.executable, "-B", "-c", SAMPLER, str(SCRIPTS)], start_new_session=True
                )
                try:
                    pids = self.pids()
                    owner.send_signal(sig)
                    self.assertEqual(owner.wait(timeout=8), 0 if sig == signal.SIGTERM else -sig)
                    if sig == signal.SIGKILL:
                        self.wait_until(lambda: os.waitpid(pids[0], os.WNOHANG)[0] == pids[0])
                    self.assert_gone(pids)
                finally:
                    if owner.poll() is None:
                        owner.terminate()
                        owner.wait(timeout=8)


if __name__ == "__main__":
    unittest.main(verbosity=2)
