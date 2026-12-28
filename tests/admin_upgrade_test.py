"""Offline planner, service boundary, recovery and continuity regression tests."""

from contextlib import nullcontext, closing
import fcntl
import sqlite3
import subprocess
from copy import deepcopy
import json
import os
from pathlib import Path
import socket
import sys
import tempfile
import unittest
from unittest.mock import patch, Mock, call

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))
import admin_host as host
import admin_transaction as trx
import admin_upgrade as up
import install_runtime as runtime
from release_identity import digest, handoff_digests
import systemd_units as units

OLD = "a" * 40
NEW = "b" * 40
FIRST = 1_700_000_000_000_000_000
STEP = 60_000_000_000


def manifest(sha):
    return {
        "fertile": sha,
        "fertile_version": "1.0.3",
        "sha256": {"static": "1" * 64},
        "components": dict.fromkeys(("finance", "web", "frontend"), OLD),
        "target": {"arch": "x86_64"},
        "python_binary_sha256": "2" * 64,
        "python_site_sha256": "3" * 64,
        "nautilus": {"sha256": "4" * 64},
        "toolchain": {"postgres": "17.12"},
        "handoff": dict.fromkeys(up.GROUPS, "5" * 64),
    }


class Upgrade(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        self.enterContext(patch.object(host, "ROOT", self.root))
        self.enterContext(
            patch.multiple(trx, STATE=self.root, PENDING=self.root / "pending.json")
        )
        self.env = self.root / "config/runtime.env"
        self.env.parent.mkdir()
        self.env.write_text(runtime.ENV)
        for sha in (OLD, NEW):
            trx.release(sha).mkdir(parents=True)
        self.current = self.root / "current"
        self.current.symlink_to(trx.release(OLD))
        self.before, self.after = manifest(OLD), manifest(NEW)
        self.pid = os.getpid()
        self.collector = {**trx.identity(self.pid), "release": OLD}
        self.change = {
            "previous": OLD,
            "target": NEW,
            "kind": "hot",
            "phase": "prepared",
            "id": "f" * 32,
            "runtime": digest(self.env),
            "new_schema": False,
            "services": ["web"],
            "completed": [],
            "start": {"SPY.ARCA": FIRST},
            "retained": {"finance-collector": self.collector},
        }

    def test_verified_static_api_and_research_impact(self):
        self.after["sha256"]["static"] = "6" * 64
        self.assertEqual(
            up.differences(self.before, self.after),
            {
                "services": ["web"],
                "changed": ["frontend"],
                "maintenance_reasons": [],
            },
        )
        self.after["handoff"]["finance-api"] = "7" * 64
        self.assertEqual(
            up.differences(self.before, self.after)["services"], ["finance-api", "web"]
        )
        self.after = manifest(NEW)
        self.after["sha256"]["fertile"] = "8" * 64
        self.assertEqual(up.differences(self.before, self.after)["services"], [])
        self.after["fertile_version"] = "1.1.0"
        self.assertEqual(up.differences(self.before, self.after)["services"], ["web"])

    def test_real_payload_footprints_distinguish_binaries_and_schema(self):
        payload = trx.release(NEW)
        for part in (
            "bin/web",
            "bin/finance-api",
            "bin/finance-collector",
            "bin/finance-strategy",
            "finance/config/base.yaml",
            "finance/config/stable.yaml",
            "finance/config/collector/stable.yaml",
            "finance/scripts/finance-backtest-worker",
            "finance/python/worker.py",
            "finance/sql/queue.sql",
            "finance/python/fertile_finance/collector_store.py",
            "finance/python/fertile_finance/data_layer/collector_store.py",
            "finance/python/fertile_finance/data_layer/watermark_io.py",
            "finance/python/fertile_finance/core/epoch.py",
            "finance/python/fertile_finance/core/history_paths.py",
            "web/migrations/20261226000000_a.sql",
            "web/config/base.yaml",
            "fertile/deploy/services.yaml",
            "fertile/deploy/systemd/service.tmpl",
            "fertile/scripts/supervision.py",
            "fertile/scripts/systemd_runtime.py",
            "fertile/scripts/systemd-service.sh",
            "fertile/scripts/postgres.sh",
            "fertile/scripts/handoff_start.py",
            "fertile/scripts/prepare-web-db.sql",
            "fertile/scripts/service_releases.py",
            "fertile/scripts/runtime_root.py",
            "fertile/scripts/hot_upgrade.py",
            "fertile/scripts/host_setup.py",
        ):
            path = payload / part
            path.parent.mkdir(exist_ok=True, parents=True)
            path.write_bytes(b"x")
        initial = handoff_digests(payload)
        self.assertEqual(initial.keys(), up.GROUPS)
        for name, part in (
            ("web", "bin/web"),
            ("finance-api", "bin/finance-api"),
            ("migration", "web/migrations/20261226000000_a.sql"),
            ("collector-config", "finance/config/collector/stable.yaml"),
            ("host", "fertile/scripts/host_setup.py"),
        ):
            (payload / part).write_bytes(b"y")
            changed = handoff_digests(payload)
            self.assertEqual({k for k in changed if changed[k] != initial[k]}, {name})
            initial = changed

    def test_default_and_hot_never_fall_back_to_outage(self):
        maintenance = self.enterContext(patch.object(trx, "apply"))
        self.enterContext(patch.object(trx, "owned"))
        self.enterContext(patch.object(trx, "check_running"))
        self.enterContext(patch.object(host, "helper"))
        self.enterContext(
            patch.object(
                trx,
                "verify",
                side_effect=lambda sha: {
                    "manifest": self.before if sha == OLD else self.after
                },
            )
        )
        for hot in (True, False):
            for key in up.GROUPS - set(up.SUPPORTED):
                self.after = manifest(NEW)
                self.after["handoff"][key] = "9" * 64
                with (
                    self.subTest(hot=hot, key=key),
                    self.assertRaisesRegex(ValueError, "maintenance"),
                ):
                    up.apply(NEW, hot=hot)
        self.after.pop("handoff")
        with self.assertRaisesRegex(ValueError, "maintenance"):
            up.apply(NEW)
        maintenance.assert_not_called()
        self.assertFalse(trx.PENDING.exists())
        with self.assertRaises(ValueError):
            up.apply(NEW, hot=True, maintenance=True)
        up.apply(NEW, maintenance=True)
        maintenance.assert_called_once_with(NEW)

    def test_preview_is_read_only_and_cannot_certify_missing_artifacts(self):
        snapshot = sorted(self.root.rglob("*"))
        with patch.object(
            trx, "read", return_value={"manifest": self.before, "version": "v1.0.3"}
        ):
            self.assertIsNone(up.preview(None)["changed"])
            self.after["handoff"]["migration"] = "8" * 64
            self.assertEqual(up.preview(self.after)["stop"], [])
            self.assertEqual(
                up.preview(self.after, maintenance=True)["stop"], [units.TARGET]
            )
        self.assertEqual(sorted(self.root.rglob("*")), snapshot)
        self.assertEqual(trx.current(), OLD)

    def test_hot_prechecks_fail_before_stopping_any_process(self):
        self.enterContext(patch.object(trx, "owned"))
        self.enterContext(patch.object(trx, "check_running"))
        self.enterContext(patch.object(host, "helper"))
        self.enterContext(
            patch.object(
                trx,
                "verify",
                side_effect=lambda sha: {
                    "manifest": self.before if sha == OLD else self.after
                },
            )
        )
        stop = self.enterContext(patch.object(trx, "systemctl"))
        with (
            patch.object(trx, "check_upgrade", return_value=True),
            self.assertRaisesRegex(ValueError, "迁移"),
        ):
            up.apply(NEW)
        with (
            patch.object(trx, "check_upgrade", return_value=False),
            patch.object(host, "resources", side_effect=ValueError("disk full")),
            self.assertRaisesRegex(ValueError, "disk full"),
        ):
            up.apply(NEW)
        self.assertFalse(trx.PENDING.exists())
        stop.assert_not_called()

    def test_prewarm_failure_keeps_active_root_and_skips_commit(self):
        self.after["handoff"]["web"] = "c" * 64
        self.enterContext(
            patch.object(
                trx,
                "verify",
                side_effect=lambda sha: {
                    "manifest": self.before if sha == OLD else self.after
                },
            )
        )
        self.enterContext(
            patch.multiple(
                trx,
                owned=Mock(),
                check_running=Mock(),
                check_upgrade=Mock(return_value=False),
                barrier=Mock(),
            )
        )
        self.enterContext(patch.multiple(host, helper=Mock(), resources=Mock()))
        self.enterContext(
            patch.multiple(
                up,
                retained=Mock(return_value={}),
                progress=Mock(return_value={}),
                handoff=Mock(side_effect=ValueError("not ready")),
            )
        )
        rebase = self.enterContext(patch.object(units, "rebase"))
        finish = self.enterContext(patch.object(trx, "finish"))
        self.enterContext(
            patch.object(trx, "record", side_effect=lambda c, p: c.update(phase=p))
        )
        with self.assertRaisesRegex(ValueError, "not ready"):
            up.apply(NEW)
        self.assertEqual(trx.current(), OLD)
        self.assertEqual(finish.call_args.args[1], "recovered")
        self.assertEqual(len(rebase.call_args_list), 1)
        self.assertNotIn("commit", rebase.call_args.kwargs)

    def test_controller_only_accepts_scoped_reader_commands(self):
        self.enterContext(patch.object(host, "helper"))
        path = units.UNIT_DIR / units.service_unit("web")
        self.enterContext(
            patch.object(units, "matching_unit", return_value={"release": OLD})
        )
        self.enterContext(
            patch.object(
                units,
                "unit_state",
                return_value={path.name: {"FragmentPath": str(path)}},
            )
        )
        self.enterContext(patch.object(trx, "record"))
        system = self.enterContext(patch.object(trx, "systemctl"))
        a, b = socket.socketpair(type=socket.SOCK_SEQPACKET)
        with a, b:
            for message in (b"stop", b"start", b"done"):
                a.send(message)
            up.run_broker(b, "web", self.change)
            self.assertEqual(
                system.call_args_list,
                [call("stop", path.name), call("start", path.name)],
            )
            for message in (b"stop collector", b"restart", b"reboot"):
                a.send(message)
                with self.assertRaises(ValueError):
                    up.run_broker(b, "web", self.change)
            with self.assertRaises(ValueError):
                up.run_broker(b, "postgres", self.change)
            self.env.write_text("drift")
            a.send(b"stop")
            with self.assertRaisesRegex(ValueError, "configuration"):
                up.run_broker(b, "web", self.change)
        self.assertEqual(system.call_count, 2)

    def test_replay_proof_requires_process_and_durable_contiguous_window(self):
        row = {"state": "RUNNING", "ready": 200, "live": 200, "pid": self.pid}
        self.enterContext(
            patch.object(
                trx, "status", return_value={"services": {"finance-collector": row}}
            )
        )
        progress = self.enterContext(
            patch.object(up, "progress", return_value={"SPY.ARCA": FIRST + STEP})
        )
        verify = self.enterContext(
            patch.object(host, "helper", return_value='{"SPY.ARCA": 2}')
        )
        self.assertEqual(up.continuity(self.change)["missing"], 0)
        for bad in (1, 3):
            verify.return_value = json.dumps({"SPY.ARCA": bad})
            with self.assertRaisesRegex(ValueError, "缺口"):
                up.continuity(self.change)
        for marks in ({"SPY.ARCA": FIRST - STEP}, {"other": FIRST + STEP}):
            progress.return_value = marks
            with self.assertRaisesRegex(ValueError, "水位"):
                up.continuity(self.change)
        self.collector["start_ticks"] += 1
        with self.assertRaisesRegex(ValueError, "进程"):
            up.continuity(self.change)

    def test_boot_unit_rebase_resumes_only_exact_owned_renderings(self):
        path = self.root / "units"
        path.mkdir()
        self.enterContext(patch.object(units, "UNIT_DIR", path))
        self.enterContext(
            patch.object(units, "lock_unit_directory", return_value=nullcontext())
        )
        names = ("fertile-web.service", units.TARGET)
        self.enterContext(
            patch.object(
                units,
                "render",
                side_effect=lambda _, sha, *args: dict.fromkeys(names, sha),
            )
        )
        self.enterContext(
            patch.object(
                units,
                "check_ownership",
                return_value=(
                    dict.fromkeys(names),
                    {n: {"FragmentPath": str(path / n)} for n in names},
                ),
            )
        )
        ctl = self.enterContext(patch.object(units, "systemctl"))
        for n, sha in zip(names, (NEW, OLD), strict=True):
            (path / n).write_text(sha)
        with self.assertRaisesRegex(ValueError, "drift"):
            units.rebase(self.root, OLD, NEW, "fertile", "fertile", commit=True)
        ctl.assert_not_called()
        units.rebase(
            self.root, OLD, NEW, "fertile", "fertile", commit=True, resume=True
        )
        self.assertTrue(all((path / n).read_text() == NEW for n in names))
        ctl.assert_called_once_with("daemon-reload", check=True)
        (path / names[0]).write_text("foreign")
        with self.assertRaisesRegex(ValueError, "drift"):
            units.rebase(
                self.root, OLD, NEW, "fertile", "fertile", commit=True, resume=True
            )

    def test_old_pins_retire_only_after_exact_stack_handoff(self):
        self.enterContext(
            patch.multiple(
                runtime,
                ROOT=self.root,
                ACTIVE=self.current,
                RELEASES=self.root / "releases",
            )
        )
        pins = self.env.parent / "service-releases.json"
        pins.write_text(
            json.dumps({"base": OLD, "version": 1, "services": {"web": NEW}})
        )
        with self.assertRaises(ValueError):
            runtime.retire_pins(OLD, NEW, "web")
        self.current.unlink()
        self.current.symlink_to(trx.release(NEW))
        with self.assertRaises(ValueError):
            runtime.retire_pins(OLD, NEW, "finance-api")
        self.assertTrue(pins.exists())
        runtime.retire_pins(OLD, NEW, "web")
        runtime.retire_pins(OLD, NEW, "web")
        self.assertFalse(pins.exists())

    def test_ordinary_worker_and_replay_collector_eligibility(self):
        for role in (up.WORKER, up.COLLECTOR):
            after = manifest(NEW)
            after["handoff"][role] = "9" * 64
            change = up.differences(self.before, after)
            self.assertEqual(change["services"], [role])
            self.assertFalse(change["maintenance_reasons"])
        after["handoff"]["collector-config"] = "8" * 64
        self.assertTrue(up.differences(self.before, after)["maintenance_reasons"])

    def test_worker_fences_sqlite_admissions_leases_and_execution_locks(self):
        self.enterContext(patch.multiple(runtime, ROOT=self.root, CONFIG=self.env))
        path = self.root / "data/replay" / runtime.JOBS
        path.parent.mkdir(parents=True)
        with closing(sqlite3.connect(path, timeout=0.02)) as client:
            client.executescript("""
                PRAGMA journal_mode=WAL;
                CREATE TABLE jobs(status TEXT);
                CREATE TABLE job_leases(job_id INTEGER);
            """)
            with runtime.hold_admission():
                with self.assertRaisesRegex(sqlite3.OperationalError, "locked"):
                    client.execute("BEGIN IMMEDIATE")
            for statement in (
                "INSERT INTO jobs VALUES('running')",
                "INSERT INTO jobs VALUES('queued')",
                "INSERT INTO job_leases VALUES(123)",
            ):
                client.execute(statement)
                client.commit()
                with (
                    self.assertRaisesRegex(ValueError, "queued jobs"),
                    runtime.hold_admission(),
                ):
                    self.fail("admitted a busy worker")
                client.executescript("DELETE FROM jobs;DELETE FROM job_leases;")
            with (path.parent / "lease-1.lock").open("a") as lease:
                fcntl.flock(lease, fcntl.LOCK_EX)
                self.assertFalse(runtime.quiescent())
                with self.assertRaises(BlockingIOError), runtime.hold_admission():
                    self.fail("ignored execution lock")
            with (path.parent / "worker.lock").open("a") as lifetime:
                fcntl.flock(lifetime, fcntl.LOCK_SH)
                self.assertTrue(
                    runtime.owns_lock(self.pid, path.parent / "worker.lock", "READ")
                )
                self.assertTrue(runtime.quiescent())
                with self.assertRaises(BlockingIOError):
                    runtime.released_worker()
            runtime.released_worker()

    def test_dual_writer_release_and_exact_subscriptions(self):
        self.enterContext(patch.multiple(runtime, ROOT=self.root, CONFIG=self.env))
        data = self.root / "data/replay"
        state = data / "finance-state/collector"
        catalog = data / "catalog/.finance-collector"
        for directory in (state, catalog):
            directory.mkdir(parents=True)
        marker = json.dumps(
            {"source": "replay", "spec": "1-MINUTE-LAST", "id": "fixture"}
        )
        (state / "catalog.json").write_text(marker)
        (catalog / "source.json").write_text(marker)
        (state / "watermarks.json").write_text(json.dumps(self.change["start"]))
        status = {
            "source": "replay",
            "state": "ready",
            "buffered": 0,
            "instruments": [{"instrument": "SPY.ARCA"}],
        }
        report = state / "status.json"
        report.write_text(json.dumps(status))
        lease = os.open(state, os.O_DIRECTORY)
        self.addCleanup(os.close, lease)
        fcntl.flock(lease, fcntl.LOCK_EX)
        command = """
import fcntl,sys
files=[open(p,"a") for p in sys.argv[1:]]
for f in files:
    fcntl.flock(f, fcntl.LOCK_EX)
print("ready",flush=True)
sys.stdin.readline()
"""
        with subprocess.Popen(
            [
                sys.executable,
                "-IB",
                "-c",
                command,
                state / "writer.lock",
                catalog / "writer.lock",
            ],
            stdout=subprocess.PIPE,
            stdin=subprocess.PIPE,
        ) as proc:
            self.assertEqual(proc.stdout.readline(), b"ready\n")
            try:
                self.assertEqual(runtime.replay_writer(self.pid), self.change["start"])
                report.write_text(json.dumps(status | {"state": "stopped"}))
                with self.assertRaises(BlockingIOError):
                    runtime.replay_writer()
            finally:
                proc.stdin.write(b"stop\n")
                proc.stdin.flush()
        fcntl.flock(lease, fcntl.LOCK_UN)
        self.assertEqual(runtime.replay_writer(), self.change["start"])
        for changes in ({"instruments": []}, {"buffered": 1}, {"state": "degraded"}):
            report.write_text(json.dumps(status | {"state": "stopped"} | changes))
            with self.assertRaises(ValueError):
                runtime.replay_writer()

    def test_provider_and_broker_activity_cannot_be_hidden_by_replay(self):
        self.enterContext(patch.multiple(runtime, ROOT=self.root, CONFIG=self.env))
        cfg = self.root / "secrets/production.json"
        cfg.parent.mkdir()
        runtime.upgrade_safety()
        stopped = {"ib": False, "theta": "off"}
        cfg.write_text(json.dumps(stopped))
        runtime.upgrade_safety()
        for entry in (
            {"ib": True},
            {"theta": "pro"},
            {"databento": True},
            {"macro_source": "configured"},
        ):
            cfg.write_text(json.dumps(stopped | entry))
            with self.assertRaisesRegex(ValueError, "未知"):
                runtime.upgrade_safety()
        cfg.write_text(json.dumps(stopped))
        (cfg.parent / "ibkr-live-channel.env").touch()
        with self.assertRaisesRegex(ValueError, "交易"):
            runtime.upgrade_safety()

    def test_cold_recovery_refuses_changed_business_data(self):
        old = self.root / "archive"
        current = self.root / "data/postgres"
        for folder in (old, current):
            folder.mkdir(parents=True)
            (folder / "PG_VERSION").write_text("17")
        self.enterContext(patch.object(runtime, "ROOT", self.root))
        self.enterContext(patch.object(runtime, "verify_archive", return_value=old))
        runtime.check_restore("id", "sum", "", "")
        (current / "wal").write_text("writes")
        with self.assertRaisesRegex(ValueError, "对账"):
            runtime.check_restore("id", "sum", "", "")
        for results in (["before", "after"], ["before", ValueError(), ValueError()]):
            with (
                patch.object(runtime, "cold_web_data", side_effect=results),
                self.assertRaisesRegex(ValueError, "对账"),
            ):
                runtime.check_restore("id", "sum", "before", "macro")
        with patch.object(runtime, "cold_web_data", side_effect=["before", "before"]):
            runtime.check_restore("id", "sum", "before", "macro")
        self.assertTrue((current / "wal").exists())

    def test_recovery_requires_unchanged_runtime_and_no_new_migration(self):
        rejected = deepcopy(self.change)
        rejected["new_schema"] = True
        with patch.object(trx, "verify"), patch.object(host, "helper") as helper:
            with self.assertRaises(ValueError):
                trx.recover(rejected)
            self.env.write_text("configuration changed")
            with self.assertRaisesRegex(ValueError, "运行配置"):
                trx.recover(self.change)
            helper.assert_not_called()


if __name__ == "__main__":
    unittest.main()
