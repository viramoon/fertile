"""Offline deployment boundaries. Use no real accounts, Drive or system services."""

from contextlib import ExitStack
from pathlib import Path, PurePosixPath
import json
import os
import shutil
import sys
import tempfile
import time
import unittest
from unittest.mock import patch

BASE = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(BASE / "scripts"))
import admin_research as admin
import admin_transaction as trx
import node_runtime as runtime
import node_worker as worker
import release_control as control
import research_service_config as config

KEY = "1" * 64
DRIVE = "".join(
    f"[research-{direction}]\ntype = drive\nscope = {scope}\n"
    f"root_folder_id = synthetic-{direction}put-folder\ntoken = "
    + json.dumps({key: f"synthetic-{direction}-{key}" for key in ("access_token", "refresh_token")})
    + "\n"
    for direction, scope in (("in", "drive.readonly"), ("out", "drive"))
)


def authorization():
    return dict(
        schema="study-grant.v2",
        request=KEY,
        input="synthetic-input-folder",
        output="synthetic-output-folder",
        cohort="a" * 64,
        snapshot="synthetic",
        purposes=["research"],
        derive_non_display=True,
        cross_device=True,
        retain_outputs=True,
        redistribute=False,
        sole_evaluator=False,
        expires_at=int(time.time()) + 3600,
    )


class ResearchInstall(unittest.TestCase):
    def setUp(self):
        stack = self.enterContext(ExitStack())
        self.root = Path(stack.enter_context(tempfile.TemporaryDirectory())).resolve()
        self.home = self.root / "worker"
        self.binary = self.root / "tools/research" / ("a" * 40) / "bin/rclone"
        self.binary.parent.mkdir(parents=True)
        self.binary.write_text("synthetic")
        self.binary.chmod(0o700)
        stack.enter_context(
            patch.multiple(worker, ROOT=self.root, HOME=self.home, RCLONE=self.binary)
        )
        # Static CI checks out only the integration repository. Do not touch a real workspace.
        script = self.root / "release/scripts/research_service_config.py"
        script.parent.mkdir(parents=True)
        script.write_text("synthetic")
        script.chmod(0o600)
        distributed = (
            self.root / "release/finance/python/fertile_finance/runtime/research/distributed.py"
        )
        distributed.parent.mkdir(parents=True)
        distributed.write_text("synthetic")
        stack.enter_context(patch.object(config, "__file__", str(script)))
        worker.prepare("")

    def test_unconfigured_worker_keeps_policy_and_history_on_reinstall(self):
        role = worker.worker()
        self.assertEqual(worker.state(role)["status"], "waiting_drive")
        self.assertTrue(role.offline_host)
        self.assertFalse(role.source or role.registry or role.signals or role.release)
        self.assertEqual(role.writes(), {"research-out"})
        self.assertEqual(os.stat(self.home).st_mode & 0o777, 0o700)
        marker = self.home / "state/observation"
        marker.write_text("retain this")
        before = config.read(role.policy)
        worker.prepare("")
        self.assertEqual(marker.read_text(), "retain this")
        self.assertEqual(config.read(role.policy), before)

    def test_grants_are_local_bound_and_not_inferred_from_oauth(self):
        role = worker.worker()
        worker.configure(role, {"drive": DRIVE, "grants": {}})
        self.assertEqual(worker.state(role)["status"], "waiting_grant")
        grant = authorization()
        for field, value in (
            ("expires_at", 0),
            ("sole_evaluator", True),
            ("purposes", ["publish"]),
            ("input", "other-folder-id"),
        ):
            with self.subTest(field=field), self.assertRaises(config.Blocked):
                worker.configure(
                    role, {"drive": None, "grants": {KEY: json.dumps({**grant, field: value})}}
                )
            self.assertEqual(role.approvals(), [])
        worker.configure(role, {"drive": None, "grants": {KEY: json.dumps(grant)}})
        self.assertEqual(role.approve(KEY, role.transport())[1], grant)
        for delta in (-1, 0, 1):
            with patch("time.time", return_value=grant["expires_at"] + delta):
                self.assertEqual(worker.state(role, probe=False)["status"] == "waiting_grant", delta >= 0)
        self.assertNotIn("synthetic", json.dumps(worker.state(role)))
        with patch.object(worker, "execute") as execute:
            with patch.object(worker.signal, "signal"):
                worker.run(role)
        self.assertEqual(execute.call_args.args[0].operation, "start")
        self.assertTrue(execute.call_args.args[0].foreground)
        config.save(self.home / "enabled.json", {"enabled": True, "mode": "foreground"})
        with patch.object(worker, "execute") as execute, patch.object(worker.signal, "signal"):
            worker.run(role)
        self.assertEqual(execute.call_args.args[0].operation, "run")

    def test_wrong_remotes_and_invalid_config_do_not_replace_inputs(self):
        role = worker.worker()
        worker.configure(role, {"drive": DRIVE, "grants": {}})
        before = config.read(role.drive)
        for bad in (
            DRIVE.replace("drive.readonly", "drive"),
            DRIVE.replace("synthetic-input-folder", "synthetic-output-folder"),
            DRIVE.replace("synthetic-input-folder", "another-input-folder"),
            DRIVE + "extra = no\n",
            DRIVE + "[history]\ntype = drive\n",
        ):
            with self.subTest(bad=bad), self.assertRaises(config.Blocked):
                worker.configure(role, {"drive": bad, "grants": {}})
            self.assertEqual(config.read(role.drive), before)
        self.assertEqual(role.drive.stat().st_mode & 0o777, 0o600)

    def test_upgrade_rebinds_only_verified_previous_code(self):
        role = worker.worker()
        worker.configure(role, {"drive": DRIVE, "grants": {KEY: json.dumps(authorization())}})
        pin = role.identity()
        next_bin = self.root / "next/rclone"
        next_bin.parent.mkdir()
        next_bin.write_text("other reviewed binary")
        next_bin.chmod(0o700)
        with patch.object(worker, "RCLONE", next_bin):
            with self.assertRaises(config.Blocked):
                worker.prepare("0" * 64)
            worker.prepare(pin)
            worker.prepare(pin)
            updated = worker.worker()
            self.assertNotEqual(updated.identity(), pin)
            self.assertEqual(updated.approvals(), [KEY])
            second = updated.identity()
        worker.prepare(second)
        self.assertEqual(worker.worker().identity(), pin)

    def test_stage_includes_archive_converter_without_download_or_retired_reader(self):
        modules = (
            "macro_dataset", "macro_archive", "watermark_io", "research_drive_snapshot",
            "ingest_continuity", "ingest_snapshots", "backfill",
            "source_plan", "equity_products",
            "download_yahoo_daily", "yahoo_daily", "official_sources", "fred_collector",
            "historical_pull", "paid_history", "databento_history", "databento", "databento_feed",
        )
        expected = {
            "macro_dataset", "macro_archive", "watermark_io", "research_drive_snapshot",
            "ingest_continuity", "ingest_snapshots", "backfill",
            "source_plan", "equity_products",
        }
        layer = Path("finance/python/fertile_finance/data_layer")
        checkout = self.root / "source"
        stage = self.root / "stage"
        (checkout / layer).mkdir(parents=True)
        for name in modules:
            path = layer / f"{name}.py"
            (checkout / path).write_text("# synthetic")
            self.assertEqual(runtime.selected(Path("release") / path), name in expected, name)
        runtime.source_files(stage, checkout)
        self.assertEqual({p.stem for p in (stage / "release" / layer).iterdir()}, expected)

    def test_worker_excludes_production_drive_coordinator_and_payload(self):
        package = PurePosixPath("release/finance/python/fertile_finance/runtime/research")
        for module in ("drive_colab", "hosted_task", "task_ledger", "task_package", "task_storage", "market_inputs"):
            with self.subTest(module=module):
                self.assertFalse(runtime.selected(package / (module + ".py")))
        for module in ("distributed", "node", "worker", "ledger", "storage"):
            with self.subTest(module=module):
                self.assertTrue(runtime.selected(package / (module + ".py")))

    def test_replay_contracts_include_only_the_release_policy_and_offline_engines(self):
        package = Path("finance/python/fertile_finance")
        allowed = {
            "core/market_policy.py",
            "core/market_policy.json",
            "core/contract_spec.py",
            "data_layer/contract_catalog.py",
            "data_layer/option_terms.py",
            "data_layer/option_history/repair.py",
            "domain/capital.py",
            "domain/contract_ledger.py",
            "runtime/contract_backtest.py",
            "runtime/contract_account.py",
        }
        blocked = {
            "core/credentials.json",
            "core/other/market_policy.json",
            "runtime/market_policy.json",
            "runtime/account_execution.py",
            "runtime/account_gateway.py",
            "runtime/reference_controller.py",
            "runtime/reference_owner.py",
            "runtime/research/task_storage.py",
        }
        checkout, stage = self.root / "checkout", self.root / "stage"
        for name in allowed | blocked:
            source = checkout / package / name
            source.parent.mkdir(parents=True, exist_ok=True)
            source.write_bytes(b"synthetic")
            self.assertEqual(runtime.selected(Path("release") / package / name), name in allowed)
        runtime.source_files(stage, checkout)
        files = stage / "release" / package
        self.assertEqual(
            {p.relative_to(files).as_posix() for p in files.rglob("*") if p.is_file()}, allowed
        )
        identity = {"fertile": "a" * 40}
        (stage / "release/manifest.json").write_text(json.dumps(identity))
        for name in ("core/market_policy.json", "core/market_policy.py"):
            path = files / name
            path.unlink()
            for source in (False, True):
                with self.assertRaisesRegex(ValueError, "missing research market policy"):
                    runtime.publish(stage, identity, source=source)
            path.write_bytes(b"synthetic")
        policy = checkout / package / "core/market_policy.json"
        policy.unlink()
        policy.symlink_to("credentials.json")
        with self.assertRaisesRegex(ValueError, "unsafe research source"):
            runtime.source_files(self.root / "broken", checkout)

    def test_no_production_launchers_or_database(self):
        for bad in (
            "release/bin/web",
            "release/bin/finance-api",
            "platform/postgres/bin/postgres",
            "release/fertile/scripts/production_service.py",
            "release/fertile/scripts/production_backfill.py",
            "release/fertile/scripts/research_managed.py",
            "release/fertile/scripts/research_index.py",
            "release/fertile/scripts/ibgateway.py",
            "wheelhouse/supervisor/supervisor.whl",
            "release/finance/scripts/finance-ingest",
            "release/finance/scripts/finance-official",
            "release/finance/scripts/finance-paid-history",
            "release/finance/python/fertile_finance/data_layer/paid_history.py",
            "release/finance/python/fertile_finance/runtime/paid_history.py",
            "release/finance/python/fertile_finance/data_layer/yahoo_daily.py",
            "release/finance/python/fertile_finance/data_layer/fred_collector.py",
            "release/finance/python/fertile_finance/data_layer/official_sources.py",
            "release/finance/python/fertile_finance/runtime/live_execution.py",
            "release/finance/python/fertile_finance/data_layer/option_history/terminal.py",
        ):
            self.assertFalse(runtime.selected(PurePosixPath(bad)), bad)
        for good in (
            "platform/bin/rclone",
            "platform/bin/uv",
            "wheelhouse/venv/runtime.whl",
            "release/fertile/scripts/research_service.py",
            "release/finance/python/fertile_finance/runtime/history.py",
            "release/finance/python/fertile_finance/data_layer/ingest_continuity.py",
            "release/finance/python/fertile_finance/data_layer/ingest_index.py",
            "release/finance/python/fertile_finance/data_layer/research_drive_snapshot.py",
            "release/finance/python/fertile_finance/data_layer/watermark_io.py",
            "release/finance/python/fertile_finance/data_layer/source_plan.py",
            "release/finance/python/fertile_finance/data_layer/replay_session.py",
            "release/finance/python/fertile_finance/data_layer/session_calendar.py",
            "release/finance/python/fertile_finance/runtime/strategy_backtest.py",
            "release/finance/python/fertile_finance/data_layer/option_history/analysis.py",
        ):
            self.assertTrue(runtime.selected(PurePosixPath(good)), good)
        unit = admin.service_text(self.root)
        self.assertIn("node_worker.py run", unit)
        self.assertIn("ReadWritePaths=" + str(self.home), unit)
        self.assertNotIn("fertile.target", unit)

    def test_upgrade_and_recovery_do_not_reset_stopped_worker(self):
        with (
            patch.object(trx, "current", return_value="3" * 40),
            patch.object(trx, "record"),
            patch.object(admin, "verify"),
            patch.object(admin, "node", return_value="f" * 64),
            patch.object(admin, "active", return_value=False),
            patch.object(admin, "managed", return_value=True),
            patch.object(admin, "transition") as transition,
        ):
            admin.apply("4" * 40)
        change = transition.call_args.args[0]
        self.assertEqual(change["pin"], "f" * 64)
        self.assertFalse(change["enabled"])
        self.assertFalse(change["running"])

    def test_legacy_controller_receipt_is_verifiable_partial_control_is_not(self):
        legacy = self.root / "legacy"
        for item in control.CONTROL:
            if item not in control.NODE_CONTROL:
                (legacy / item).parent.mkdir(parents=True, exist_ok=True)
                shutil.copyfile(BASE / item, legacy / item)
        self.assertNotEqual(control.controller_id(legacy), control.controller_id(BASE))
        (legacy / control.NODE_CONTROL[0]).write_text("incomplete")
        with self.assertRaises(FileNotFoundError):
            control.controller_id(legacy)

    def test_role_admin_rejects_untrusted_import_permissions(self):
        f = self.root / "private"
        f.write_text("test fixture")
        f.chmod(0o644)
        with self.assertRaises(ValueError):
            admin.secret(f)
        f.chmod(0o600)
        with patch.dict(os.environ, SUDO_UID=str(os.getuid())):
            self.assertEqual(admin.secret(f), "test fixture")
        link = self.root / "alias"
        link.symlink_to(f)
        with self.assertRaises(ValueError):
            admin.secret(link)


if __name__ == "__main__":
    unittest.main()
