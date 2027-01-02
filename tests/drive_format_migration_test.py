"""Comprehensive CI suite for Drive remote format upgrade, fresh-host phased migration,
encrypted config pubkey upgrade & recovery, fault injection, rollback protection, and
release gate enforcement (#311).

Exercises real `rclone` local-backend transport, ephemeral runtime age X25519 keys,
and strict synthetic predecessor writers — never touches real Google Drive or production keys.
"""

from __future__ import annotations

import hashlib
import json
import subprocess
import sys
import tempfile
import unittest
from copy import deepcopy
from pathlib import Path
from unittest.mock import patch

REPO = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO / "scripts"))

import admin_host as ahost
import admin_transaction as trx
import admin_upgrade
import drive_migration as dm
import host_migration as hm


def _sha256(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _encode(obj: object) -> bytes:
    return json.dumps(
        obj, separators=(",", ":"), sort_keys=True, ensure_ascii=False
    ).encode("utf-8")


def _make_partition_bytes(
    *,
    dataset: str,
    partition_id: str,
    format_version: int,
    tier: str = "active",
    records: list[dict[str, object]] | None = None,
    refs: list[str] | None = None,
) -> bytes:
    """Create a deterministic synthetic dataset partition using exact decimal strings."""
    base_records = records or [
        {
            "entity_id": f"ENT-{dataset.upper()}-001",
            "ts_utc": "2025-12-30T14:30:00Z",
            "value_dec": "101.2500",
            "units": 10,
        },
        {
            "entity_id": f"ENT-{dataset.upper()}-002",
            "ts_utc": "2025-12-31T14:30:00Z",
            "value_dec": "102.7500",
            "units": 25,
        },
    ]
    built: list[dict[str, object]] = []
    for rec in base_records:
        item = dict(rec)
        if format_version >= 2:
            item["schema_tag"] = f"v{format_version}"
            item["precision_mode"] = "exact_decimal"
        if format_version >= 3:
            item["lineage_digest"] = _sha256(
                f"{item['entity_id']}|{item['ts_utc']}|{item['value_dec']}|{item['units']}".encode()
            )
        built.append(item)
    doc = {
        "dataset": dataset,
        "partition_id": partition_id,
        "tier": tier,
        "format_version": format_version,
        "refs": refs or [f"catalog:{dataset}:v{format_version}"],
        "records": built,
    }
    return _encode(doc)


def _make_v1_config_payload(
    *,
    revision: str = "rev-v1-001",
    batch_id: str = "batch-v1-001",
    omit_daily_end: bool = True,
) -> dict[str, object]:
    """Build synthetic v1 config payload with non-default CU, concurrency, and fixed/continuous dates."""
    prod: dict[str, object] = {
        "databento": True,
        "eq_mini": True,
        "eq_mini_mode": "live_and_history",
        "eq_mini_start": "2025-01-02",
        "eq_mini_end": "2025-12-31",
        "eq_mini_end_mode": "fixed",
        "eq_daily": True,
        "eq_daily_start": "2024-01-02",
        "eq_tick_trades_mode": "off",
        "eq_tick_mbp1_mode": "off",
        "eq_l1": False,
        "theta": "pro",
        "theta_items": {"chains": True, "oi": True, "ohlc_1m": True},
        "ib": False,
        "budget_gib": 48,
        "history_encryption": "plaintext",
        # Legacy field that must NEVER be fabricated into an independent user end date!
        "latest_ingested_day": "2026-01-15",
    }
    if not omit_daily_end:
        prod["eq_daily_end"] = "2025-11-30"
        prod["eq_daily_end_mode"] = "fixed"
    return {
        "payload_version": 1,
        "revision": revision,
        "batch_id": batch_id,
        "created_at": "2026-01-01T00:00:00Z",
        "credentials": {
            "databento": "db-synthetic-token-value-1234567890",
            "theta": "td-synthetic-token-value-1234567890",
            "ibkr_channels": {},
            "ibkr_legacy": None,
            "ibkr_market_channel": None,
            "smtp": None,
            "revoked": ["legacy_unused"],
        },
        "collection": prod,
        "research_v4": {
            "colab_account_email": "researcher@example.invalid",
            "cu_budget_limit": "120",
            "low_cu_threshold": "15",
            "max_concurrent_sessions": 2,
            "dispatch_choice": "paused",
            "consumed_cu": "42",  # runtime-only counter, must not leak into migrated payload
        },
    }


def _write_encrypted_age_snapshot(
    backend: dm.DriveBackend,
    *,
    payload: dict[str, object],
    recipient: str,
    revision: str,
    batch_id: str,
    layout_version: int,
    payload_version: int,
    generation: int = 1,
    update_latest: bool = True,
) -> dict[str, object]:
    """Encrypt payload with ephemeral age public key and write revision + optional latest pointer."""
    ct = hm.age_encrypt(_encode(payload), recipient, use_cli=False)
    fp = hm.recipient_fingerprint(recipient)
    meta = {
        "schema": hm.AGE_ENVELOPE_SCHEMA,
        "layout_version": layout_version,
        "envelope_version": hm.ENVELOPE_VERSION,
        "payload_version": payload_version,
        "batch_id": batch_id,
        "revision": revision,
        "parent_revision": "",
        "generation": generation,
        "ciphertext_sha256": _sha256(ct),
        "ciphertext_bytes": len(ct),
        "recipient_fingerprint": fp,
        "verification_state": "ciphertext_verified",
        "created_at": "2026-01-01T00:00:00Z",
    }
    backend.write_and_verify(f"{hm.REMOTE_AGE_REV_PREFIX}/{revision}.age", ct)
    backend.write_and_verify(
        f"{hm.REMOTE_AGE_REV_PREFIX}/{revision}.meta.json", _encode(meta)
    )
    if update_latest:
        backend.write_and_verify(hm.REMOTE_AGE_LATEST, _encode(meta))
    return meta


def _seed_legacy_fertile_baseline(
    backend: dm.DriveBackend,
    *,
    include_manifest: bool = False,
    format_version: int = 1,
    recipient: str | None = None,
    payload: dict[str, object] | None = None,
    include_registry_release: bool = True,
    include_cold_partitions: bool = True,
) -> dict[str, object]:
    """Populate a synthetic predecessor Drive root matching real fertile/ baseline layout."""
    # Baseline config CSVs
    backend.write_and_verify("config/futures-roots.csv", b"root,venue\nES,XCME\n")
    backend.write_and_verify("config/index-roots.csv", b"root,venue\nSPX,XCBO\n")
    backend.write_and_verify(
        "config/option-focus-underlyings.csv", b"root,tier\nSPY,core\n"
    )

    # Baseline directories
    for d in ("backups/history", "backups/system", "factors", "strategies"):
        backend.mkdir(d)
    backend.write_and_verify(
        "backups/history/snap-20251201.json", b'{"kind":"history_backup"}'
    )
    backend.write_and_verify(
        "backups/system/sys-20251201.json", b'{"kind":"system_backup"}'
    )
    backend.write_and_verify(
        "fertile-v1-20251201T000000Z-abcdef0123456789abcdef01.bin",
        b"fertile-setup-v1\x00synthetic-legacy-recovery-point",
    )
    backend.write_and_verify("custom-user-note.txt", b"keep-remote-only-file-intact\n")

    # Existing research/strategy release registry (NOT root format manifest!)
    if include_registry_release:
        rel_base = "registry/releases/f540a60-r3"
        for sub in ("catalog", "categories", "mappings", "objects", "originals"):
            backend.mkdir(f"{rel_base}/{sub}")
        backend.write_and_verify(
            f"{rel_base}/checksums.v1.json",
            _encode({"schema": "registry-checksums.v1", "items": {"obj1": "a" * 64}}),
        )
        backend.write_and_verify(
            f"{rel_base}/report.v1.json",
            _encode({"schema": "registry-report.v1", "release": "f540a60-r3"}),
        )

    # Dataset active & cold partitions
    written_parts: dict[str, bytes] = {}
    for ds_name in dm.DATASET_NAMES:
        base_dir = dm.DATASET_PATHS[ds_name]
        active_path = f"{base_dir}/2025/active-01.json"
        active_raw = _make_partition_bytes(
            dataset=ds_name,
            partition_id=f"{ds_name}-active-01",
            format_version=format_version,
            tier="active",
        )
        backend.write_and_verify(active_path, active_raw)
        written_parts[active_path] = active_raw

        if include_cold_partitions:
            cold_path = f"{base_dir}/cold/2023-archive-01.json"
            cold_raw = _make_partition_bytes(
                dataset=ds_name,
                partition_id=f"{ds_name}-cold-2023",
                format_version=format_version,
                tier="cold",
                records=[
                    {
                        "entity_id": f"ENT-{ds_name.upper()}-COLD-1",
                        "ts_utc": "2023-06-15T14:30:00Z",
                        "value_dec": "88.1250",
                        "units": 7,
                    }
                ],
            )
            backend.write_and_verify(cold_path, cold_raw)
            written_parts[cold_path] = cold_raw

    cfg_meta = None
    if recipient is not None and payload is not None:
        cfg_meta = _write_encrypted_age_snapshot(
            backend,
            payload=payload,
            recipient=recipient,
            revision=str(payload["revision"]),
            batch_id=str(payload["batch_id"]),
            layout_version=format_version,
            payload_version=int(payload["payload_version"]),  # type: ignore[arg-type]
        )

    manifest = None
    if include_manifest:
        fmt_vers = {
            "layout_version": format_version,
            "datasets": {name: format_version for name in dm.DATASET_NAMES},
            "config": {
                "layout_version": format_version,
                "envelope_version": 1,
                "payload_version": format_version,
            },
        }
        manifest = {
            "schema": dm.DRIVE_MANIFEST_SCHEMA,
            "app_version": "1.1.0",
            "batch_id": "batch-seed-v1",
            "revision": "rev-seed-v1",
            "committed_at": "2026-01-01T00:00:00Z",
            "committed_by": "old-host-a",
            "format_versions": fmt_vers,
            "datasets": {},
            "config_snapshot": {
                "batch_id": "batch-seed-v1",
                "revision": str((cfg_meta or {}).get("revision") or ""),
                "ciphertext_sha256": str(
                    (cfg_meta or {}).get("ciphertext_sha256") or ""
                ),
                "verification_state": "ciphertext_verified",
            },
            "preserved_registries": [],
            "recovery_points": [],
            "previous_committed": None,
            "post_switch_writes": [],
        }
        backend.write_and_verify(dm.ROOT_MANIFEST_PATH, _encode(manifest))
    return {"partitions": written_parts, "config_meta": cfg_meta, "manifest": manifest}


class FaultInjectingBackend(dm.DriveBackend):
    """Wraps a real RcloneBackend to inject network outage, 403, ENOSPC, corruption, or concurrent writes."""

    def __init__(self, inner: dm.RcloneBackend):
        self.inner = inner
        self.fail_writes_with: dm.MigrationError | None = None
        self.fail_reads_with: dm.MigrationError | None = None
        self.corrupt_readback_prefix: str | None = None
        self.override_available_bytes: int | None = None
        self.fail_after_n_writes: int | None = None
        self.write_counter = 0
        self.on_write_hook: object | None = None

    def list_entries(self, rel_dir: str = "") -> list[dict[str, object]]:
        if self.fail_reads_with is not None:
            raise self.fail_reads_with
        return self.inner.list_entries(rel_dir)

    def read_bytes(self, rel_path: str) -> bytes:
        if self.fail_reads_with is not None:
            raise self.fail_reads_with
        data = self.inner.read_bytes(rel_path)
        if self.corrupt_readback_prefix and rel_path.startswith(
            self.corrupt_readback_prefix
        ):
            return data + b"CORRUPTED"
        return data

    def read_bytes_optional(self, rel_path: str) -> bytes | None:
        if self.fail_reads_with is not None:
            raise self.fail_reads_with
        return self.inner.read_bytes_optional(rel_path)

    def write_bytes(self, rel_path: str, data: bytes) -> None:
        if self.fail_writes_with is not None:
            raise self.fail_writes_with
        self.write_counter += 1
        if (
            self.fail_after_n_writes is not None
            and self.write_counter > self.fail_after_n_writes
        ):
            raise dm.MigrationError("remote_unreachable", "注入中途断网故障")
        self.inner.write_bytes(rel_path, data)
        if callable(self.on_write_hook):
            self.on_write_hook(rel_path)

    def mkdir(self, rel_dir: str) -> None:
        if self.fail_writes_with is not None:
            raise self.fail_writes_with
        self.inner.mkdir(rel_dir)

    def delete_file(self, rel_path: str) -> None:
        if self.fail_writes_with is not None:
            raise self.fail_writes_with
        self.inner.delete_file(rel_path)

    def available_bytes(self) -> int:
        if self.override_available_bytes is not None:
            return self.override_available_bytes
        return self.inner.available_bytes()

    def walk_files(self, rel_dir: str = "") -> list[dict[str, object]]:
        if self.fail_reads_with is not None:
            raise self.fail_reads_with
        return self.inner.walk_files(rel_dir)


def _make_v2_to_v3_registry() -> dm.MigrationStepRegistry:
    """Extend default registry with adjacent step 2->3 to exercise A (v1) -> B (v2) -> C (v3) chains."""
    reg = dm.default_step_registry()
    conv_sha = dm._default_converter_digest()

    def _cfg_v2_to_v3(payload: dict[str, object]) -> dict[str, object]:
        out = deepcopy(payload)
        out["schema"] = "fertile-migration-payload.v3"
        out["payload_version"] = 3
        out["v3_chain_marker"] = "migrated_from_v2"
        return out

    reg.register(
        dm.AdjacentMigrationStep(
            step_id="v2-to-v3",
            from_layout=2,
            to_layout=3,
            dataset_transitions={name: (2, 3) for name in dm.DATASET_NAMES},
            config_payload_transition=(2, 3),
            converter_id="fertile.drive_migration.step_v2_to_v3",
            converter_sha256=conv_sha,
            description="测试多步相邻链 v2 -> v3（含分区与配置结构升级）",
            partition_converter=lambda raw, fv, tv: dm.convert_partition_step(
                raw, from_version=fv, to_version=tv
            ),
            config_converter=_cfg_v2_to_v3,
        )
    )
    return reg


V3_FORMAT_VERSIONS: dict[str, object] = {
    "layout_version": 3,
    "datasets": {name: 3 for name in dm.DATASET_NAMES},
    "config": {"layout_version": 3, "envelope_version": 1, "payload_version": 3},
}


class DriveFormatMigrationTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        self.remote_dir = self.tmp / "remote-drive"
        self.remote_dir.mkdir()
        self.state_dir = self.tmp / "host-state"
        self.state_dir.mkdir()
        self.backend = dm.RcloneBackend(local_root=self.remote_dir)
        self.addCleanup(self.backend.close)
        # Verify real rclone is present in CI / test environment
        self.assertIsNotNone(
            self.backend.rclone_bin, "rclone must be available for local backend drill"
        )

    def _snapshot_tree(self, root: Path) -> dict[str, str]:
        return {
            p.relative_to(root).as_posix(): _sha256(p.read_bytes())
            for p in sorted(root.rglob("*"))
            if p.is_file()
        }

    # ------------------------------------------------------------------
    # 1. Read-Only Dry Run & CLI integration (`fertile upgrade --dry-run` / `drive-migrate --dry-run`)
    # ------------------------------------------------------------------

    def test_dry_run_is_strictly_read_only_and_reports_full_structured_plan(
        self,
    ) -> None:
        _ident, recipient = hm.generate_ephemeral_keypair(prefer_cli=False)
        v1_payload = _make_v1_config_payload()
        _seed_legacy_fertile_baseline(
            self.backend,
            include_manifest=False,
            format_version=1,
            recipient=recipient,
            payload=v1_payload,
        )
        before_tree = self._snapshot_tree(self.remote_dir)
        before_writes = self.backend.write_count

        plan = dm.dry_run_upgrade(
            self.backend,
            local_state={
                "recipient_fingerprint": hm.recipient_fingerprint(recipient),
                "last_committed_revision": v1_payload["revision"],
                "local_config_complete": True,
                "has_local_config": True,
                "host_id": "host-a",
            },
        )
        self.assertEqual(self.backend.write_count, before_writes)
        self.assertEqual(self._snapshot_tree(self.remote_dir), before_tree)
        self.assertTrue(plan["dry_run"])
        self.assertEqual(plan["remote_kind"], "legacy_unmanifested")
        self.assertEqual(
            [s["step_id"] for s in plan["conversion_chain"]],
            ["legacy-v0-to-v1", "v1-to-v2"],
        )
        # 6 datasets x (1 active + 1 cold) = 12 partitions to rewrite in staging
        self.assertEqual(len(plan["affected_objects"]), 12)
        self.assertGreater(plan["rewrite_bytes"], 0)
        self.assertGreater(plan["required_staging_bytes"], plan["rewrite_bytes"])
        self.assertEqual(
            plan["credential_source"], "local_matching_revision_pubkey_only"
        )
        self.assertFalse(plan["requires_private_key"])
        self.assertTrue(plan["hot_switch_allowed"])
        self.assertTrue(
            plan["rollback_conditions"]["blocked_when_post_switch_writes_exist"]
        )
        # Verify preserved registry/releases/f540a60-r3 detected & raw secrets absent
        self.assertEqual(len(plan["preserved_registries"]), 1)
        self.assertEqual(plan["preserved_registries"][0]["release_name"], "f540a60-r3")
        dumped = json.dumps(plan, ensure_ascii=False)
        self.assertNotIn("db-synthetic-token", dumped)
        self.assertNotIn("AGE-SECRET-KEY-1", dumped)

        # Also exercise standalone CLI `fertile_admin.py drive-migrate --dry-run --local-remote ...`
        cli_out = subprocess.check_output(
            [
                sys.executable,
                "-B",
                str(REPO / "scripts/fertile_admin.py"),
                "drive-migrate",
                "--dry-run",
                "--local-remote",
                str(self.remote_dir),
            ],
            text=True,
        )
        cli_plan = json.loads(cli_out)
        self.assertEqual(cli_plan["remote_kind"], "legacy_unmanifested")
        self.assertEqual(self._snapshot_tree(self.remote_dir), before_tree)

        # Verify admin_upgrade.preview() embeds read-only drive_migration section with zero host writes
        fake_root = self.tmp / "installed-host"
        (fake_root / "releases" / ("a" * 40)).mkdir(parents=True)
        (fake_root / "current").symlink_to(fake_root / "releases" / ("a" * 40))
        host_before = self._snapshot_tree(fake_root)
        with (
            patch.object(ahost, "ROOT", fake_root),
            patch.object(
                trx, "read", return_value={"manifest": {}, "version": "v1.1.0"}
            ),
        ):
            preview = admin_upgrade.preview(None)
        self.assertIn("drive_migration", preview)
        self.assertFalse(preview["drive_migration"]["configured"])
        self.assertEqual(preview["drive_migration"]["status"], "no_remote_configured")
        self.assertEqual(self._snapshot_tree(fake_root), host_before)

    # ------------------------------------------------------------------
    # 2. Legacy Unmanifested Baseline Import, Registry Preservation, Idempotent Repeat & Layout Errors
    # ------------------------------------------------------------------

    def test_first_time_baseline_import_preserves_registry_and_is_idempotent(
        self,
    ) -> None:
        identity, recipient = hm.generate_ephemeral_keypair(prefer_cli=False)
        v1_payload = _make_v1_config_payload()
        _seed_legacy_fertile_baseline(
            self.backend,
            include_manifest=False,
            format_version=1,
            recipient=recipient,
            payload=v1_payload,
        )
        reg_before = {
            p.relative_to(self.remote_dir).as_posix(): _sha256(p.read_bytes())
            for p in (self.remote_dir / "registry").rglob("*")
            if p.is_file()
        }
        note_before = (self.remote_dir / "custom-user-note.txt").read_bytes()
        csv_before = (self.remote_dir / "config/futures-roots.csv").read_bytes()

        events: list[tuple[str, dict[str, object]]] = []
        synced_candidates: dict[str, dict[str, object]] = {}

        def _sync_cand(
            *,
            batch_id: str,
            payload: dict[str, object],
            from_version: int,
            step_id: str = "",
        ) -> dict[str, object]:
            # Encrypt using ONLY pinned public key (zero private key on upgrade host!)
            ct = hm.age_encrypt(_encode(payload), recipient, use_cli=False)
            rev = str(payload["revision"])
            meta = {
                "schema": hm.AGE_ENVELOPE_SCHEMA,
                "layout_version": 2,
                "envelope_version": 1,
                "payload_version": int(payload["payload_version"]),  # type: ignore[arg-type]
                "batch_id": batch_id,
                "revision": rev,
                "ciphertext_sha256": _sha256(ct),
                "ciphertext_bytes": len(ct),
                "recipient_fingerprint": hm.recipient_fingerprint(recipient),
                "verification_state": "ciphertext_verified",
            }
            base = f"{hm.REMOTE_CANDIDATES_PREFIX}/{batch_id}/{rev}"
            self.backend.write_and_verify(f"{base}/bundle.age", ct)
            self.backend.write_and_verify(f"{base}/bundle.meta.json", _encode(meta))
            rec = {
                "synced": True,
                "revision": rev,
                "remote_base": base,
                "ciphertext_sha256": meta["ciphertext_sha256"],
                "verification_state": "ciphertext_verified",
                "meta": meta,
            }
            synced_candidates[rev] = rec
            return rec

        def _commit_cand(bid: str, rev: str) -> dict[str, object]:
            rec = synced_candidates[rev]
            ct = self.backend.read_bytes(f"{rec['remote_base']}/bundle.age")
            meta_bytes = self.backend.read_bytes(
                f"{rec['remote_base']}/bundle.meta.json"
            )
            self.backend.write_and_verify(f"{hm.REMOTE_AGE_REV_PREFIX}/{rev}.age", ct)
            self.backend.write_and_verify(
                f"{hm.REMOTE_AGE_REV_PREFIX}/{rev}.meta.json", meta_bytes
            )
            self.backend.write_and_verify(hm.REMOTE_AGE_LATEST, meta_bytes)
            return {"committed": True, "batch_id": bid, "revision": rev}

        orch = dm.DriveUpgradeOrchestrator(
            backend=self.backend,
            state_dir=self.state_dir,
            host_id="prod-host-a",
            batch_size=3,
        )
        hooks = dm.UpgradeHooks(
            on_event=lambda ev, data: events.append((ev, data)),
            extract_local_payload=lambda _rev, _bid: deepcopy(v1_payload),
            sync_candidate_config=_sync_cand,
            commit_candidate_batch=_commit_cand,
        )
        res = orch.run_upgrade(
            local_state={
                "recipient_fingerprint": hm.recipient_fingerprint(recipient),
                "last_committed_revision": v1_payload["revision"],
                "local_config_complete": True,
                "has_local_config": True,
                "host_id": "prod-host-a",
            },
            hooks=hooks,
        )
        self.assertEqual(res["status"], "committed")
        # Immediate candidate config sync happened BEFORE step_complete & cutover!
        event_names = [e[0] for e in events]
        self.assertIn("candidate_config_synced_immediately", event_names)
        self.assertLess(
            event_names.index("candidate_config_synced_immediately"),
            event_names.index("delta_catchup_complete"),
        )

        # Existing registry/releases/f540a60-r3, CSVs, and remote-only files 100% preserved!
        reg_after = {
            p.relative_to(self.remote_dir).as_posix(): _sha256(p.read_bytes())
            for p in (self.remote_dir / "registry").rglob("*")
            if p.is_file()
        }
        self.assertEqual(reg_after, reg_before)
        self.assertEqual(
            (self.remote_dir / "custom-user-note.txt").read_bytes(), note_before
        )
        self.assertEqual(
            (self.remote_dir / "config/futures-roots.csv").read_bytes(), csv_before
        )

        # Every active & cold partition in committed manifest is strictly v2 readable!
        manifest = res["manifest"]
        self.assertEqual(manifest["format_versions"], dm.CURRENT_FORMAT_VERSIONS)
        for ds_name in dm.DATASET_NAMES:
            parts = manifest["datasets"][ds_name]["partitions"]
            self.assertEqual(len(parts), 2)  # 1 active + 1 cold
            for p in parts:
                raw = self.backend.read_bytes(p["storage_path"])
                doc = dm.read_partition_strict(raw, expected_version=2)
                self.assertEqual(doc["format_version"], 2)
                with self.assertRaises(dm.MigrationError):
                    dm.read_partition_strict(raw, expected_version=1)

        # Independent blank host decrypts upgraded config with ephemeral private key & compares every non-default field!
        latest_meta = json.loads(
            self.backend.read_bytes(hm.REMOTE_AGE_LATEST).decode("utf-8")
        )
        latest_ct = self.backend.read_bytes(
            f"{hm.REMOTE_AGE_REV_PREFIX}/{latest_meta['revision']}.age"
        )
        restored = json.loads(
            hm.age_decrypt(latest_ct, identity, use_cli=False).decode("utf-8")
        )
        self.assertEqual(restored["payload_version"], 2)
        self.assertEqual(restored["research_v4"]["cu_budget_limit"], "120")
        self.assertEqual(restored["research_v4"]["low_cu_threshold"], "15")
        self.assertEqual(restored["research_v4"]["max_concurrent_sessions"], 2)
        self.assertNotIn("consumed_cu", restored["research_v4"])
        col = restored["collection"]
        self.assertEqual(col["eq_mini_end"], "2025-12-31")
        self.assertEqual(col["eq_mini_end_mode"], "fixed")
        self.assertEqual(col["eq_daily_end"], "")
        self.assertEqual(col["eq_daily_end_mode"], "continuous")
        self.assertEqual(col["eq_tick_trades_mode"], "off")
        self.assertEqual(col["eq_tick_mbp1_mode"], "off")
        self.assertNotIn("latest_ingested_day", col)

        # Second repeat run must be a strict idempotent no-op!
        writes_before_repeat = self.backend.write_count
        repeat = orch.run_upgrade(hooks=hooks)
        self.assertEqual(repeat["status"], "already_current")
        self.assertEqual(repeat["rewritten_partitions"], 0)
        self.assertEqual(self.backend.write_count, writes_before_repeat)

    def test_baseline_layout_anomalies_and_mixed_format_block_with_zero_writes(
        self,
    ) -> None:
        # Case A: config-only root binding
        cfg_only_dir = self.tmp / "cfg-only"
        cfg_only = dm.RcloneBackend(local_root=cfg_only_dir)
        self.addCleanup(cfg_only.close)
        cfg_only.write_and_verify("futures-roots.csv", b"root,venue\nES,XCME\n")
        with self.assertRaises(dm.MigrationError) as cm:
            dm.inspect_remote(cfg_only)
        self.assertEqual(cm.exception.code, "config_only_root")

        # Case B: unknown source (no manifest, no known fertile/ dirs) -> NOT treated as empty!
        unk_dir = self.tmp / "unknown-src"
        unk = dm.RcloneBackend(local_root=unk_dir)
        self.addCleanup(unk.close)
        unk.write_and_verify("random-folder/notes.txt", b"hello")
        with self.assertRaises(dm.MigrationError) as cm2:
            dm.inspect_remote(unk)
        self.assertEqual(cm2.exception.code, "unknown_source")

        # Case C: mixed formats inside same dataset (active v2 + cold v1) -> hard block!
        mix_dir = self.tmp / "mixed-fmt"
        mix = dm.RcloneBackend(local_root=mix_dir)
        self.addCleanup(mix.close)
        mix.write_and_verify(
            "data/history/2025/hot.json",
            _make_partition_bytes(
                dataset="history", partition_id="hot", format_version=2
            ),
        )
        mix.write_and_verify(
            "data/history/cold/2023.json",
            _make_partition_bytes(
                dataset="history", partition_id="cold", format_version=1, tier="cold"
            ),
        )
        writes_before = mix.write_count
        with self.assertRaises(dm.MigrationError) as cm3:
            dm.inspect_remote(mix)
        self.assertEqual(cm3.exception.code, "mixed_undeclared_format")
        self.assertEqual(mix.write_count, writes_before)

        # Case D: duplicate same-named dirs in Google Drive listing
        class DupBackend(dm.DriveBackend):
            def list_entries(self, rel_dir: str = "") -> list[dict[str, object]]:
                return [
                    {"Name": "config", "IsDir": True},
                    {"Name": "config", "IsDir": True},
                ]

        with self.assertRaises(dm.MigrationError) as cm4:
            dm.inspect_remote(DupBackend())
        self.assertEqual(cm4.exception.code, "duplicate_named_dirs")

    # ------------------------------------------------------------------
    # 3. Cold-Only Conversion, Patch Reuse, Multi-Step Chain A -> B -> C & Missing Link Block
    # ------------------------------------------------------------------

    def test_cold_only_conversion_patch_reuse_and_multistep_chain_a_to_b_to_c(
        self,
    ) -> None:
        # Subtest 1: Cold-only dataset needs conversion while other datasets are already v2 (reused by digest!)
        cold_dir = self.tmp / "cold-only"
        cold_be = dm.RcloneBackend(local_root=cold_dir)
        self.addCleanup(cold_be.close)
        cold_be.write_and_verify(
            "data/history/cold/2022.json",
            _make_partition_bytes(
                dataset="history",
                partition_id="cold-2022",
                format_version=1,
                tier="cold",
            ),
        )
        cold_be.write_and_verify(
            "data/universe/2025/active.json",
            _make_partition_bytes(
                dataset="universe",
                partition_id="uni-2025",
                format_version=2,
                tier="active",
            ),
        )
        seed_manifest = {
            "schema": dm.DRIVE_MANIFEST_SCHEMA,
            "app_version": "1.1.0",
            "batch_id": "batch-mixed-ds",
            "revision": "rev-mixed-ds",
            "committed_at": "2026-01-01T00:00:00Z",
            "committed_by": "host-a",
            "format_versions": {
                "layout_version": 1,
                "datasets": {
                    **{name: 2 for name in dm.DATASET_NAMES},
                    "history": 1,
                },
                "config": {
                    "layout_version": 2,
                    "envelope_version": 1,
                    "payload_version": 2,
                },
            },
            "datasets": {},
            "config_snapshot": {},
            "preserved_registries": [],
            "recovery_points": [],
            "previous_committed": None,
            "post_switch_writes": [],
        }
        cold_be.write_and_verify(dm.ROOT_MANIFEST_PATH, _encode(seed_manifest))
        orch_cold = dm.DriveUpgradeOrchestrator(
            backend=cold_be, state_dir=self.tmp / "state-cold", host_id="host-a"
        )
        cold_res = orch_cold.run_upgrade()
        self.assertEqual(cold_res["status"], "committed")
        uni_part = cold_res["manifest"]["datasets"]["universe"]["partitions"][0]
        hist_part = cold_res["manifest"]["datasets"]["history"]["partitions"][0]
        self.assertTrue(uni_part["reused_by_digest"])
        self.assertFalse(hist_part["reused_by_digest"])
        self.assertEqual(hist_part["format_version"], 2)

        # Subtest 2: Multi-step adjacent chain A (v1) -> B (v2) -> C (v3)
        chain_dir = self.tmp / "chain-abc"
        chain_be = dm.RcloneBackend(local_root=chain_dir)
        self.addCleanup(chain_be.close)
        _seed_legacy_fertile_baseline(
            chain_be,
            include_manifest=True,
            format_version=1,
            include_cold_partitions=True,
        )
        # Missing v2->v3 step in default registry must STOP and explicitly name missing step!
        with self.assertRaises(dm.MigrationError) as cm_miss:
            dm.inspect_remote(chain_be, target_versions=V3_FORMAT_VERSIONS)
        self.assertEqual(cm_miss.exception.code, "missing_conversion_step")
        self.assertEqual(cm_miss.exception.details["missing_from_layout"], 2)
        self.assertEqual(cm_miss.exception.details["missing_to_layout"], 3)

        # With adjacent step registry (1->2, 2->3), executes A -> B -> C automatically!
        reg_abc = _make_v2_to_v3_registry()
        step_trace: list[str] = []
        orch_abc = dm.DriveUpgradeOrchestrator(
            backend=chain_be,
            state_dir=self.tmp / "state-abc",
            host_id="host-c",
            target_versions=V3_FORMAT_VERSIONS,
            app_version="1.2.0",
            registry=reg_abc,
        )
        res_abc = orch_abc.run_upgrade(
            hooks=dm.UpgradeHooks(
                on_event=lambda ev, data: (
                    step_trace.append(str(data["step_id"]))
                    if ev == "step_start"
                    else None
                )
            )
        )
        self.assertEqual(res_abc["status"], "committed")
        self.assertEqual(step_trace, ["v1-to-v2", "v2-to-v3"])
        # Strict C-version reader reads every migrated partition and rejects A/B
        for ds_name in dm.DATASET_NAMES:
            for p in res_abc["manifest"]["datasets"][ds_name]["partitions"]:
                raw = chain_be.read_bytes(p["storage_path"])
                doc = dm.read_partition_strict(raw, expected_version=3)
                self.assertEqual(doc["format_version"], 3)

        # Downgrade attempt (v3 -> v2) is strictly blocked!
        with self.assertRaises(dm.MigrationError) as cm_down:
            dm.inspect_remote(
                chain_be, target_versions=dm.CURRENT_FORMAT_VERSIONS, registry=reg_abc
            )
        self.assertEqual(cm_down.exception.code, "remote_newer_than_app")

    # ------------------------------------------------------------------
    # 4. Separate CI Scenario: Fresh Host Direct-Install C Binding Untouched A Drive
    # ------------------------------------------------------------------

    def test_fresh_host_direct_install_c_binding_untouched_a_drive_phased_unlock(
        self,
    ) -> None:
        identity, recipient = hm.generate_ephemeral_keypair(prefer_cli=False)
        wrong_identity, _ = hm.generate_ephemeral_keypair(prefer_cli=False)
        v1_payload = _make_v1_config_payload(
            revision="rev-host-a-v1", batch_id="batch-host-a-v1"
        )

        # Step 1: Version A writes remote Drive, then ALL local state of host A is discarded!
        _seed_legacy_fertile_baseline(
            self.backend,
            include_manifest=True,
            format_version=1,
            recipient=recipient,
            payload=v1_payload,
        )
        # Simulate old writer still active first -> fresh host MUST stay preview-only!
        self.backend.write_and_verify(
            dm.WRITER_LOCK_PATH,
            _encode(
                {
                    "schema": dm.WRITER_LOCK_SCHEMA,
                    "host_id": "old-host-a",
                    "active": True,
                }
            ),
        )
        reg_abc = _make_v2_to_v3_registry()
        fresh_state_dir = self.tmp / "fresh-host-c-state"

        def _cfg_v2_to_v3(payload: dict[str, object]) -> dict[str, object]:
            out = deepcopy(payload)
            out["schema"] = "fertile-migration-payload.v3"
            out["payload_version"] = 3
            return out

        remote_snapshot_before = self._snapshot_tree(self.remote_dir)
        writes_before = self.backend.write_count

        # Phase 1a: Fresh host installs C and binds A's Drive while old host is still active (NO private key!)
        fresh = dm.FreshHostDriveMigration(
            backend=self.backend,
            state_dir=fresh_state_dir,
            host_id="fresh-host-c",
            target_versions=V3_FORMAT_VERSIONS,
            app_version="1.2.0",
            registry=reg_abc,
        )
        pf_active = fresh.prepare_and_preflight(stage_verified_plain_locally=True)
        self.assertEqual(pf_active["state"], "preview_only_old_writer_active")
        self.assertFalse(pf_active["config_conversion_executed"])
        self.assertFalse(pf_active["business_writes_allowed"])
        self.assertEqual(self.backend.write_count, writes_before)
        self.assertEqual(self._snapshot_tree(self.remote_dir), remote_snapshot_before)
        self.assertEqual(pf_active["locally_staged_plain_partitions"], 12)

        # Unlock MUST refuse while old writer lock is still active -> zero remote writes!
        with self.assertRaises(dm.MigrationError) as cm_writer:
            fresh.unlock_and_migrate(
                identity_text=identity,
                confirm_takeover_isolated=True,
                config_step_converters={(2, 3): _cfg_v2_to_v3},
            )
        self.assertEqual(cm_writer.exception.code, "old_writer_still_active")
        self.assertEqual(self.backend.write_count, writes_before)

        # Isolate old host A (clear writer lock) & re-run Phase 1 preflight WITHOUT private key
        self.backend.write_and_verify(
            dm.WRITER_LOCK_PATH,
            _encode(
                {
                    "schema": dm.WRITER_LOCK_SCHEMA,
                    "host_id": "old-host-a",
                    "active": False,
                }
            ),
        )
        remote_after_isolate = self._snapshot_tree(self.remote_dir)
        writes_after_isolate = self.backend.write_count

        pf = fresh.prepare_and_preflight()
        self.assertEqual(pf["state"], "pending_unlock")
        self.assertEqual(
            [s["step_id"] for s in pf["planned_steps"]],
            ["v1-to-v2", "v2-to-v3"],
        )
        self.assertFalse(pf["config_conversion_executed"])
        self.assertFalse(pf["business_writes_allowed"])
        self.assertEqual(self.backend.write_count, writes_after_isolate)
        self.assertEqual(self._snapshot_tree(self.remote_dir), remote_after_isolate)

        # Simulate fresh host reboot/restart: create new FreshHostDriveMigration instance from persisted disk state!
        fresh_restarted = dm.FreshHostDriveMigration(
            backend=self.backend,
            state_dir=fresh_state_dir,
            host_id="fresh-host-c",
            target_versions=V3_FORMAT_VERSIONS,
            app_version="1.2.0",
            registry=reg_abc,
        )
        reloaded = fresh_restarted.load_state()
        assert reloaded is not None
        self.assertEqual(reloaded["state"], "pending_unlock")

        # Without explicit takeover confirmation -> refused, zero writes!
        with self.assertRaises(dm.MigrationError) as cm_confirm:
            fresh_restarted.unlock_and_migrate(
                identity_text=identity,
                confirm_takeover_isolated=False,
                config_step_converters={(2, 3): _cfg_v2_to_v3},
            )
        self.assertEqual(cm_confirm.exception.code, "takeover_confirmation_required")
        self.assertEqual(self.backend.write_count, writes_after_isolate)

        # Wrong private key -> refused, remote A completely untouched!
        with self.assertRaises(dm.MigrationError) as cm_wrong:
            fresh_restarted.unlock_and_migrate(
                identity_text=wrong_identity,
                confirm_takeover_isolated=True,
                config_step_converters={(2, 3): _cfg_v2_to_v3},
            )
        self.assertEqual(cm_wrong.exception.code, "recipient_mismatch")
        self.assertEqual(self._snapshot_tree(self.remote_dir), remote_after_isolate)

        # Phase 2: Unlock with test private key -> automatically executes A -> B -> C without B service!
        res = fresh_restarted.unlock_and_migrate(
            identity_text=identity,
            confirm_takeover_isolated=True,
            config_step_converters={(2, 3): _cfg_v2_to_v3},
        )
        self.assertEqual(res["status"], "committed")
        self.assertFalse(res["trade_execution_armed"])
        self.assertEqual(res["manifest"]["format_versions"], V3_FORMAT_VERSIONS)
        self.assertEqual(res["migrated_payload"]["payload_version"], 3)
        self.assertEqual(
            res["migrated_payload"]["research_v4"]["cu_budget_limit"], "120"
        )
        self.assertEqual(
            res["migrated_payload"]["collection"]["eq_mini_end"], "2025-12-31"
        )
        self.assertEqual(
            res["migrated_payload"]["collection"]["eq_daily_end_mode"], "continuous"
        )

        # Verify remote changed during unlock wait rejects stale plan!
        stale_dir = self.tmp / "fresh-stale"
        stale_be = dm.RcloneBackend(local_root=stale_dir)
        self.addCleanup(stale_be.close)
        _seed_legacy_fertile_baseline(
            stale_be,
            include_manifest=True,
            format_version=1,
            recipient=recipient,
            payload=v1_payload,
        )
        fresh_stale = dm.FreshHostDriveMigration(
            backend=stale_be, state_dir=self.tmp / "stale-state", host_id="fresh-2"
        )
        fresh_stale.prepare_and_preflight()
        # Mutate remote manifest revision while waiting for unlock
        m = json.loads(stale_be.read_bytes(dm.ROOT_MANIFEST_PATH).decode("utf-8"))
        m["revision"] = "rev-concurrent-newer"
        stale_be.write_and_verify(dm.ROOT_MANIFEST_PATH, _encode(m))
        with self.assertRaises(dm.MigrationError) as cm_stale:
            fresh_stale.unlock_and_migrate(
                identity_text=identity, confirm_takeover_isolated=True
            )
        self.assertEqual(cm_stale.exception.code, "remote_changed_during_unlock")

        # Verify remote with historical data but NO encrypted snapshot stays pending_unlock_no_snapshot
        nosnap_dir = self.tmp / "fresh-nosnap"
        nosnap_be = dm.RcloneBackend(local_root=nosnap_dir)
        self.addCleanup(nosnap_be.close)
        _seed_legacy_fertile_baseline(
            nosnap_be,
            include_manifest=False,
            format_version=1,
            recipient=None,
            payload=None,
        )
        # Remove legacy .bin too so genuinely no encrypted snapshot exists
        (
            nosnap_dir / "fertile-v1-20251201T000000Z-abcdef0123456789abcdef01.bin"
        ).unlink()
        fresh_ns = dm.FreshHostDriveMigration(
            backend=nosnap_be, state_dir=self.tmp / "nosnap-state", host_id="fresh-3"
        )
        ns_state = fresh_ns.prepare_and_preflight()
        self.assertEqual(ns_state["state"], "pending_unlock_no_snapshot")
        with self.assertRaises(dm.MigrationError) as cm_ns:
            fresh_ns.unlock_and_migrate(
                identity_text=identity, confirm_takeover_isolated=True
            )
        self.assertEqual(cm_ns.exception.code, "missing_encrypted_snapshot")

    # ------------------------------------------------------------------
    # 5. Encrypted Config: Ciphertext Reuse, Holder-Unlock Block, Historical Point On-Demand Restore
    # ------------------------------------------------------------------

    def test_encrypted_config_reuse_unlock_required_and_historical_recovery_point(
        self,
    ) -> None:
        identity, recipient = hm.generate_ephemeral_keypair(prefer_cli=False)
        _, other_recipient = hm.generate_ephemeral_keypair(prefer_cli=False)
        fp = hm.recipient_fingerprint(recipient)
        other_fp = hm.recipient_fingerprint(other_recipient)

        # Case 1: Directory layout changes (v1->v2) but payload_version & recipient unchanged -> reuse ciphertext!
        reuse_plan = hm.plan_upgrade_encryption_action(
            from_layout_version=1,
            to_layout_version=2,
            from_payload_version=2,
            to_payload_version=2,
            committed_recipient_fingerprint=fp,
            target_recipient_fingerprint=fp,
            local_config_complete=False,
            local_revision="",
            committed_revision="rev-2",
        )
        self.assertEqual(reuse_plan["action"], "reuse_ciphertext")
        self.assertEqual(reuse_plan["verification_state"], "ciphertext_verified")
        self.assertFalse(reuse_plan["requires_private_key"])

        # Case 2: Local config missing fields or revision conflict or recipient changed -> require_holder_unlock!
        for case_name, kwargs in (
            (
                "missing_local_config",
                {
                    "local_config_complete": False,
                    "local_revision": "rev-1",
                    "committed_revision": "rev-1",
                    "target_recipient_fingerprint": fp,
                },
            ),
            (
                "revision_conflict",
                {
                    "local_config_complete": True,
                    "local_revision": "rev-old",
                    "committed_revision": "rev-new",
                    "target_recipient_fingerprint": fp,
                },
            ),
            (
                "recipient_changed",
                {
                    "local_config_complete": True,
                    "local_revision": "rev-1",
                    "committed_revision": "rev-1",
                    "target_recipient_fingerprint": other_fp,
                },
            ),
        ):
            with self.subTest(case=case_name):
                dec = hm.plan_upgrade_encryption_action(
                    from_layout_version=1,
                    to_layout_version=2,
                    from_payload_version=1,
                    to_payload_version=2,
                    committed_recipient_fingerprint=fp,
                    **kwargs,
                )
                self.assertEqual(dec["action"], "require_holder_unlock")
                self.assertTrue(dec["preserve_old_service"])
                self.assertTrue(dec["preserve_remote_original"])

        # Case 3: Historical recovery point on-demand cross-version restore WITHOUT bulk-rewriting remote!
        hist_p1 = _make_v1_config_payload(
            revision="rev-hist-old-1", batch_id="batch-hist-1"
        )
        hist_p2 = _make_v1_config_payload(
            revision="rev-hist-old-2", batch_id="batch-hist-2"
        )
        _write_encrypted_age_snapshot(
            self.backend,
            payload=hist_p1,
            recipient=recipient,
            revision="rev-hist-old-1",
            batch_id="batch-hist-1",
            layout_version=1,
            payload_version=1,
            update_latest=False,
        )
        _write_encrypted_age_snapshot(
            self.backend,
            payload=hist_p2,
            recipient=recipient,
            revision="rev-hist-old-2",
            batch_id="batch-hist-2",
            layout_version=1,
            payload_version=1,
            update_latest=True,
        )
        tree_before = self._snapshot_tree(self.remote_dir)
        writes_before = self.backend.write_count

        restored = dm.restore_historical_recovery_point(
            self.backend,
            revision="rev-hist-old-1",
            identity_text=identity,
            target_payload_version=2,
        )
        self.assertEqual(restored["steps_applied"], ["v1->v2"])
        self.assertFalse(restored["remote_modified"])
        self.assertEqual(restored["verification_state"], "decrypt_restore_verified")
        self.assertEqual(restored["payload"]["research_v4"]["cu_budget_limit"], "120")
        # Remote historical recovery points are 100% unmodified!
        self.assertEqual(self.backend.write_count, writes_before)
        self.assertEqual(self._snapshot_tree(self.remote_dir), tree_before)

    # ------------------------------------------------------------------
    # 6. Fault Injection: Offline/Resume, 403, ENOSPC, Corrupted Readback, Concurrent Update,
    #    Delta Catch-up, Pre-Cutover Config Change, Switch Crash Recovery & Rollback Protection
    # ------------------------------------------------------------------

    def test_fault_injection_resume_catchup_crash_recovery_and_rollback_protection(
        self,
    ) -> None:
        identity, recipient = hm.generate_ephemeral_keypair(prefer_cli=False)
        v1_payload = _make_v1_config_payload(
            revision="rev-cfg-1", batch_id="batch-seed-v1"
        )
        _seed_legacy_fertile_baseline(
            self.backend,
            include_manifest=True,
            format_version=1,
            recipient=recipient,
            payload=v1_payload,
        )
        faulty = FaultInjectingBackend(self.backend)
        orch = dm.DriveUpgradeOrchestrator(
            backend=faulty, state_dir=self.state_dir, host_id="host-a", batch_size=2
        )

        # Fault A: Insufficient space blocks before staging starts
        faulty.override_available_bytes = 128
        with self.assertRaises(dm.MigrationError) as cm_sp:
            orch.run_upgrade(
                local_state={
                    "recipient_fingerprint": hm.recipient_fingerprint(recipient),
                    "last_committed_revision": "rev-cfg-1",
                    "local_config_complete": True,
                    "has_local_config": True,
                    "host_id": "host-a",
                }
            )
        self.assertEqual(cm_sp.exception.code, "insufficient_space")
        faulty.override_available_bytes = None

        # Fault B: Permission denied (403)
        faulty.fail_reads_with = dm.MigrationError("permission_denied", "403 forbidden")
        with self.assertRaises(dm.MigrationError) as cm_perm:
            orch.run_upgrade()
        self.assertEqual(cm_perm.exception.code, "permission_denied")
        faulty.fail_reads_with = None

        # Fault C: Mid-staging disconnect -> checkpoint persists -> resumes cleanly on retry!
        # Also inject a delta partition written by the old version during staging AND a pre-cutover config edit!
        local_cfg_state = {"rev": "rev-cfg-1", "payload": deepcopy(v1_payload)}
        synced_cands: dict[str, dict[str, object]] = {}

        def _sync_cand(
            *,
            batch_id: str,
            payload: dict[str, object],
            from_version: int,
            step_id: str = "",
        ) -> dict[str, object]:
            ct = hm.age_encrypt(_encode(payload), recipient, use_cli=False)
            rev = str(payload["revision"])
            meta = {
                "schema": hm.AGE_ENVELOPE_SCHEMA,
                "layout_version": 2,
                "envelope_version": 1,
                "payload_version": 2,
                "batch_id": batch_id,
                "revision": rev,
                "ciphertext_sha256": _sha256(ct),
                "ciphertext_bytes": len(ct),
                "recipient_fingerprint": hm.recipient_fingerprint(recipient),
                "verification_state": "ciphertext_verified",
            }
            base = f"{hm.REMOTE_CANDIDATES_PREFIX}/{batch_id}/{rev}"
            self.backend.write_and_verify(f"{base}/bundle.age", ct)
            self.backend.write_and_verify(f"{base}/bundle.meta.json", _encode(meta))
            rec = {
                "synced": True,
                "revision": rev,
                "remote_base": base,
                "ciphertext_sha256": meta["ciphertext_sha256"],
                "verification_state": "ciphertext_verified",
            }
            synced_cands[rev] = rec
            return rec

        def _commit_cand(bid: str, rev: str) -> dict[str, object]:
            rec = synced_cands[rev]
            ct = self.backend.read_bytes(f"{rec['remote_base']}/bundle.age")
            meta_bytes = self.backend.read_bytes(
                f"{rec['remote_base']}/bundle.meta.json"
            )
            self.backend.write_and_verify(f"{hm.REMOTE_AGE_REV_PREFIX}/{rev}.age", ct)
            self.backend.write_and_verify(
                f"{hm.REMOTE_AGE_REV_PREFIX}/{rev}.meta.json", meta_bytes
            )
            self.backend.write_and_verify(hm.REMOTE_AGE_LATEST, meta_bytes)
            return {"committed": True, "batch_id": bid, "revision": rev}

        # Fail after 5 writes during first staging attempt
        faulty.fail_after_n_writes = 5
        lstate = {
            "recipient_fingerprint": hm.recipient_fingerprint(recipient),
            "last_committed_revision": "rev-cfg-1",
            "local_config_complete": True,
            "has_local_config": True,
            "host_id": "host-a",
        }
        with self.assertRaises(dm.MigrationError) as cm_net:
            orch.run_upgrade(
                local_state=lstate,
                hooks=dm.UpgradeHooks(
                    check_local_config_revision=lambda: str(local_cfg_state["rev"]),
                    extract_local_payload=lambda _r, _b: deepcopy(
                        local_cfg_state["payload"]
                    ),  # type: ignore[arg-type]
                    sync_candidate_config=_sync_cand,
                    commit_candidate_batch=_commit_cand,
                ),
            )
        self.assertEqual(cm_net.exception.code, "remote_unreachable")
        # Old manifest is STILL v1 and checkpoint progress exists on disk!
        self.assertTrue(orch.progress_path.is_file())
        live_m = json.loads(
            self.backend.read_bytes(dm.ROOT_MANIFEST_PATH).decode("utf-8")
        )
        self.assertEqual(live_m["format_versions"]["layout_version"], 1)

        # Restore network; before resuming, simulate old version writing an incremental delta partition
        # AND operator changing CU budget from 120 -> 150 right before cutover!
        faulty.fail_after_n_writes = None
        delta_path = "data/history/2025/delta-02.json"
        self.backend.write_and_verify(
            delta_path,
            _make_partition_bytes(
                dataset="history",
                partition_id="hist-delta-02",
                format_version=1,
                records=[
                    {
                        "entity_id": "ENT-HISTORY-DELTA",
                        "ts_utc": "2026-01-01T15:00:00Z",
                        "value_dec": "109.5000",
                        "units": 42,
                    }
                ],
            ),
        )

        def _mutate_before_pause() -> None:
            local_cfg_state["rev"] = "rev-cfg-2-pre-switch"
            local_cfg_state["payload"]["research_v4"]["cu_budget_limit"] = "150"  # type: ignore[index]

        # Fault D: Inject crash BEFORE manifest_published -> recover cleanly rolls back pre-publish!
        with self.assertRaises(dm.MigrationError) as cm_crash1:
            orch.run_upgrade(
                local_state=lstate,
                hooks=dm.UpgradeHooks(
                    pause_writers=_mutate_before_pause,
                    check_local_config_revision=lambda: str(local_cfg_state["rev"]),
                    extract_local_payload=lambda _r, _b: deepcopy(
                        local_cfg_state["payload"]
                    ),  # type: ignore[arg-type]
                    sync_candidate_config=_sync_cand,
                    commit_candidate_batch=_commit_cand,
                    crash_at_journal_phase="before_manifest_publish",
                ),
            )
        self.assertEqual(cm_crash1.exception.code, "injected_crash")
        # Root manifest is STILL v1 (new readers NEVER see half-converted directory!)
        live_m2 = json.loads(
            self.backend.read_bytes(dm.ROOT_MANIFEST_PATH).decode("utf-8")
        )
        self.assertEqual(live_m2["format_versions"]["layout_version"], 1)
        rec1 = orch.recover_switch_journal()
        self.assertEqual(rec1["status"], "rolled_back_pre_publish")
        self.assertTrue(rec1["old_version_intact"])

        # Fault E: Inject crash AFTER manifest_published -> recover completes local_switched -> committed!
        switched_batches: list[str] = []
        with self.assertRaises(dm.MigrationError) as cm_crash2:
            orch.run_upgrade(
                local_state=lstate,
                hooks=dm.UpgradeHooks(
                    check_local_config_revision=lambda: str(local_cfg_state["rev"]),
                    extract_local_payload=lambda _r, _b: deepcopy(
                        local_cfg_state["payload"]
                    ),  # type: ignore[arg-type]
                    sync_candidate_config=_sync_cand,
                    commit_candidate_batch=_commit_cand,
                    switch_local_app=lambda bid, _m: switched_batches.append(bid),
                    crash_at_journal_phase="after_manifest_publish",
                ),
            )
        self.assertEqual(cm_crash2.exception.code, "injected_crash")
        self.assertEqual(switched_batches, [])
        rec2 = orch.recover_switch_journal(
            hooks=dm.UpgradeHooks(
                switch_local_app=lambda bid, _m: switched_batches.append(bid)
            )
        )
        self.assertEqual(rec2["status"], "committed")
        self.assertEqual(len(switched_batches), 1)
        # Delta partition WAS caught up and converted to v2!
        hist_paths = {
            p["path"] for p in rec2["manifest"]["datasets"]["history"]["partitions"]
        }
        self.assertIn(delta_path, hist_paths)
        # Latest committed age snapshot has the updated CU=150 from pre-cutover config resync!
        latest_meta = json.loads(
            self.backend.read_bytes(hm.REMOTE_AGE_LATEST).decode("utf-8")
        )
        latest_ct = self.backend.read_bytes(
            f"{hm.REMOTE_AGE_REV_PREFIX}/{latest_meta['revision']}.age"
        )
        latest_plain = json.loads(
            hm.age_decrypt(latest_ct, identity, use_cli=False).decode("utf-8")
        )
        self.assertEqual(latest_plain["research_v4"]["cu_budget_limit"], "150")

        # Cleanup MUST be refused while rollback window is active or restore is unverified!
        with self.assertRaises(dm.MigrationError) as cm_gc:
            orch.cleanup_unreferenced_objects(
                rollback_window_expired=False, restore_capability_verified=True
            )
        self.assertEqual(cm_gc.exception.code, "cleanup_blocked")

        # Rollback Test 1: With ZERO post-switch writes, direct rollback succeeds cleanly!
        rb_eval = orch.evaluate_rollback()
        self.assertTrue(rb_eval["direct_rollback_allowed"])
        rb_res = orch.execute_rollback()
        self.assertEqual(rb_res["status"], "rolled_back")
        self.assertEqual(rb_res["format_versions"]["layout_version"], 1)

        # Re-upgrade cleanly so we can test post-switch write blocking rollback!
        res_again = orch.run_upgrade(
            local_state=lstate,
            hooks=dm.UpgradeHooks(
                check_local_config_revision=lambda: str(local_cfg_state["rev"]),
                extract_local_payload=lambda _r, _b: deepcopy(
                    local_cfg_state["payload"]
                ),  # type: ignore[arg-type]
                sync_candidate_config=_sync_cand,
                commit_candidate_batch=_commit_cand,
            ),
        )
        self.assertEqual(res_again["status"], "committed")

        # Record a post-switch write (e.g. new market bar or revocation record) -> direct rollback BLOCKED!
        orch.record_post_switch_write(
            {"kind": "new_market_bar", "partition": "2026-01-02"}
        )
        with self.assertRaises(dm.MigrationError) as cm_rb_blk:
            orch.execute_rollback()
        self.assertEqual(
            cm_rb_blk.exception.code, "rollback_blocked_post_switch_writes"
        )
        self.assertTrue(cm_rb_blk.exception.details["preserve_new_data"])
        self.assertTrue(cm_rb_blk.exception.details["isolated_recovery_required"])
        # Active v2 manifest and post-switch write record are preserved untouched!
        post_m = json.loads(
            self.backend.read_bytes(dm.ROOT_MANIFEST_PATH).decode("utf-8")
        )
        self.assertEqual(post_m["format_versions"]["layout_version"], 2)
        self.assertEqual(len(post_m["post_switch_writes"]), 1)

        # After rollback window expires AND restore capability verified, GC cleans only unreferenced staging!
        gc_res = orch.cleanup_unreferenced_objects(
            rollback_window_expired=True, restore_capability_verified=True
        )
        self.assertTrue(gc_res["cleaned"])
        self.assertGreater(gc_res["deleted_count"], 0)
        # Referenced v2 partitions are STILL readable!
        for p in post_m["datasets"]["history"]["partitions"]:
            dm.read_partition_strict(
                self.backend.read_bytes(p["storage_path"]), expected_version=2
            )

    def test_concurrent_manifest_update_and_corrupted_readback_block_switch(
        self,
    ) -> None:
        _seed_legacy_fertile_baseline(
            self.backend, include_manifest=True, format_version=1
        )
        faulty = FaultInjectingBackend(self.backend)
        orch = dm.DriveUpgradeOrchestrator(
            backend=faulty, state_dir=self.state_dir, host_id="host-a"
        )

        # Corrupt readback on staging writes -> fails immediately, root manifest stays v1!
        faulty.corrupt_readback_prefix = dm.STAGING_PREFIX
        with self.assertRaises(dm.MigrationError) as cm_cor:
            orch.run_upgrade()
        self.assertEqual(cm_cor.exception.code, "remote_readback_mismatch")
        faulty.corrupt_readback_prefix = None

        # Concurrent writer mutates root manifest revision while staging -> cutover blocked!
        def _concurrent_writer() -> None:
            m = json.loads(
                self.backend.read_bytes(dm.ROOT_MANIFEST_PATH).decode("utf-8")
            )
            m["revision"] = "rev-foreign-writer"
            self.backend.write_and_verify(dm.ROOT_MANIFEST_PATH, _encode(m))

        with self.assertRaises(dm.MigrationError) as cm_conc:
            orch.run_upgrade(hooks=dm.UpgradeHooks(pause_writers=_concurrent_writer))
        self.assertEqual(cm_conc.exception.code, "concurrent_manifest_update")

    # ------------------------------------------------------------------
    # 7. Release Publication Gate Checks (`validate_release_gate` & `release-manifest.py`)
    # ------------------------------------------------------------------

    def test_release_gate_accepts_valid_spec_and_rejects_missing_predecessors_steps_or_checks(
        self,
    ) -> None:
        spec = dm.build_release_drive_format_spec(REPO)
        res = dm.validate_release_gate(spec, repo_root=REPO)
        self.assertTrue(res["passed"])
        self.assertIn("1.1.0", res["predecessor_chains"])
        self.assertIn("1.0.0", res["predecessor_chains"])

        # CLI gate check via release-manifest.py passes on current repo
        out = subprocess.check_output(
            [
                sys.executable,
                "-B",
                str(REPO / "scripts/release-manifest.py"),
                "check-drive-format",
                str(REPO),
            ],
            text=True,
        )
        self.assertTrue(json.loads(out)["passed"])

        # Negative gate tests: each omission MUST be rejected!
        bad_cases: list[tuple[str, dict[str, object]]] = []

        no_preds = deepcopy(spec)
        no_preds["predecessors"] = []
        bad_cases.append(("missing_predecessors", no_preds))

        bad_pred_sha = deepcopy(spec)
        bad_pred_sha["predecessors"][0]["artifact_sha256"] = "not-a-sha256"
        bad_cases.append(("invalid_predecessor_digest", bad_pred_sha))

        missing_step = deepcopy(spec)
        missing_step["adjacent_steps"] = []
        bad_cases.append(("missing_adjacent_step", missing_step))

        bad_conv_sha = deepcopy(spec)
        bad_conv_sha["converter"]["sha256"] = "0" * 64
        bad_cases.append(("converter_digest_mismatch", bad_conv_sha))

        missing_verif = deepcopy(spec)
        missing_verif["verification"]["fault_and_rollback_drill"] = False
        bad_cases.append(("missing_verification_flag", missing_verif))

        for name, bad_spec in bad_cases:
            with self.subTest(case=name), self.assertRaises(dm.MigrationError) as cm:
                dm.validate_release_gate(bad_spec, repo_root=REPO)
            self.assertEqual(cm.exception.code, "release_gate_failed")


if __name__ == "__main__":
    unittest.main()
