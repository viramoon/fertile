#!/usr/bin/env python3
"""Synthetic controllable-double end-to-end closed-loop acceptance across Phases B, C, D, and E.

Uses strictly synthetic fixtures and in-memory/local directory doubles (zero real broker
accounts, zero real Google Drive or Colab network calls, zero float money/qty/price).
"""

from contextlib import closing
from decimal import Decimal
from importlib import import_module
from io import StringIO
import json
import os
from pathlib import Path
import sqlite3
import subprocess
import sys
import tempfile
import time
from typing import Any
import unittest
from unittest.mock import patch

REPO = Path(__file__).resolve().parents[1]
FINANCE_PY = REPO / "finance/python"
sys.path.insert(0, str(REPO / "scripts"))
sys.path.insert(0, str(FINANCE_PY))

from host_config import admin_token, decode, initialize, private_dir, read, write  # noqa: E402
from host_setup import Console  # noqa: E402
import node_worker  # noqa: E402
import production_jobs  # noqa: E402
import production_policy as policy  # noqa: E402
import production_research_dispatcher as prd  # noqa: E402
from production_status import observe  # noqa: E402
import research as research_cli  # noqa: E402


class FakeColabCliDouble:
    """Only simulate the remote transport. Run the generated shard verifier in a clean VM directory."""

    def __init__(self, *, account_email: str = "research-bot@example.test") -> None:
        import threading
        from fertile_finance.core.research_plan import digest

        self.account_digest = digest(account_email.lower().encode("utf-8"))
        self.sessions: dict[str, Any] = {}
        self.created_names: list[str] = []
        self.stopped_targets: list[str] = []
        self.executed: list[str] = []
        self.lock = threading.RLock()
        self.parallel = None

    def seed_session(self, endpoint: str, session_name: str, device: str = "T4") -> None:
        from fertile_finance.runtime.research.colab_reaper import ColabServerSession

        with self.lock:
            self.sessions[endpoint] = ColabServerSession(
                endpoint=endpoint, session_name=session_name, hardware=device
            )

    def verify_version_and_account(self, expected_account_digest: str) -> None:
        if expected_account_digest != self.account_digest:
            raise RuntimeError("Colab account digest mismatch")

    def checked_sessions(self, **kwargs):
        from fertile_finance.runtime.research.colab_reaper import ColabUsageReport

        with self.lock:
            return dict(self.sessions), ColabUsageReport(
                active_assignments=len(self.sessions), remaining_compute_units="95.50"
            )

    def create_session(self, session_name: str, *, device: str, **kwargs):
        with self.lock:
            self.created_names.append(session_name)
            ep = f"m-s-double-{len(self.created_names)}"
            self.seed_session(ep, session_name, device)
            return self.sessions[ep]

    def exec_script(self, session_name: str, script_path: Path, *, timeout_seconds: int) -> bytes:
        with self.lock:
            if not any(s.session_name == session_name for s in self.sessions.values()):
                raise RuntimeError("session is not running")
            self.executed.append(session_name)
        if self.parallel is not None:
            self.parallel.wait(timeout=10)
        with tempfile.TemporaryDirectory() as vm:
            return subprocess.run(
                [sys.executable, "-I", "-B", "-S", script_path],
                cwd=vm,
                env={},
                check=True,
                capture_output=True,
                timeout=timeout_seconds,
            ).stdout

    def stop_session(self, target: str, **kwargs) -> None:
        with self.lock:
            self.stopped_targets.append(target)
            for ep, srv in list(self.sessions.items()):
                if ep == target or srv.session_name == target:
                    del self.sessions[ep]
                    return
            raise RuntimeError("attempted to stop an unknown session")


def _seed_minutes_ledger(db_path: Path, *, updated_ns: int, retry_ns: int) -> None:
    db_path.parent.mkdir(parents=True, mode=0o700, exist_ok=True)
    with sqlite3.connect(db_path) as db, db:
        db.executescript(
            """
            CREATE TABLE handoff(id INTEGER PRIMARY KEY, imported_ns INTEGER NOT NULL);
            CREATE TABLE listings(symbol TEXT PRIMARY KEY, until_day TEXT);
            CREATE TABLE jobs(
                day TEXT NOT NULL,
                symbol TEXT NOT NULL,
                venue TEXT NOT NULL,
                source TEXT NOT NULL,
                state TEXT NOT NULL,
                cause TEXT,
                expected INTEGER NOT NULL,
                actual INTEGER NOT NULL,
                updated_ns INTEGER NOT NULL,
                retry_ns INTEGER,
                archive TEXT,
                daily TEXT,
                bars TEXT
            );
            """
        )
        db.execute("INSERT INTO handoff VALUES (1, ?)", (1_736_100_000_000_000_000,))
        db.executemany(
            "INSERT INTO listings VALUES (?, ?)",
            [("AAA", None), ("BBB", None), ("DU123456", None)],
        )
        # Generate the two synthetic minutes from a fixed decimal progression.
        bars = {}
        for step in range(2):
            opening = Decimal("101.25") + step * Decimal("0.75")
            closing = opening + Decimal("0.75")
            bars[str(571 + step)] = {
                "open": str(opening),
                "high": str(closing + Decimal("0.50")),
                "low": str(opening - Decimal("0.50")),
                "close": str(closing),
                "volume": str(1500 + step * 300),
            }
        bars_2 = json.dumps(bars)
        # Dev-eligible historical day (2025-01-06) + Holdout day (2025-03-10) + retry gap rows.
        db.executemany(
            "INSERT INTO jobs VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
            [
                (
                    "2025-01-06",
                    "AAA",
                    "XNAS",
                    "ibkr",
                    "complete",
                    None,
                    2,
                    2,
                    1_736_200_000_000_000_000,
                    0,
                    "archive-digest-1",
                    None,
                    bars_2,
                ),
                (
                    "2025-01-06",
                    "BBB",
                    "XNAS",
                    "ibkr",
                    "complete",
                    None,
                    2,
                    2,
                    1_736_200_000_000_000_000,
                    0,
                    "archive-digest-2",
                    None,
                    bars_2,
                ),
                (
                    "2025-03-10",
                    "AAA",
                    "XNAS",
                    "ibkr",
                    "complete",
                    None,
                    2,
                    2,
                    updated_ns,
                    0,
                    "archive-digest-3",
                    None,
                    bars_2,
                ),
                (
                    "2025-03-11",
                    "BBB",
                    "XNAS",
                    "ibkr",
                    "retry",
                    "pacing_cooldown",
                    390,
                    0,
                    updated_ns,
                    retry_ns,
                    None,
                    None,
                    None,
                ),
                (
                    "2025-03-11",
                    "DU123456",
                    "XNAS",
                    "ibkr",
                    "retry",
                    "password",
                    390,
                    0,
                    updated_ns,
                    retry_ns,
                    None,
                    None,
                    None,
                ),
            ],
        )


class ClosedLoopEndToEndAcceptance(unittest.TestCase):
    """End-to-end closed-loop acceptance spanning Phases B, C, D, and E."""

    def setUp(self) -> None:
        prev_umask = os.umask(0o077)
        self.addCleanup(os.umask, prev_umask)
        tmp = tempfile.TemporaryDirectory(prefix="fertile-e2e-loop.")
        self.addCleanup(tmp.cleanup)
        self.base = Path(tmp.name).resolve()

    def test_dispatcher_evidence_is_fresh_and_sanitized(self) -> None:
        reap = import_module("fertile_finance.runtime.research.colab_reaper")
        run = self.base / "run/production"
        path = run.parent / "research-dispatcher/dispatcher-status.json"
        observed = 1_800_000_000

        def summary(age=0):
            with patch("production_status.time.time", return_value=observed + age):
                detail, errors = observe(self.base, self.base, 32, run_dir=run)
            self.assertEqual(errors, set())
            return detail.get("research_dispatcher")

        self.assertIsNone(summary())
        stamp = reap.format_rfc3339_utc(observed)
        for state, expected in (
            ("healthy", "running"),
            ("paused_health_guard", "waiting"),
            ("degraded_low_cu", "attention"),
            ("idle", "running"),
        ):
            with self.subTest(state=state):
                active = int(state == "healthy")
                reap.write_dispatcher_status_json(
                    path,
                    status=state,
                    active_colab_sessions=active,
                    max_colab_sessions=3,
                    last_orphan_reap_at=stamp,
                    reaped_orphans=2,
                    online_research_nodes=[{"node_id": "fixture", "gpu_tier": "T4"}],
                    low_cu_alert=state == "degraded_low_cu",
                )
                self.assertEqual(
                    summary(300),
                    {
                        "status": expected,
                        "active_colab_sessions": active,
                        "max_colab_sessions": 3,
                        "last_orphan_reap_at": stamp,
                        "reaped_orphans": 2,
                        "online_research_nodes": 1,
                    },
                )
                self.assertIsNone(summary(301))
                self.assertIsNone(summary(-1))
        raw = decode(read(path))
        for invalid in (
            {"active_colab_sessions": 4},
            {"max_colab_sessions": True},
            {"last_orphan_reap_at": None},
            {"last_orphan_reap_at": "unknown"},
            {"schema": "unknown"},
        ):
            with self.subTest(invalid=invalid):
                path.write_text(json.dumps({**raw, **invalid}))
                self.assertIsNone(summary())
        # Legacy summaries represent the online count directly.
        raw.pop("schema")
        path.write_text(
            json.dumps({**raw, "status": "running", "online_research_nodes": 2})
        )
        self.assertEqual(summary()["online_research_nodes"], 2)
        self.assertIsNone(summary(3600))

    def test_phase_c_node_policy_selfcheck_and_revoke(self) -> None:
        import research_cycle
        import research_service_config as rsc

        pol_mod = import_module("fertile_finance.runtime.research.policy_grant")
        exchange = import_module("fertile_finance.runtime.research.exchange")
        request = import_module("fertile_finance.core.study_request")
        now = int(time.time())
        policy_obj = pol_mod.PolicyGrantV1(
            schema="study-policy-grant.v1",
            policy_id="e2e-node-policy",
            role="worker",
            trusted_submitters=("research_orchestrator",),
            allowed_schemas=("research.v2", "research.v3", "research.v4"),
            allowed_task_types=("daily-ridge-v1", "factor_mining"),
            allowed_matrix_layouts=("panel_chunked",),
            allowed_dataset_prefixes=("synthetic/",),
            input_root_folder_id="local-research-in-root",
            output_root_folder_id="local-research-out-root",
            allowed_gpu_tiers=("T4", "L4", "A100"),
            require_hosted_colab_license=False,
            max_concurrent_sessions=1,
            max_parallel_shards=4,
            max_daily_gpu_seconds=7200,
            max_daily_compute_units="40.0",
            max_study_wall_seconds=1800,
            issued_at=now - 60,
            expires_at=now + 7200,
        )
        node_root = self.base / "node-24h"
        node_home = node_root / "worker"
        rclone_bin = node_root / "tools/research" / ("a" * 40) / "bin/rclone"
        rclone_bin.parent.mkdir(parents=True)
        # Expose only immutable, synthetic release records via the pinned rclone path.
        fixture = self.base / "fixture"
        rclone_bin.write_text(
            f"""#!{sys.executable}
import json, shutil, sys
from pathlib import Path

root = Path({str(fixture)!r}) / "input"
if sys.argv[1:3] == ["lsjson", "research-in:"]:
    pattern = sys.argv[sys.argv.index("--include") + 1].removeprefix("/")
    print(json.dumps([
        dict(Path=entry.name, ID=entry.stem, IsDir=False, Size=entry.stat().st_size,
             ModTime="2026-01-01T00:00:00Z")
        for entry in root.glob(pattern)
    ]))
elif sys.argv[1:4] == ["backend", "copyid", "research-in:"]:
    shutil.copyfile(root / (sys.argv[4] + ".json"), sys.argv[5])
elif sys.argv[3:6] == ["backend", "help", "drive"]:
    print("### copyid")
else:
    raise SystemExit(2)
"""
        )
        rclone_bin.chmod(0o700)
        rel_scripts = node_root / "release/scripts"
        rel_scripts.mkdir(parents=True)
        for p in (REPO / "scripts").glob("research*.py"):
            (rel_scripts / p.name).write_bytes(p.read_bytes())
        (node_root / "release/finance").mkdir(parents=True)
        (node_root / "release/finance/python").symlink_to(FINANCE_PY)

        with (
            patch.multiple(node_worker, ROOT=node_root, HOME=node_home, RCLONE=rclone_bin),
            patch.object(rsc, "__file__", str(rel_scripts / "research_service_config.py")),
        ):
            node_worker.prepare("")
            role = node_worker.worker()
            self.assertEqual(node_worker.state(role)["status"], "waiting_drive")
            drive_text = (
                '[research-in]\ntype = drive\nscope = drive.readonly\nroot_folder_id = local-research-in-root\ntoken = {"access_token":"a","refresh_token":"b"}\n'
                '[research-out]\ntype = drive\nscope = drive\nroot_folder_id = local-research-out-root\ntoken = {"access_token":"c","refresh_token":"d"}\n'
            )
            node_worker.configure(role, {"drive": drive_text, "grants": {}})
            st_wait = node_worker.state(role)
            self.assertEqual(st_wait["status"], "waiting_grant")
            self.assertEqual(st_wait["capabilities"]["verification_mode"], "simulated_verification")

            for override, reason in (
                ({"role": "controller"}, "grant_scope"),
                ({"input_root_folder_id": "unapproved-synthetic-root"}, "grant_binding"),
                ({"expires_at": now - 1}, "grant_expired"),
                ({"issued_at": now + 600}, "grant_expired"),
            ):
                with self.subTest(reason=reason), self.assertRaisesRegex(rsc.Blocked, reason):
                    role.install_policy_grant(policy_obj.to_dict() | override, role.transport())
            self.assertEqual(role.active_policy_grants(), [])

            # A local worker policy enables discovery without any per-study files.
            node_worker.configure(
                role,
                {
                    "drive": None,
                    "grants": {},
                    "policy_grant": json.dumps(policy_obj.to_dict()),
                },
            )
            st_ready = node_worker.state(role)
            self.assertNotEqual(st_ready["status"], "waiting_grant")
            self.assertEqual(st_ready["capabilities"]["grant_status"], "active_policy_grant")
            self.assertEqual(st_ready["capabilities"]["schema"], "gpu-capability-manifest.v1")
            self.assertNotIn(policy_obj.input_root_folder_id, json.dumps(st_ready))
            doc_caps = node_worker.probe_capabilities(role, run_selfcheck=True)
            assert doc_caps is not None
            self.assertEqual(doc_caps["verification_mode"], "simulated_verification")

            # The operator's policy qualifies the transport but is never a job itself.
            ids = role.transport()
            self.assertEqual(research_cycle.valid_grants(role, ids)[0], [policy_obj.key])
            self.assertEqual(role.approvals(), [])
            inbox = exchange.Exchange.connect(
                exchange.Local(self.base / "publisher"), None, fixture
            )
            study = request.example(now + 3600)
            inbox.publish(study)
            self.assertEqual(research_cycle._sync_policy_derived_grants(role, ids), {})
            self.assertEqual(research_cycle._sync_policy_derived_grants(role, ids), {})
            self.assertEqual(role.approvals(), [study.key])
            receipt, grant = role.approve(study.key, ids)
            self.assertEqual(grant["request"], study.key)
            self.assertEqual(grant["purposes"], ["research"])
            with role.policy_ledger() as ledger:
                self.assertEqual(
                    ledger.rolling_usage(policy_obj.policy_id, now_ts=now),
                    (0, Decimal("1.0"), 1),
                )
            node_worker.prepare("")
            self.assertEqual(node_worker.worker().approve(study.key, ids), (receipt, grant))
            rsc.save(receipt, {**grant, "cohort": "b" * 64})
            with self.assertRaisesRegex(rsc.Blocked, "grant_binding"):
                role.approve(study.key, ids)
            rsc.save(receipt, grant)

            # An updated policy must never accept a receipt for its previous revision.
            restricted = policy_obj.to_dict() | {"allowed_dataset_prefixes": ["us/"]}
            role.install_policy_grant(restricted, ids)
            self.assertEqual(role.approvals(), [])
            with self.assertRaisesRegex(rsc.Blocked, "missing_grant"):
                role.approve(study.key, ids)
            self.assertIn(
                "disallowed_dataset_prefix",
                research_cycle._sync_policy_derived_grants(role, ids),
            )
            role.install_policy_grant(policy_obj.to_dict(), ids)
            self.assertEqual(role.approve(study.key, ids), (receipt, grant))

            # A revoked policy remains unusable even after re-import.
            node_worker.configure(
                role,
                {
                    "drive": None,
                    "grants": {},
                    "revoke_policy": policy_obj.policy_id,
                },
            )
            self.assertEqual(node_worker.state(role)["status"], "waiting_grant")
            self.assertFalse(receipt.exists())
            with self.assertRaisesRegex(rsc.Blocked, "missing_grant"):
                role.approve(study.key, ids)
            with self.assertRaisesRegex(rsc.Blocked, "grant_scope"):
                role.install_policy_grant(policy_obj.to_dict(), ids)

            # The standalone service and the managed installer use the same ledger.
            grant_file = self.base / "standalone-policy.json"
            standalone = policy_obj.to_dict() | {"policy_id": "standalone-node-policy"}
            rsc.save(grant_file, standalone)
            configured = node_worker.execute(
                node_worker.options("grant-policy", "--policy-file", str(grant_file))
            )
            self.assertEqual(configured["status"], "configured")
            self.assertEqual(configured["policy_id"], standalone["policy_id"])
            node_worker.configure(role, {"drive": None, "grants": {study.key: json.dumps(grant)}})
            node_worker.execute(
                node_worker.options("revoke-policy", "--policy-id", standalone["policy_id"])
            )
            self.assertEqual(role.active_policy_grants(), [])
            self.assertEqual(role.manual_approvals(), [study.key])
            self.assertEqual(role.approve(study.key, ids)[1], grant)
            self.assertEqual(
                node_worker.state(role)["capabilities"]["grant_status"], "active_manual_grant"
            )

    def test_phase_b_production_snapshot_watermarks_and_migration_rehearsal(self) -> None:
        snap_mod = import_module("fertile_finance.data_layer.research_drive_snapshot")
        ds_mod = import_module("fertile_finance.core.research_dataset")

        root = self.base / "prod-host"
        for sub in ("run", "config", "cache", "data/replay", "data/research/research-v2"):
            (root / sub).mkdir(parents=True, mode=0o700)
        (root / "run/control.lock").touch(mode=0o600)
        (root / "config/runtime.env").write_text(
            "FERTILE_MARKET_SOURCE=replay\nFERTILE_ENABLE_STRATEGY_SYNC=0\n"
        )
        secrets_dir = private_dir(root / "secrets")
        initialize(secrets_dir, "production", StringIO())
        key = admin_token(secrets_dir)
        app = Console(root, REPO)
        self.addCleanup(app.production.close)
        session = app.authenticate("login", key)

        # 1. Verify 100% backward compatibility with legacy v1 production.json lacking v2 keys.
        legacy_v1 = dict(
            policy.LEGACY_DEFAULT, key="", password="", ib=True, ib_license="approved-ib"
        )
        write(app.config.production, policy.encode(legacy_v1))
        loaded_v1 = policy.current(app.config)
        self.assertEqual(loaded_v1["ib_license"], "approved-ib")
        self.assertFalse(loaded_v1["research_snapshot"])
        self.assertFalse(loaded_v1["ib_hosted_colab"])

        # 2. Configure setup Drive + distinct history, backup, strategies, research-in/out, dev, holdout.
        write(
            app.drive.path,
            b'[setup]\ntype = drive\nroot_folder_id = folder-setup-0001\ntoken = {"access_token":"x","refresh_token":"y"}\n',
        )
        write(
            secrets_dir / "paper-strategies.conf",
            b'[strategies]\ntype = drive\nroot_folder_id = folder-strategies-0002\ntoken = {"access_token":"x","refresh_token":"y"}\n',
        )
        write(
            secrets_dir / "research-dispatcher-rclone.conf",
            (
                '[research-dev]\ntype = drive\nscope = drive.readonly\nroot_folder_id = folder-research-dev-0005\ntoken = {"access_token":"x"}\n'
                '[research-in]\ntype = drive\nscope = drive.readonly\nroot_folder_id = folder-research-in-0006\ntoken = {"access_token":"x"}\n'
                '[research-out]\ntype = drive\nscope = drive.file\nroot_folder_id = folder-research-out-0007\ntoken = {"access_token":"x"}\n'
            ).encode("utf-8"),
        )

        # Collisions with setup, history, strategies, research-in, research-out, or dev==holdout MUST fail closed!
        with (
            patch(
                "production_policy.subprocess.run",
                return_value=unittest.mock.Mock(stdout=b"k" * 45),
            ),
            patch("production_restore.empty_folders"),
        ):
            for bad_dev, bad_holdout in (
                ("folder-setup-0001", "folder-research-holdout-0008"),
                ("folder-history-0003", "folder-research-holdout-0008"),
                ("folder-strategies-0002", "folder-research-holdout-0008"),
                ("folder-research-in-0006", "folder-research-holdout-0008"),
                ("folder-research-out-0007", "folder-research-holdout-0008"),
                ("folder-same-0009", "folder-same-0009"),
            ):
                with self.assertRaises(Exception):
                    app.dispatch(
                        "production",
                        {
                            "value": dict(
                                policy.DEFAULT,
                                ib=True,
                                ib_license="approved-ib",
                                archive_ib=True,
                                primary="folder-history-0003",
                                backup="folder-backup-0004",
                                research_snapshot=True,
                                research_dev=bad_dev,
                                research_holdout=bad_holdout,
                                ib_cross_device=True,
                                ib_hosted_colab=True,
                            )
                        },
                        app.config.revision(),
                        session,
                    )

            # Valid distinct dev & holdout folders succeed and never leak folder IDs in status!
            resp = app.dispatch(
                "production",
                {
                    "value": dict(
                        policy.DEFAULT,
                        ib=True,
                        ib_license="approved-ib",
                        archive_ib=True,
                        primary="folder-history-0003",
                        backup="folder-backup-0004",
                        research_snapshot=True,
                        research_dev="https://drive.google.com/drive/folders/folder-research-dev-0005?usp=sharing",
                        research_holdout="folder-research-holdout-0008",
                        ib_cross_device=True,
                        ib_hosted_colab=True,
                    )
                },
                app.config.revision(),
                session,
            )["status"]

        resp_json = json.dumps(resp)
        for secret_id in (
            "folder-setup-0001",
            "folder-history-0003",
            "folder-backup-0004",
            "folder-research-dev-0005",
            "folder-research-holdout-0008",
        ):
            self.assertNotIn(secret_id, resp_json)
        self.assertTrue(resp["production"]["research_folders"])
        self.assertFalse(app.strategy.children)  # Zero trading accounts active!

        # 3. Materialize & verify sanitized research-snapshot.json (zero catalog_key / crypt password).
        cfg = policy.current(app.config)
        priv = policy.materialize(app.config, cfg)
        spec = decode(read(priv / "research-snapshot.json"))
        snap_mod.ensure_sanitized_publisher_config(spec)
        raw_conf = read(priv / "research-snapshot.conf").decode("utf-8")
        self.assertNotIn("type = crypt", raw_conf)
        self.assertNotIn("password", raw_conf)

        # Redirect transport to local directory doubles and run incremental snapshot job while trading is OFF.
        dev_vault = self.base / "drive-dev-vault"
        holdout_vault = self.base / "drive-holdout-vault"
        now_ns = time.time_ns()
        _seed_minutes_ledger(
            root / "data/market-radar/minutes-v1.sqlite",
            updated_ns=now_ns - 60_000_000_000,
            retry_ns=now_ns + 600_000_000_000,
        )
        # Cutoff splits 2025-01-06 into dev and 2025-03-10 into holdout!
        spec.update(
            local_dev_dir=str(dev_vault),
            local_holdout_dir=str(holdout_vault),
            dev_cutoff_ns=1_738_368_000_000_000_000,  # 2025-02-01 UTC
        )
        write(priv / "research-snapshot.json", policy.encode(spec))
        production_jobs.research_snapshot(root)

        radar_db = root / "data/finance-state/research-snapshots/publish_watermarks.sqlite3"
        with closing(sqlite3.connect(radar_db)) as projection:
            self.assertEqual(
                projection.execute(
                    "SELECT object_id,visibility_partition FROM publish_watermarks"
                ).fetchall(),
                [("ibkr/us_equities_1m", "dev")],
            )
            if projection.execute("SELECT count(*) FROM published_sessions").fetchone()[0]:
                self.assertEqual(
                    projection.execute("SELECT DISTINCT day FROM published_sessions").fetchall(),
                    [("2025-01-06",)],
                )
        dev_tr = snap_mod.LocalDirectoryTransport(dev_vault)
        hold_tr = snap_mod.LocalDirectoryTransport(holdout_vault)
        dev_files = dev_tr.list_files("")
        hold_files = hold_tr.list_files("")
        self.assertTrue(any(f.endswith("research-dataset-manifest.v1.json") for f in dev_files))
        self.assertTrue(any(f.endswith("research-dataset-manifest.v1.json") for f in hold_files))

        manifest_rel = next(f for f in dev_files if f.endswith("research-dataset-manifest.v1.json"))
        dev_manifest = snap_mod.PublishedSnapshotManifest.decode_and_verify(
            dev_tr.get_bytes(manifest_rel)
        )
        pulled = snap_mod.pull_research_partitions(
            dev_tr,
            dev_manifest.envelope.ref,
            execution_venue="hosted_colab",
            at_ns=now_ns,
        )
        self.assertEqual(dev_manifest.frequency, "1m")
        self.assertEqual(pulled.frequency, "1m")
        self.assertEqual(len(pulled.rows), 4)
        self.assertIsInstance(pulled.rows[0]["close_px"], Decimal)

        # Holdout pull MUST be rejected!
        hold_manifest_rel = next(
            f for f in hold_files if f.endswith("research-dataset-manifest.v1.json")
        )
        hold_manifest = snap_mod.PublishedSnapshotManifest.decode_and_verify(
            hold_tr.get_bytes(hold_manifest_rel)
        )
        self.assertEqual(hold_manifest.frequency, "1m")
        with self.assertRaises(ds_mod.HoldoutContaminationError):
            snap_mod.pull_research_partitions(
                hold_tr,
                hold_manifest.envelope.ref,
                execution_venue="hosted_colab",
                at_ns=now_ns,
            )

        # Tampered partition bytes MUST fail SHA-256 verification!
        part_rel = next(f for f in dev_files if f.startswith("partitions/"))
        orig_bytes = dev_tr.get_bytes(part_rel)
        (dev_vault / part_rel).write_bytes(
            orig_bytes[:-1] + (b"0" if orig_bytes[-1:] != b"0" else b"1")
        )
        with self.assertRaises(snap_mod.RemoteSnapshotIntegrityError):
            snap_mod.pull_research_partitions(
                dev_tr,
                dev_manifest.envelope.ref,
                execution_venue="hosted_colab",
                at_ns=now_ns,
            )
        (dev_vault / part_rel).write_bytes(orig_bytes)

        # Repeated polling keeps immutable manifests stable. A later correction
        # gets a new identity while the old reference remains readable.
        production_jobs.research_snapshot(root)
        self.assertEqual(dev_files, dev_tr.list_files(""))
        self.assertEqual(hold_files, hold_tr.list_files(""))
        with closing(sqlite3.connect(root / "data/market-radar/minutes-v1.sqlite")) as db, db:
            db.execute("UPDATE jobs SET bars=replace(bars, '1500', '1501') WHERE day='2025-01-06'")
            db.execute("ALTER TABLE jobs RENAME COLUMN retry_ns TO due_ms")
            db.execute("UPDATE jobs SET due_ms=due_ms/1000000")
        production_jobs.research_snapshot(root)
        revised = snap_mod.PublishedSnapshotManifest.decode_and_verify(
            dev_tr.get_bytes("research-dataset-manifest.v1.json")
        )
        self.assertNotEqual(dev_manifest.envelope.ref.version, revised.envelope.ref.version)
        self.assertNotEqual(dev_manifest.envelope.ref.digest, revised.envelope.ref.digest)
        self.assertEqual(
            snap_mod.pull_research_partitions(
                dev_tr,
                dev_manifest.envelope.ref,
                execution_venue="hosted_colab",
                at_ns=now_ns,
            ).rows,
            pulled.rows,
        )

        # 4. Verify three-layer watermarks, filtered causes/symbols, and research_dispatcher status.
        reap_mod = import_module("fertile_finance.runtime.research.colab_reaper")
        reap_at = reap_mod.format_rfc3339_utc(int(time.time()))
        reap_mod.write_dispatcher_status_json(
            root / "run/research-dispatcher/dispatcher-status.json",
            status="idle",
            active_colab_sessions=0,
            max_colab_sessions=3,
            last_orphan_reap_at=reap_at,
            reaped_orphans=2,
            online_research_nodes=[{"node_id": "node-1", "gpu_tier": "L4"}],
            remaining_daily_cu="28.5",
        )
        detail, errors = observe(
            root / "data/market-radar",
            policy.cache_directory(app.config, cfg),
            32,
            run_dir=root / "run/production",
        )
        self.assertEqual(errors, set())
        ib_cov = detail["coverage"][0]
        self.assertEqual(ib_cov["product"], "ibkr")
        self.assertIn("latest_data_at", ib_cov)
        self.assertIn("verified_archive_at", ib_cov)
        self.assertIn("research_snapshot_at", ib_cov)
        self.assertIn("next_retry_at", ib_cov)
        self.assertEqual(ib_cov["backlog_by_cause"], {"pacing_cooldown": 1})
        self.assertEqual(ib_cov["sample_gap_symbols"], ["BBB"])  # DU123456 & password filtered!
        self.assertEqual(
            detail["research_dispatcher"],
            {
                "active_colab_sessions": 0,
                "last_orphan_reap_at": reap_at,
                "max_colab_sessions": 3,
                "online_research_nodes": 1,
                "reaped_orphans": 2,
                "status": "running",
            },
        )

        # 5. Exercise `scripts/research.py rehearse-migration` dry-run, stage, verify, switch, rollback.
        legacy_batch = self.base / "legacy-drive-batch"
        (legacy_batch / "cards").mkdir(parents=True)
        (legacy_batch / "cards/card_alpha.json").write_text(
            json.dumps(
                {
                    "card_id": "alpha-study",
                    "version": "1",
                    "title": "Synthetic Legacy Card",
                    "as_of_ns": "1736200000000000000",
                    "claims": ["momentum persistence"],
                }
            )
        )
        staged_mig = self.base / "staged-migration"
        for mig_tail, expected_status in (
            (["--source-root", str(legacy_batch), "--dry-run"], "dry_run"),
            (
                [
                    "--source-root",
                    str(legacy_batch),
                    "--stage-isolated",
                    str(staged_mig),
                    "--release-id",
                    "rel-001",
                ],
                "staged",
            ),
            (
                [
                    "--source-root",
                    str(legacy_batch),
                    "--staged-root",
                    str(staged_mig),
                    "--release-id",
                    "rel-001",
                    "--verify",
                ],
                "verified",
            ),
            (
                [
                    "--source-root",
                    str(legacy_batch),
                    "--staged-root",
                    str(staged_mig),
                    "--release-id",
                    "rel-001",
                    "--switch-pointer",
                ],
                "pointer_switched",
            ),
            (
                ["--staged-root", str(staged_mig), "--rollback"],
                "rolled_back",
            ),
        ):
            argv, env = research_cli.command(["rehearse-migration", *mig_tail])
            proc = subprocess.run(argv, env=env, capture_output=True, text=True, timeout=30)
            self.assertEqual(proc.returncode, 0, proc.stderr + proc.stdout)
            mig_report = json.loads(proc.stdout)
            self.assertEqual(mig_report["status"], expected_status)
            if expected_status in {"staged", "verified"}:
                self.assertTrue(mig_report["sha256_verified"])

    # Leave enough labelled training pairs after warmup and the late close
    # to exercise the same 85% coverage requirement as the released SDK.
    DEV_BARS = 72
    TOTAL_BARS = DEV_BARS + 6

    def seed_agent_workspace(self, workspace: Path, holdout_sink: Path):
        snap_mod = import_module("fertile_finance.data_layer.research_drive_snapshot")
        ds_mod = import_module("fertile_finance.core.research_dataset")
        obj_mod = import_module("fertile_finance.core.object_ref")

        dev_tr = snap_mod.LocalDirectoryTransport(workspace / "dev_snapshots")
        hold_tr = snap_mod.LocalDirectoryTransport(holdout_sink)
        pub = snap_mod.DriveResearchSnapshotPublisher(
            dev_transport=dev_tr,
            holdout_transport=hold_tr,
            state_dir=self.base / "agent-pub-state",
        )
        base_ns = 1_704_200_000_000_000_000
        day_ns = 86_400_000_000_000
        synth_bars = []
        prices = [Decimal(100 + i * 12) for i in range(4)]
        for t_idx in range(self.TOTAL_BARS):
            ts = base_ns + t_idx * day_ns
            # The first daily close is late. It remains available to an
            # as-of audit, but cannot enter the decision-time training panel.
            visible = ts + (60_000_000_000 if t_idx == 0 else 0)
            for a_idx, sym in enumerate(("AAA", "BBB", "CCC", "DDD")):
                drift = Decimal((t_idx * 3 + a_idx * 2) % 7 - 3) / 100
                prices[a_idx] = px = (prices[a_idx] * (1 + drift)).quantize(Decimal("0.01"))
                vol = Decimal(1000 + t_idx * 25 + a_idx * 100)
                synth_bars.append(
                    ds_mod.EquityBarRecord(
                        instrument_id=f"{sym}.XNAS",
                        listing_root=sym,
                        frequency="1d",
                        timezone="America/New_York",
                        calendar="XNYS",
                        adjustment_basis="point_in_time_split",
                        corporate_action_revision="rev-1",
                        exchange_ts_ns=ts,
                        first_available_ts_ns=visible,
                        recorded_ts_ns=visible,
                        gap_status="bar",
                        open_px=px - Decimal("0.25"),
                        high_px=px + Decimal("0.50"),
                        low_px=px - Decimal("0.50"),
                        close_px=px,
                        volume_qty=vol,
                        amount_notional=px * vol,
                    )
                )
        pub_rep = pub.publish_dataset(
            kind="dataset_bars",
            object_id="synthetic/equities_panel_1d",
            version="1.0.0",
            source="synthetic",
            license_policy=obj_mod.LicensePolicy(
                license_id="synthetic-approved",
                cross_device=True,
                hosted_colab=True,
                display_allowed=True,
                derive_allowed=True,
                expires_at_ns=4_102_444_800 * 10**9,
            ),
            dev_cutoff_ns=base_ns + (self.DEV_BARS - 1) * day_ns,
            rows=synth_bars,
            frequency="1d",
            export_target="hosted_colab",
            created_at_ns=base_ns + self.TOTAL_BARS * day_ns,
        )
        return pub_rep

    def test_phases_c_and_d_agent_cli_policy_and_factor_reuse(self) -> None:
        sdk_mod = import_module("fertile_finance.runtime.research.agent_sdk")
        pol_mod = import_module("fertile_finance.runtime.research.policy_grant")
        obj_mod = import_module("fertile_finance.core.object_ref")
        base_ns = 1_704_200_000_000_000_000
        day_ns = 86_400_000_000_000
        workspace = self.base / "agent-workspace"
        holdout_sink = self.base / "agent-holdout-isolated"
        pub_rep = self.seed_agent_workspace(workspace, holdout_sink)
        assert pub_rep.dev_manifest is not None
        bars_uri = pub_rep.dev_manifest.envelope.ref.canonical_uri
        sdk_mod.ResearchAgentSDK(workspace)

        # 1. Exercise unified `scripts/research.py` Agent CLI across discovery, sampling, template, estimate, validate, submit, track, pause, resume, execute, results, lineage, and reuse!
        def run_agent_cli(*cli_args: str) -> tuple[int, dict]:
            argv, env = research_cli.command(["--workspace", str(workspace), *cli_args])
            res = subprocess.run(argv, env=env, capture_output=True, text=True, timeout=45)
            self.assertTrue(res.stdout, res.stderr)
            return res.returncode, json.loads(res.stdout)

        rc, cat = run_agent_cli("catalog", "--category", "bars")
        self.assertEqual(rc, 0)
        self.assertTrue(cat["ok"])
        self.assertGreaterEqual(len(cat["data"]["items"]), 1)

        rc, cov = run_agent_cli("coverage", "--category", "bars")
        self.assertEqual(rc, 0)
        self.assertTrue(cov["ok"])

        rc, smp = run_agent_cli(
            "sample",
            "--ref",
            bars_uri,
            "--as-of-ns",
            str(base_ns + (self.TOTAL_BARS - 1) * day_ns),
            "--limit",
            "5",
        )
        self.assertEqual(rc, 0, json.dumps(smp))
        self.assertTrue(smp["ok"])
        self.assertGreater(len(smp["data"]["rows"]), 0)

        # Holdout partition sample via CLI MUST be refused!
        rc_hold, smp_hold = run_agent_cli(
            "sample",
            "--ref",
            bars_uri,
            "--as-of-ns",
            str(base_ns + (self.TOTAL_BARS - 1) * day_ns),
            "--partition",
            "holdout",
        )
        self.assertNotEqual(rc_hold, 0)
        self.assertFalse(smp_hold["ok"])

        rc, cap = run_agent_cli("capacity")
        self.assertEqual(rc, 0)
        self.assertTrue(cap["ok"])

        # Build & execute Phase D closed-loop chain:
        # 2x factor_mining -> deep_learning_factor (forward + backprop) -> factor_correlation -> factor_combination_search reuse!
        now_ts = int(time.time())
        policy_file = self.base / "agent-policy.json"
        policy_obj = pol_mod.PolicyGrantV1(
            schema="study-policy-grant.v1",
            policy_id="e2e-closed-loop-policy",
            allowed_schemas=("research.v2", "research.v3", "research.v4"),
            allowed_task_types=(
                "factor_mining",
                "factor_correlation",
                "deep_learning_factor",
                "factor_combination_search",
            ),
            role="controller",
            trusted_submitters=("research_orchestrator",),
            allowed_matrix_layouts=(
                "panel_chunked",
                "time_major",
                "asset_major",
                "symmetric_tiles",
            ),
            allowed_dataset_prefixes=("synthetic/", "panels/", "models/", "factors/", "corr/"),
            require_hosted_colab_license=True,
            allowed_gpu_tiers=("T4", "L4", "A100", "H100"),
            input_root_folder_id="local-research-in-root",
            output_root_folder_id="local-research-out-root",
            max_concurrent_sessions=4,
            max_parallel_shards=8,
            max_daily_gpu_seconds=7200,
            max_daily_compute_units="40.0",
            max_study_wall_seconds=3600,
            issued_at=now_ts - 1,
            expires_at=now_ts + 7200,
            revoked=False,
        )
        write(policy_file, json.dumps(policy_obj.to_dict(), sort_keys=True).encode("utf-8"))

        gpu_seconds, units = 0, Decimal("0")

        def check_settlement(submission, execution):
            nonlocal gpu_seconds, units
            self.assertEqual(execution["status"], "verified_complete")
            with closing(
                pol_mod.PolicyGrantLedger(workspace / "private_state/derived_grants.sqlite")
            ) as ledger:
                if hasattr(sdk_mod.ResearchAgentSDK, "_settle"):
                    # The SDK settles even a CPU receipt. Compare the actual
                    # charge, without overwriting it with a second settlement.
                    receipt = execution["data"]["result_manifest"]
                    if receipt["allocated_tier"] != "CPU":
                        gpu_seconds += receipt["wall_seconds"]
                    units += Decimal(receipt["compute_units_charged"])
                else:
                    # The original controller releases this drill's reservation.
                    ledger.settle_charge(
                        submission["data"]["derived_grant_id"],
                        actual_gpu_seconds=0,
                        actual_compute_units="0",
                    )
                self.assertEqual(
                    ledger.rolling_usage(policy_obj.policy_id, now_ts=int(time.time())),
                    (gpu_seconds, units, 0),
                )

        emitted_chain: list[dict] = []
        for idx, (task_type, slug) in enumerate(
            (
                ("factor_mining", "momo-a"),
                ("factor_mining", "reversion-b"),
                ("deep_learning_factor", "dl-net"),
                ("factor_correlation", "ic-corr"),
            ),
            start=1,
        ):
            rc, tmpl = run_agent_cli(
                "--policy-grant",
                str(policy_file),
                "template",
                "--task-type",
                task_type,
                "--research-id",
                f"e2e-{slug}",
                "--request-id",
                f"req-{idx:03d}",
            )
            self.assertEqual(rc, 0, json.dumps(tmpl))
            if hasattr(sdk_mod, "decision_grid"):
                self.assertEqual(
                    tmpl["data"]["plan"]["windows"]["train"]["start_ns"], str(base_ns + day_ns)
                )
            plan_path = self.base / f"plan-{slug}.json"
            tmpl["data"]["plan"]["budget"]["expires_at"] = now_ts + 3600
            plan_path.write_text(json.dumps(tmpl["data"]["plan"], sort_keys=True))

            rc, est = run_agent_cli("estimate", "--plan-file", str(plan_path))
            self.assertEqual(rc, 0)
            self.assertTrue(est["ok"])

            rc, val = run_agent_cli(
                "--policy-grant", str(policy_file), "validate", "--plan-file", str(plan_path)
            )
            self.assertEqual(rc, 0)
            self.assertTrue(val["ok"])

            rc, sub = run_agent_cli(
                "--policy-grant",
                str(policy_file),
                "submit",
                "--plan-file",
                str(plan_path),
                "--mode",
                "publish",
            )
            self.assertEqual(rc, 0, sub)
            self.assertTrue(sub["data"]["derived_grant_id"])
            plan_digest = sub["data"]["digest"]

            if idx == 1:
                rc, paused = run_agent_cli("pause", "--plan", plan_digest, "--reason", "drill")
                self.assertEqual(rc, 0)
                self.assertEqual(paused["status"], "paused")
                rc, resumed = run_agent_cli("resume", "--plan", plan_digest)
                self.assertEqual(rc, 0)
                self.assertEqual(resumed["status"], "published")

            rc, exe = run_agent_cli(
                "--policy-grant", str(policy_file), "execute", "--plan", plan_digest
            )
            self.assertEqual(rc, 0, json.dumps(exe))
            self.assertTrue(exe["ok"])
            emitted = exe["data"]["emitted_refs"]
            self.assertGreaterEqual(len(emitted), 1)
            self.assertTrue(exe["data"]["ephemeral_cleaned_verified"])
            emitted_chain.extend(emitted)
            check_settlement(sub, exe)

        # Follow-up reuse into factor_combination_search + lineage traversal!
        reuse_plan_file = self.base / "plan-reuse-combo.json"
        rc, reused = run_agent_cli(
            "reuse",
            "--upstream",
            "req-001",
            "--upstream",
            "req-002",
            "--upstream",
            "req-003",
            "--upstream",
            "req-004",
            "--next-task",
            "factor_combination_search",
            "--output-file",
            str(reuse_plan_file),
        )
        self.assertEqual(rc, 0, json.dumps(reused))
        self.assertTrue(reused["ok"])
        pinned = reused["data"]["plan"]
        self.assertIn(pub_rep.dev_manifest.envelope.ref.to_dict(), pinned["dataset_refs"])
        for key in ("factor_refs", "model_refs", "corr_matrix_refs"):
            self.assertTrue(pinned[key])
            for ref in pinned[key]:
                self.assertIn(ref, emitted_chain)
        pinned["budget"]["expires_at"] = now_ts + 3600
        if hasattr(sdk_mod, "_kernel_requirements"):
            # Exercise the current SDK's weight check before publishing. This
            # small synthetic panel needs an explicit feasible search budget.
            pinned["constraints"]["max_single_weight"] = "0.01"
            reuse_plan_file.write_text(json.dumps(pinned, sort_keys=True))
            rc, invalid = run_agent_cli(
                "--policy-grant", str(policy_file), "validate", "--plan-file", str(reuse_plan_file)
            )
            self.assertNotEqual(rc, 0)
            self.assertFalse(invalid["ok"])
            self.assertIn("weight bounds", json.dumps(invalid))
            pinned["constraints"].update(max_single_weight="0.70", max_turnover="1.50")
        reuse_plan_file.write_text(json.dumps(pinned, sort_keys=True))
        rc, sub_combo = run_agent_cli(
            "--policy-grant",
            str(policy_file),
            "submit",
            "--plan-file",
            str(reuse_plan_file),
            "--mode",
            "publish",
        )
        self.assertEqual(rc, 0)
        rc, exe_combo = run_agent_cli(
            "--policy-grant",
            str(policy_file),
            "execute",
            "--plan",
            sub_combo["data"]["digest"],
        )
        self.assertEqual(rc, 0, json.dumps(exe_combo))
        self.assertTrue(exe_combo["data"]["ephemeral_cleaned_verified"])
        check_settlement(sub_combo, exe_combo)
        combo_ref = obj_mod.ObjectRef.from_dict(exe_combo["data"]["emitted_refs"][0]).canonical_uri

        rc, lin = run_agent_cli("lineage", "--ref", combo_ref, "--direction", "both")
        self.assertEqual(rc, 0)
        self.assertTrue(lin["ok"])
        rc, out_res = run_agent_cli("results", "--plan", sub_combo["data"]["digest"])
        self.assertEqual(rc, 0)
        self.assertTrue(out_res["ok"])
        rc, fac_res = run_agent_cli("factors")
        self.assertEqual(rc, 0)
        self.assertTrue(fac_res["ok"])

    def test_phase_c_colab_dispatcher(self) -> None:
        import threading
        from fertile_finance.core import study_v4 as v4_mod
        from fertile_finance.runtime.research import colab_bootstrap as boot_mod
        from fertile_finance.runtime.research import colab_dispatcher as disp_mod
        from fertile_finance.runtime.research.policy_grant import PolicyGrantV1

        workspace = self.base / "colab-workspace"
        self.seed_agent_workspace(workspace, self.base / "colab-holdout")
        now_ts = 1_800_000_000
        policy_file = self.base / "colab-policy.json"
        grant = PolicyGrantV1(
            schema="study-policy-grant.v1",
            policy_id="dispatch-policy",
            role="controller",
            trusted_submitters=("local_admin",),
            allowed_schemas=("research.v4",),
            allowed_task_types=("factor_mining",),
            allowed_matrix_layouts=("panel_chunked",),
            max_parallel_shards=2,
            allowed_dataset_prefixes=("synthetic/",),
            require_hosted_colab_license=True,
            input_root_folder_id="local-research-in-root",
            output_root_folder_id="local-research-out-root",
            allowed_gpu_tiers=("T4", "L4"),
            max_concurrent_sessions=2,
            max_study_wall_seconds=1800,
            max_daily_gpu_seconds=7200,
            max_daily_compute_units="40.0",
            issued_at=now_ts - 1,
            expires_at=now_ts + 7200,
            revoked=False,
        )
        write(policy_file, json.dumps(grant.to_dict()).encode())
        disp_root = self.base / "prod-dispatcher"
        research_in_dir = disp_root / "research-in"
        research_out_dir = disp_root / "research-out"
        dev_data_dir = workspace / "dev_snapshots"
        research_in_dir.mkdir(parents=True, mode=0o700)
        research_out_dir.mkdir(parents=True, mode=0o700)
        health_json = disp_root / "run/production/research-health.json"
        health_json.parent.mkdir(parents=True, mode=0o700)

        # Stage a 2-shard `research.v4` plan in `research-in/plans/`.
        argv, env = research_cli.command(
            [
                "--workspace",
                str(workspace),
                "--policy-grant",
                str(policy_file),
                "template",
                "--task-type",
                "factor_mining",
                "--venue",
                "hosted_colab",
                "--research-id",
                "colab-parallel-mining",
                "--request-id",
                "colab-001",
            ]
        )
        result = subprocess.run(argv, env=env, capture_output=True, text=True, timeout=45)
        self.assertEqual(result.returncode, 0, result.stderr + result.stdout)
        plan_dict = json.loads(result.stdout)["data"]["plan"]
        plan_dict["matrix_mode"]["max_parallel_shards"] = 2
        plan_dict["compute"] = "gpu_only"
        plan_dict["budget"]["expires_at"] = now_ts + 3600
        plan_dict["gpu_policy"].update(estimated_vram_mb=3072, preferred_tiers=["T4", "L4"])
        compiled_v4 = v4_mod.StudyRequestV4.from_dict(plan_dict)
        plans = research_in_dir / "plans"
        plans.mkdir(mode=0o700)
        (plans / f"{compiled_v4.key}.json").write_bytes(compiled_v4.canonical_bytes())

        disp_cfg_path = disp_root / "secrets/research-dispatcher.json"
        disp_cfg_path.parent.mkdir(parents=True, mode=0o700)
        write(
            disp_cfg_path,
            json.dumps(
                {
                    "schema": "production-research-dispatcher.v1",
                    "fertile_root": str(disp_root),
                    "state_root": str(disp_root / "data/research-dispatcher"),
                    "status_dir": str(disp_root / "run/research-dispatcher"),
                    "health_status_file": str(health_json),
                    "local_research_in": str(research_in_dir),
                    "local_research_out": str(research_out_dir),
                    "local_dev_data": str(dev_data_dir),
                    "dev_folder_id": "local-dev-snapshot-root",
                    "colab_account_email": "research-bot@example.test",
                    "policy_grant_file": str(policy_file),
                    "max_concurrent_sessions": 2,
                    "cu_budget_limit": "40.0",
                    "required_packages": ["numpy"],
                },
                sort_keys=True,
            ).encode("utf-8"),
        )

        from fertile_finance.runtime.research.colab_reaper import ColabSessionLedger

        fake_colab = FakeColabCliDouble()
        # A name alone cannot establish ownership. Record our expired lease and
        # the interactive notebook which was present before the allocation.
        fake_colab.seed_session("m-s-user-notebook", "interactive-analysis", "T4")
        orphan = "research-deadbeefcafebabe"
        with closing(
            ColabSessionLedger(
                disp_root / "data/research-dispatcher/colab_sessions.sqlite",
                max_concurrent_sessions=2,
                cu_budget_limit="40.0",
            )
        ) as ledger:
            ledger.reserve_session(
                session_name=orphan,
                account_digest=fake_colab.account_digest,
                plan_digest=compiled_v4.key,
                shard_id="0",
                allocated_tier="L4",
                estimated_vram_mb=3072,
                reserved_cu="1.0",
                lease_expires_at=now_ts - 1,
                pre_existing_endpoints=tuple(fake_colab.sessions),
                now_ts=now_ts - 120,
            )
            ledger.bind_endpoint_and_state(
                orphan, endpoint="m-s-leaked-orphan", lifecycle_state="running", now_ts=now_ts - 119
            )
        fake_colab.seed_session("m-s-leaked-orphan", orphan, "L4")

        def sim_probe(session_name, tier):
            return boot_mod.HostProbeReport(
                python_version="3.12.7",
                cuda_driver_version="550.90.07",
                cuda_runtime_version="12.4",
                gpu_model=f"NVIDIA {tier}",
                compute_capability="sm_75" if tier == "T4" else "sm_89",
                total_vram_mb=15_360,
                free_vram_mb=14_000,
                total_disk_mb=102_400,
                free_disk_mb=60_000,
                preinstalled_packages={"numpy": "2.1.0"},
            )

        # (a) When production health guard reports ingest backlog tripped:
        #     orphan reaper STILL reaps `research-deadbeefcafebabe` (leaving `interactive-analysis` untouched!),
        #     and `ParallelColabDispatcher` allocates ZERO new Colab sessions!
        write(
            health_json,
            json.dumps(
                {
                    "healthy": False,
                    "ingest_backlog_count": 120,
                    "ingest_backlog_tripped": True,
                    "trading_health_alert": False,
                    "observed_at": now_ts,
                    "reason": "ingest_backlog_high",
                }
            ).encode("utf-8"),
        )
        with patch.dict(
            os.environ, {"FERTILE_ROOT": str(disp_root), "PATH": os.defpath}, clear=True
        ):
            paused_pass = prd.run_once(
                disp_cfg_path,
                colab_cli_override=fake_colab,
                simulated_host_probe=sim_probe,
                pip_installer=lambda *a, **k: (),
                now_ts=now_ts,
            )
        self.assertIn(orphan, paused_pass["reaped_sessions"])
        self.assertIn("m-s-user-notebook", fake_colab.sessions)
        self.assertEqual(fake_colab.created_names, [])
        self.assertEqual(paused_pass["outcomes"][0]["status"], "paused_production_health_guard")

        # (b) Pre-claim shard 0 on `research-out` as a 24h node BEFORE Colab wakes up!
        snap_mod = import_module("fertile_finance.data_layer.research_drive_snapshot")
        out_tr = snap_mod.LocalDirectoryTransport(research_out_dir)
        shards = disp_mod.split_v4_plan_into_shards(compiled_v4, max_shards_override=2)
        self.assertEqual(len(shards), 2)
        arb = disp_mod.ShardLeaseArbitrator(out_tr)
        node_claim = arb.try_claim_shard(
            shards[0],
            claimant_kind="research_node_24h",
            claimant_id="home-gpu-node-1",
            lease_ttl_seconds=60,
            plan_expires_at=compiled_v4.expires_at,
            now_ts=now_ts,
        )
        self.assertTrue(node_claim.acquired)

        # Restore healthy production signal: Colab MUST skip shard 0 (claimed by 24h node, allocating only 1 session for shard 1)
        # and destroy the runtime immediately in `finally`!
        write(
            health_json,
            json.dumps(
                {
                    "healthy": True,
                    "ingest_backlog_count": 0,
                    "ingest_backlog_tripped": False,
                    "trading_health_alert": False,
                    "observed_at": now_ts + 5,
                    "reason": "ok",
                }
            ).encode("utf-8"),
        )
        with patch.dict(
            os.environ, {"FERTILE_ROOT": str(disp_root), "PATH": os.defpath}, clear=True
        ):
            partial_pass = prd.run_once(
                disp_cfg_path,
                colab_cli_override=fake_colab,
                simulated_host_probe=sim_probe,
                pip_installer=lambda *a, **k: (),
                now_ts=now_ts + 5,
            )
        self.assertEqual(partial_pass["outcomes"][0]["colab_sessions_allocated"], 1)
        self.assertEqual(partial_pass["outcomes"][0]["status"], "monitoring_24h_node_leases")
        self.assertEqual(
            list(fake_colab.sessions), ["m-s-user-notebook"]
        )  # Teardown ran in finally!

        # (c) Advance past the 24h node's expired lease (`now_ts + 120`) -> Colab takes over shard 0 via failover,
        #     completes & merges both shards, and tears down cleanly!
        write(
            health_json,
            json.dumps(
                {
                    "healthy": True,
                    "ingest_backlog_count": 0,
                    "ingest_backlog_tripped": False,
                    "trading_health_alert": False,
                    "observed_at": now_ts + 120,
                    "reason": "ok",
                }
            ).encode("utf-8"),
        )
        with patch.dict(
            os.environ, {"FERTILE_ROOT": str(disp_root), "PATH": os.defpath}, clear=True
        ):
            final_pass = prd.run_once(
                disp_cfg_path,
                colab_cli_override=fake_colab,
                simulated_host_probe=sim_probe,
                pip_installer=lambda *a, **k: (),
                now_ts=now_ts + 120,
            )
        self.assertEqual(final_pass["outcomes"][0]["status"], "verified_complete")
        self.assertEqual(final_pass["outcomes"][0]["completed_shards"], 2)
        self.assertEqual(list(fake_colab.sessions), ["m-s-user-notebook"])

        self.assertEqual(final_pass["outcomes"][0]["colab_sessions_allocated"], 1)
        self.assertEqual(len(fake_colab.executed), 2)
        self.assertFalse(any((disp_root / "data/research-dispatcher/scratch").iterdir()))

        # A fresh plan must actually run both sessions concurrently. The old result
        # is re-read without a second allocation or repeated acceptance.
        plan_dict.update(request_id="colab-002", research_id="colab-concurrent")
        fresh = v4_mod.StudyRequestV4.from_dict(plan_dict)
        (plans / f"{fresh.key}.json").write_bytes(fresh.canonical_bytes())
        (plans / "000-invalid.json").write_text("{}")
        local = dict(plan_dict, request_id="local-001", execution_venue="local_worker")
        local_plan = v4_mod.StudyRequestV4.from_dict(local)
        (plans / f"{local_plan.key}.json").write_bytes(local_plan.canonical_bytes())
        fake_colab.parallel = threading.Barrier(2)
        with patch.dict(
            os.environ, {"FERTILE_ROOT": str(disp_root), "PATH": os.defpath}, clear=True
        ):
            parallel = prd.run_once(
                disp_cfg_path,
                colab_cli_override=fake_colab,
                simulated_host_probe=sim_probe,
                now_ts=now_ts + 125,
            )
        self.assertEqual(parallel["skipped_plans"], 2)
        by_plan = {o["plan_digest"]: o for o in parallel["outcomes"]}
        self.assertEqual(by_plan[compiled_v4.key]["colab_sessions_allocated"], 0)
        self.assertEqual(by_plan[fresh.key]["status"], "verified_complete")
        self.assertEqual(by_plan[fresh.key]["colab_sessions_allocated"], 2)
        self.assertCountEqual(fake_colab.created_names, fake_colab.executed)
        self.assertEqual(list(fake_colab.sessions), ["m-s-user-notebook"])
        self.assertFalse(any((disp_root / "data/research-dispatcher/scratch").iterdir()))

    def test_phase_e_dual_channel_isolation_subaccount_coordination_and_restart_safety(
        self,
    ) -> None:
        sc_mod = import_module("fertile_finance.runtime.subaccount_coordinator")
        sr_mod = import_module("fertile_finance.runtime.subaccount_risk")

        # 1. Host dual-channel Paper (4002/4003) + Live (4001/4004) profile isolation via Console!
        root = self.base / "exec-host"
        for sub in ("run", "config", "data/replay"):
            (root / sub).mkdir(parents=True, mode=0o700)
        (root / "run/control.lock").touch(mode=0o600)
        (root / "config/runtime.env").write_text(
            "FERTILE_MARKET_SOURCE=replay\nFERTILE_ENABLE_STRATEGY_SYNC=0\n"
        )
        secrets_dir = private_dir(root / "secrets")
        tty = StringIO()
        tty.isatty = lambda: True  # type: ignore[attr-defined]
        initialize(secrets_dir, "initialize", tty)
        key = admin_token(secrets_dir)
        release = root / "releases" / ("e" * 40)
        release.mkdir(parents=True)
        (release / "fertile").symlink_to(REPO)
        (release / "finance").symlink_to(REPO / "finance")
        app = Console(root, release)
        self.addCleanup(app.strategy.stop)
        session = app.authenticate("login", key)

        paper_acct = "DU" + "770011"
        live_acct = "U" + "880022"
        app.dispatch(
            "ibkr-channel",
            {
                "channel": "paper",
                "value": {
                    "mode": "paper",
                    "account": paper_acct,
                    "username": "paper_trader_login",
                    "password": "synthetic-paper-pass",
                },
            },
            app.config.revision(),
            session,
        )
        # Reusing the same IBKR username on Live MUST be refused!
        with self.assertRaises(Exception):
            app.dispatch(
                "ibkr-channel",
                {
                    "channel": "live",
                    "value": {
                        "mode": "live",
                        "account": live_acct,
                        "username": "paper_trader_login",
                        "password": "synthetic-live-pass",
                    },
                },
                app.config.revision(),
                session,
            )
        # Distinct IBKR username succeeds, and BOTH channels stay disarmed by default!
        st = app.dispatch(
            "ibkr-channel",
            {
                "channel": "live",
                "value": {
                    "mode": "live",
                    "account": live_acct,
                    "username": "live_dedicated_login",
                    "password": "synthetic-live-pass",
                },
            },
            app.config.revision(),
            session,
        )["status"]
        self.assertFalse(st["channels"]["paper"]["armed"])
        self.assertFalse(st["channels"]["live"]["armed"])
        self.assertEqual(st["channels"]["paper"]["marketReadOnlyPort"], 4002)
        self.assertEqual(st["channels"]["paper"]["executionPort"], 4003)
        self.assertEqual(st["channels"]["live"]["marketReadOnlyPort"], 4001)
        self.assertEqual(st["channels"]["live"]["executionPort"], 4004)

        # Arming Live channel requires probe + admin key re-verification + confirm="LIVE",
        # and restart (`Strategy.resume()`) MUST immediately disarm it!
        app.dispatch("probe-channel", {"channel": "live"}, app.config.revision(), session)
        armed = app.dispatch(
            "arm-channel-orders",
            {
                "channel": "live",
                "account": live_acct,
                "confirm": "LIVE",
                "duration_seconds": 1800,
                "key": key,
            },
            app.config.revision(),
            session,
        )["status"]
        self.assertTrue(armed["channels"]["live"]["armed"])
        app.strategy.resume()
        self.assertFalse(app.strategy.status()["channels"]["live"]["armed"])

        # 2. Multi-Sub-Account Execution Coordinator (`SubAccountCoordinator`) invariants on Paper & Live!
        def make_risk_profile(profile_id: str, cap: str):
            return sr_mod.RiskProfile(
                risk_profile_id=profile_id,
                version=1,
                max_order_notional=min(Decimal("10000"), Decimal(cap)),
                max_gross_exposure=cap,
                max_daily_buy_notional=cap,
                max_daily_orders=100,
                max_daily_loss="15000",
                max_drawdown_bps="1500",
                max_quote_age_ns=5_000_000_000,
                max_signal_age_ns=60_000_000_000,
                max_symbol_notional=cap,
            )

        now_ns = 1_740_000_000_000_000_000
        paper_db = app.strategy.subaccounts.ledger_path("paper")
        paper_adapter = sc_mod.IsolatedBrokerTestDouble(
            account_id="paper_main",
            environment="paper",
            venue_name="ibkr_paper",
            read_only_market_gateway=True,
        )
        quotes_t1: dict[str, Any] = {}
        for sym, bid, ask in (("AAPL.XNAS", "200.00", "200.10"), ("MSFT.XNAS", "400.00", "400.20")):
            q = sc_mod.QuoteSnapshot(
                symbol=sym,
                bid=bid,
                ask=ask,
                bid_size=500,
                ask_size=500,
                observed_ns=now_ns,
            )
            paper_adapter.set_quote(q)
            quotes_t1[sym] = q

        strat_a_digest = "a" * 64
        strat_b_digest = "b" * 64
        strat_c_digest = "c" * 64

        with sc_mod.SubAccountCoordinator(paper_db) as coord:
            ent = coord.register_entity_account(
                "paper_main",
                environment="paper",
                currency="USD",
                verified_capital="100000.00",
                venue="ibkr_paper",
                now_ns=now_ns,
            )
            # Default strictly non-executing!
            self.assertFalse(ent.execution_enabled)
            coord.attach_venue_adapter("paper_main", paper_adapter)
            with self.assertRaises(sr_mod.DominanceViolationError):
                coord.bind_entity_risk_profile(
                    "paper_main", make_risk_profile("over_cap", "400000"), now_ns=now_ns
                )
            coord.bind_entity_risk_profile(
                "paper_main", make_risk_profile("ent_risk_v1", "100000.00"), now_ns=now_ns
            )
            allocations = {"sub_alpha": "60000.00", "sub_beta": "30000.00"}

            for sub_id, strat_id, dig in (
                ("sub_alpha", "momo_alpha", strat_a_digest),
                ("sub_beta", "val_beta", strat_b_digest),
            ):
                sub = coord.register_sub_account(
                    "paper_main", sub_id, allocated_capital=allocations[sub_id], now_ns=now_ns
                )
                self.assertFalse(sub.execution_enabled)
                self.assertFalse(sub.sub_accounts[sub_id].execution_enabled)
                with self.assertRaises(sr_mod.DominanceViolationError):
                    coord.bind_subaccount_risk_profile(
                        "paper_main",
                        sub_id,
                        make_risk_profile(f"{sub_id}_over", "110000"),
                        now_ns=now_ns,
                    )
                coord.bind_subaccount_risk_profile(
                    "paper_main",
                    sub_id,
                    make_risk_profile(f"{sub_id}_risk", allocations[sub_id]),
                    now_ns=now_ns,
                )
                coord.bind_initial_strategy(
                    "paper_main",
                    sub_id,
                    strategy_id=strat_id,
                    strategy_version="1.0.0",
                    strategy_digest=dig,
                    now_ns=now_ns,
                )
            ledger_mod = import_module("fertile_finance.domain.subaccount_ledger")
            with self.assertRaises(ledger_mod.OverAllocationError):
                coord.allocate_fixed(
                    "paper_main", {"sub_alpha": "60000.00", "sub_beta": "40000.01"}, now_ns=now_ns
                )
            ledger = coord.allocate_fixed("paper_main", allocations, now_ns=now_ns)
            for sub_id, amount in allocations.items():
                self.assertEqual(ledger.sub_accounts[sub_id].allocated_capital, Decimal(amount))
            self.assertEqual(ledger.unallocated_cash, Decimal("10000.00"))
            coord.record_preflight_check(
                "paper_main",
                passed=True,
                preflight_digest="d" * 64,
                now_ns=now_ns,
            )
            coord.set_entity_execution_mode("paper_main", "execution_enabled", now_ns=now_ns)
            coord.set_subaccount_execution_mode(
                "paper_main", "sub_alpha", "execution_enabled", now_ns=now_ns
            )
            coord.set_subaccount_execution_mode(
                "paper_main", "sub_beta", "execution_enabled", now_ns=now_ns
            )

            # Both signals must be newer than the binding and execution switches.
            now_ns += 1_000_000
            # (a) Both children buying the same stock should produce one 30-share order.
            cyc1 = coord.coordinate_cycle(
                "paper_main",
                [
                    sc_mod.SubAccountTargetIntent(
                        sub_account_id="sub_alpha",
                        symbol="AAPL.XNAS",
                        target_shares=10,
                        signal_ts_ns=now_ns - 1000,
                        reference_price="200.10",
                    ),
                    sc_mod.SubAccountTargetIntent(
                        sub_account_id="sub_beta",
                        symbol="AAPL.XNAS",
                        target_shares=20,
                        signal_ts_ns=now_ns - 1000,
                        reference_price="200.10",
                    ),
                ],
                quotes_t1,
                cycle_id="cycle-same-dir",
                now_ns=now_ns,
            )
            self.assertEqual(cyc1.submitted_broker_order_count, 1)
            self.assertEqual(len(cyc1.parent_orders), 1)
            parent_order = cyc1.parent_orders[0]
            self.assertEqual(parent_order.total_quantity, 30)

            # Partial fill (15 shares) + remaining fill (15 shares) with $1.00 total fee -> exact whole-share & cent apportionment!
            f1 = coord.handle_broker_fill(
                "paper_main",
                sc_mod.BrokerFillFact(
                    broker_fill_id="fill-aapl-1",
                    symbol="AAPL.XNAS",
                    side="buy",
                    filled_quantity=15,
                    fill_price="200.05",
                    at_ms=now_ns // 1_000_000,
                    broker_fee="0.50",
                    tracking_id=parent_order.parent_tracking_id,
                    broker_order_id=parent_order.broker_order_id or "brk-1",
                ),
                now_ns=now_ns + 1000,
            )
            f2 = coord.handle_broker_fill(
                "paper_main",
                sc_mod.BrokerFillFact(
                    broker_fill_id="fill-aapl-2",
                    symbol="AAPL.XNAS",
                    side="buy",
                    filled_quantity=15,
                    fill_price="200.05",
                    at_ms=(now_ns // 1_000_000) + 1,
                    broker_fee="0.50",
                    tracking_id=parent_order.parent_tracking_id,
                    broker_order_id=parent_order.broker_order_id or "brk-1",
                ),
                now_ns=now_ns + 2000,
            )
            total_child_shares = sum(c.filled_shares for c in (*f1.allocations, *f2.allocations))
            total_child_fees = sum(
                (c.apportioned_fee for c in (*f1.allocations, *f2.allocations)),
                Decimal("0"),
            )
            self.assertEqual(total_child_shares, 30)
            self.assertEqual(total_child_fees, Decimal("1.00"))

            # (b) Same-symbol OPPOSITE-DIRECTION conflict in the same cycle (sub_alpha SELL to 5, sub_beta BUY to 25) -> DEFERRED!
            now_ns_2 = now_ns + 10_000_000_000
            quotes_t2: dict[str, Any] = {}
            for sym, bid, ask in (("AAPL.XNAS", "200.00", "200.10"), ("MSFT.XNAS", "400.00", "400.20")):
                q2 = sc_mod.QuoteSnapshot(
                    symbol=sym,
                    bid=bid,
                    ask=ask,
                    bid_size=500,
                    ask_size=500,
                    observed_ns=now_ns_2,
                )
                paper_adapter.set_quote(q2)
                quotes_t2[sym] = q2
            cyc2 = coord.coordinate_cycle(
                "paper_main",
                [
                    sc_mod.SubAccountTargetIntent(
                        sub_account_id="sub_alpha",
                        symbol="AAPL.XNAS",
                        target_shares=5,
                        signal_ts_ns=now_ns_2 - 500,
                        reference_price="200.00",
                    ),
                    sc_mod.SubAccountTargetIntent(
                        sub_account_id="sub_beta",
                        symbol="AAPL.XNAS",
                        target_shares=25,
                        signal_ts_ns=now_ns_2 - 500,
                        reference_price="200.10",
                    ),
                ],
                quotes_t2,
                cycle_id="cycle-opp-dir",
                now_ns=now_ns_2,
            )
            self.assertEqual(cyc2.submitted_broker_order_count, 0)
            self.assertTrue(
                all("conflict" in o.reason or o.outcome == "deferred" for o in cyc2.outcomes)
            )

            # (c) Unknown external broker fill without tracking_id -> external_unassigned + symbol quarantine on MSFT.XNAS only!
            ext = coord.handle_broker_fill(
                "paper_main",
                sc_mod.BrokerFillFact(
                    broker_fill_id="fill-ext-msft",
                    symbol="MSFT.XNAS",
                    side="buy",
                    filled_quantity=7,
                    fill_price="400.10",
                    at_ms=(now_ns_2 // 1_000_000) + 5,
                    broker_fee="0.35",
                    tracking_id=None,
                    broker_order_id="manual-tws-999",
                ),
                now_ns=now_ns_2 + 5000,
            )
            self.assertEqual(ext.attribution_source, "external_unassigned")
            q_row = coord.risk_engine._conn.execute(
                "SELECT active FROM symbol_quarantine_fences WHERE account_id='paper_main' AND instrument_symbol='MSFT.XNAS'"
            ).fetchone()
            self.assertEqual(q_row[0], 1)

            # (d) Safe Strategy Switch FSM on sub_alpha (retain_legacy vs transfer_to_new_binding)!
            sw = coord.begin_strategy_switch(
                "paper_main",
                "sub_alpha",
                new_strategy_id="momo_alpha_v2",
                new_strategy_version="2.0.0",
                new_strategy_digest=strat_c_digest,
                operator="admin_op",
                now_ns=now_ns_2 + 10_000,
            )
            self.assertEqual(sw.switch_state, "awaiting_handoff")
            done_sw = coord.complete_strategy_switch(
                "paper_main",
                "sub_alpha",
                handoff_mode="transfer_to_new_binding",
                operator="admin_op",
                now_ns=now_ns_2 + 20_000,
            )
            self.assertEqual(done_sw.switch_state, "steady")

        # (e) Re-opening coordinator on simulated service restart resets all execution_enabled flags back to 0 / signal_only!
        with sc_mod.SubAccountCoordinator(paper_db, reset_execution_on_startup=True) as restarted:
            ent_row = restarted.risk_engine._conn.execute(
                "SELECT execution_enabled FROM entity_accounts WHERE account_id='paper_main'"
            ).fetchone()
            bind_row = restarted.risk_engine._conn.execute(
                "SELECT execution_mode FROM subaccount_strategy_bindings WHERE account_id='paper_main' AND sub_account_id='sub_beta'"
            ).fetchone()
            self.assertEqual(ent_row[0], 0)
            self.assertEqual(bind_row[0], "signal_only")


if __name__ == "__main__":
    unittest.main(verbosity=2)
