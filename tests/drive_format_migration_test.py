"""Comprehensive CI suite for Drive remote format upgrade, fresh-host phased migration,
encrypted config pubkey upgrade & recovery, fault injection, rollback protection, and
release gate enforcement (#311).

Exercises real `rclone` local-backend transport, ephemeral runtime age X25519 keys,
and strict synthetic predecessor writers — never touches real Google Drive or production keys.
"""

from __future__ import annotations

import hashlib
import json
import sqlite3
import struct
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


def _make_real_parquet_bytes(
    *,
    columns: list[tuple[str, int]],
    num_rows: int,
    kv_metadata: dict[str, str] | None = None,
) -> bytes:
    """Generate a real spec-compliant binary Apache Parquet file (PAR1 + data pages + Thrift Compact FileMetaData + footer_len + PAR1).

    `columns` is a list of `(column_name, physical_type_id)` where physical types follow parquet.thrift:
    1=INT32, 2=INT64, 5=DOUBLE, 6=BYTE_ARRAY.
    """
    body = bytearray(dm.PARQUET_MAGIC)

    def _i32(val: int) -> bytes:
        return dm._thrift_write_uvarint(dm._thrift_zigzag_encode(val))

    def _bin(raw: bytes) -> bytes:
        return dm._thrift_write_uvarint(len(raw)) + raw

    def _list_structs(items: list[bytes]) -> bytes:
        out = bytearray()
        n = len(items)
        if n < 15:
            out.append((n << 4) | 12)
        else:
            out.append((15 << 4) | 12)
            out.extend(dm._thrift_write_uvarint(n))
        for item in items:
            out.extend(item)
        return bytes(out)

    def _list_i32(vals: list[int]) -> bytes:
        out = bytearray()
        n = len(vals)
        if n < 15:
            out.append((n << 4) | 5)
        else:
            out.append((15 << 4) | 5)
            out.extend(dm._thrift_write_uvarint(n))
        for v in vals:
            out.extend(_i32(v))
        return bytes(out)

    def _list_bin(vals: list[bytes]) -> bytes:
        out = bytearray()
        n = len(vals)
        if n < 15:
            out.append((n << 4) | 8)
        else:
            out.append((15 << 4) | 8)
            out.extend(dm._thrift_write_uvarint(n))
        for v in vals:
            out.extend(_bin(v))
        return bytes(out)

    col_chunks: list[bytes] = []
    total_rg_bytes = 0
    for col_name, phys_type in columns:
        page_offset = len(body)
        # Synthesize PLAIN encoded data page bytes matching row count and physical type
        if phys_type == 1:
            page_payload = b"".join(struct.pack("<i", i + 1) for i in range(num_rows))
        elif phys_type == 2:
            page_payload = b"".join(
                struct.pack("<q", 1_700_000_000_000_000_000 + i * 60_000_000_000)
                for i in range(num_rows)
            )
        elif phys_type == 5:
            page_payload = b"".join(
                struct.pack("<d", 100.25 + i * 0.5) for i in range(num_rows)
            )
        else:
            vals = [f"{col_name}-{i}".encode() for i in range(num_rows)]
            page_payload = b"".join(struct.pack("<I", len(v)) + v for v in vals)
        # DataPageHeader (field 1=num_values, 2=encoding=PLAIN(0), 3=def_enc=RLE(3), 4=rep_enc=RLE(3))
        data_page_hdr = dm._thrift_encode_struct_fields(
            [(1, 5, _i32(num_rows)), (2, 5, _i32(0)), (3, 5, _i32(3)), (4, 5, _i32(3))]
        )
        # PageHeader (field 1=type=DATA_PAGE(0), 2=uncompressed_size, 3=compressed_size, 5=data_page_header)
        page_hdr = dm._thrift_encode_struct_fields(
            [
                (1, 5, _i32(0)),
                (2, 5, _i32(len(page_payload))),
                (3, 5, _i32(len(page_payload))),
                (5, 12, data_page_hdr),
            ]
        )
        chunk_bytes = page_hdr + page_payload
        body.extend(chunk_bytes)
        total_rg_bytes += len(chunk_bytes)

        # ColumnMetaData
        col_meta = dm._thrift_encode_struct_fields(
            [
                (1, 5, _i32(phys_type)),
                (2, 9, _list_i32([0])),  # encodings: [PLAIN]
                (3, 9, _list_bin([col_name.encode("utf-8")])),  # path_in_schema
                (4, 5, _i32(0)),  # codec: UNCOMPRESSED
                (5, 6, _i32(num_rows)),  # num_values
                (6, 6, _i32(len(chunk_bytes))),  # total_uncompressed_size
                (7, 6, _i32(len(chunk_bytes))),  # total_compressed_size
                (9, 6, _i32(page_offset)),  # data_page_offset
            ]
        )
        # ColumnChunk (field 2=file_offset, 3=meta_data)
        col_chunks.append(
            dm._thrift_encode_struct_fields(
                [(2, 6, _i32(page_offset)), (3, 12, col_meta)]
            )
        )

    # SchemaElement list: root group + one leaf per column
    schema_elems: list[bytes] = [
        dm._thrift_encode_struct_fields(
            [(4, 8, _bin(b"schema")), (5, 5, _i32(len(columns)))]
        )
    ]
    for col_name, phys_type in columns:
        schema_elems.append(
            dm._thrift_encode_struct_fields(
                [
                    (1, 5, _i32(phys_type)),
                    (3, 5, _i32(0)),  # REQUIRED
                    (4, 8, _bin(col_name.encode("utf-8"))),
                ]
            )
        )

    # RowGroup (field 1=columns, 2=total_byte_size, 3=num_rows)
    row_group = dm._thrift_encode_struct_fields(
        [
            (1, 9, _list_structs(col_chunks)),
            (2, 6, _i32(total_rg_bytes)),
            (3, 6, _i32(num_rows)),
        ]
    )

    fmd_fields: list[tuple[int, int, bytes]] = [
        (1, 5, _i32(1)),  # version = 1
        (2, 9, _list_structs(schema_elems)),
        (3, 6, _i32(num_rows)),
        (4, 9, _list_structs([row_group])),
    ]
    if kv_metadata:
        fmd_fields.append((5, 9, dm._thrift_encode_kv_list(kv_metadata)))
    fmd_fields.append((6, 8, _bin(b"fertile-v1.1.1-synthetic-writer")))

    footer = dm._thrift_encode_struct_fields(fmd_fields)
    return bytes(body) + footer + struct.pack("<I", len(footer)) + dm.PARQUET_MAGIC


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
        self.assertIn("1.1.1", res["predecessor_chains"])
        self.assertEqual(
            res["predecessor_chains"]["1.1.1"], ["legacy-v0-to-v1", "v1-to-v2"]
        )
        pred_111 = spec["predecessors"][0]
        self.assertEqual(pred_111["app_version"], "1.1.1")
        self.assertEqual(pred_111["fertile_commit"], dm.V1_1_1_FERTILE_COMMIT)
        self.assertEqual(pred_111["artifact_sha256"], dm.V1_1_1_ARTIFACT_SHA256)
        self.assertEqual(
            pred_111["artifact_sha256"],
            "1b9497fb9e9145b80cdadd19b13e668666eb955c59020d104aef8328f8999b88",
        )
        self.assertEqual(pred_111["components"], dm.V1_1_1_COMPONENTS)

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

        # Negative gate tests: each omission or fabricated predecessor MUST be rejected!
        bad_cases: list[tuple[str, dict[str, object]]] = []

        no_preds = deepcopy(spec)
        no_preds["predecessors"] = []
        bad_cases.append(("missing_predecessors", no_preds))

        bad_pred_sha = deepcopy(spec)
        bad_pred_sha["predecessors"][0]["artifact_sha256"] = "not-a-sha256"
        bad_cases.append(("invalid_predecessor_digest", bad_pred_sha))

        for field, changed in (
            ("artifact_sha256", "a" * 64),
            ("fertile_commit", "a" * 40),
            ("components", {**dm.V1_1_1_COMPONENTS, "finance": "b" * 40}),
            ("file_digests", {**dm.V1_1_1_FILE_DIGESTS, "VERSION": "c" * 64}),
            (
                "format_versions",
                {**pred_111["format_versions"], "layout_version": False},
            ),
        ):
            mismatched = deepcopy(spec)
            mismatched["predecessors"][0][field] = changed
            bad_cases.append((f"wrong_predecessor_{field}", mismatched))

        duplicate = deepcopy(spec)
        duplicate["predecessors"].append(deepcopy(pred_111))
        bad_cases.append(("duplicate_predecessor", duplicate))

        fake_label_sha = deepcopy(spec)
        fake_label_sha["predecessors"][0]["artifact_sha256"] = _sha256(
            b"fertile-format-lineage:1.1.1:legacy-v0"
        )
        bad_cases.append(("fabricated_placeholder_digest", fake_label_sha))

        nonexistent_ver = deepcopy(spec)
        nonexistent_ver["predecessors"][0]["app_version"] = "9.9.9"
        bad_cases.append(("version_not_in_releases_md", nonexistent_ver))

        bad_commit = deepcopy(spec)
        bad_commit["predecessors"][0]["fertile_commit"] = "not-a-git-sha"
        bad_cases.append(("invalid_fertile_commit", bad_commit))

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

    # ------------------------------------------------------------------
    # 8. Finding #5: Real Parquet Active + Cold Schema Variants & Unknown Object Block
    # ------------------------------------------------------------------

    def test_finding_5_real_parquet_active_and_cold_schema_variants_and_unknown_object_block(
        self,
    ) -> None:
        """Exact Finding #5 repro: real Parquet active & different-schema cold partitions MUST appear
        in `dry-run` affected_objects with rewrite_bytes > 0; unknown/corrupt files MUST block!"""
        pq_root = self.tmp / "parquet-repro-remote"
        (pq_root / "data/history/2025").mkdir(parents=True)
        (pq_root / "data/history/cold").mkdir(parents=True)

        active_pq = _make_real_parquet_bytes(
            columns=[
                ("ts_event", 2),
                ("symbol", 6),
                ("open", 5),
                ("high", 5),
                ("low", 5),
                ("close", 5),
                ("volume", 2),
            ],
            num_rows=5,
        )
        cold_pq = _make_real_parquet_bytes(
            columns=[
                ("ts", 2),
                ("ticker", 6),
                ("close", 5),
            ],
            num_rows=3,
        )
        (pq_root / "data/history/2025/active-bars.parquet").write_bytes(active_pq)
        (pq_root / "data/history/cold/2021-legacy-bars.parquet").write_bytes(cold_pq)

        # 1. Execute exact review command: scripts/drive_migration.py dry-run --local-remote <root>
        proc = subprocess.run(
            [
                sys.executable,
                "-B",
                str(REPO / "scripts/drive_migration.py"),
                "dry-run",
                "--local-remote",
                str(pq_root),
            ],
            capture_output=True,
            text=True,
            check=True,
        )
        plan = json.loads(proc.stdout)
        self.assertTrue(plan["dry_run"])
        self.assertEqual(len(plan["affected_objects"]), 2)
        affected_by_path = {obj["path"]: obj for obj in plan["affected_objects"]}
        self.assertIn("data/history/2025/active-bars.parquet", affected_by_path)
        self.assertIn("data/history/cold/2021-legacy-bars.parquet", affected_by_path)
        self.assertEqual(
            affected_by_path["data/history/2025/active-bars.parquet"][
                "storage_encoding"
            ],
            "parquet",
        )
        self.assertEqual(
            affected_by_path["data/history/2025/active-bars.parquet"]["columns"],
            ["ts_event", "symbol", "open", "high", "low", "close", "volume"],
        )
        self.assertEqual(
            affected_by_path["data/history/cold/2021-legacy-bars.parquet"]["columns"],
            ["ts", "ticker", "close"],
        )
        self.assertEqual(
            affected_by_path["data/history/cold/2021-legacy-bars.parquet"]["tier"],
            "cold",
        )
        self.assertNotEqual(
            affected_by_path["data/history/2025/active-bars.parquet"][
                "schema_signature"
            ],
            affected_by_path["data/history/cold/2021-legacy-bars.parquet"][
                "schema_signature"
            ],
        )
        self.assertEqual(plan["rewrite_bytes"], len(active_pq) + len(cold_pq))
        self.assertGreater(plan["rewrite_bytes"], 0)
        self.assertEqual(len(plan["datasets"]["history"]["schema_variants"]), 2)

        # 2. Real Parquet upgrade converts both active & cold partitions and passes strict v2 readback!
        pq_backend = dm.RcloneBackend(local_root=pq_root)
        self.addCleanup(pq_backend.close)
        orch = dm.DriveUpgradeOrchestrator(
            backend=pq_backend, state_dir=self.tmp / "pq-state", host_id="pq-host"
        )
        up_res = orch.run_upgrade()
        self.assertEqual(up_res["status"], "committed")
        hist_parts = up_res["manifest"]["datasets"]["history"]["partitions"]
        self.assertEqual(len(hist_parts), 2)
        for p_entry in hist_parts:
            staged_raw = pq_backend.read_bytes(p_entry["storage_path"])
            meta_v2 = dm.read_partition_strict(staged_raw, expected_version=2)
            self.assertEqual(meta_v2["storage_encoding"], "parquet")
            self.assertEqual(meta_v2["format_version"], 2)

        # 3. Unknown file under data/history/ MUST block (NEVER empty-set pass!)
        unk_root = self.tmp / "unknown-obj-remote"
        (unk_root / "data/history").mkdir(parents=True)
        (unk_root / "data/history/mystery.bin").write_bytes(b"\x00\x01unknown-payload")
        proc_unk = subprocess.run(
            [
                sys.executable,
                "-B",
                str(REPO / "scripts/drive_migration.py"),
                "dry-run",
                "--local-remote",
                str(unk_root),
            ],
            capture_output=True,
            text=True,
            check=False,
        )
        self.assertNotEqual(proc_unk.returncode, 0)
        unk_out = json.loads(proc_unk.stdout)
        self.assertEqual(unk_out["status"], "blocked")
        self.assertFalse(unk_out["hot_switch_allowed"])
        self.assertEqual(unk_out["error"]["code"], "unknown_partition_format")
        self.assertIn("mystery.bin", unk_out["error"]["message"])

        # 4. Corrupted .parquet file MUST block (NEVER silently ignored!)
        corrupt_root = self.tmp / "corrupt-pq-remote"
        (corrupt_root / "data/history").mkdir(parents=True)
        (corrupt_root / "data/history/broken.parquet").write_bytes(
            b"NOT_A_PARQUET_FILE"
        )
        proc_cor = subprocess.run(
            [
                sys.executable,
                "-B",
                str(REPO / "scripts/drive_migration.py"),
                "dry-run",
                "--local-remote",
                str(corrupt_root),
            ],
            capture_output=True,
            text=True,
            check=False,
        )
        self.assertNotEqual(proc_cor.returncode, 0)
        cor_out = json.loads(proc_cor.stdout)
        self.assertEqual(cor_out["status"], "blocked")
        self.assertFalse(cor_out["hot_switch_allowed"])
        self.assertEqual(cor_out["error"]["code"], "corrupted_parquet_partition")

    # ------------------------------------------------------------------
    # 9. Finding #5: Real `production_catalog.py` Artifact Compatibility in `dry-run`
    # ------------------------------------------------------------------

    def test_finding_5_production_catalog_manifest_recognized_cleanly_in_dry_run(
        self,
    ) -> None:
        """Exact Finding #5 repro: running real `production_catalog.UnifiedEquityCatalog.sync_to_drive`
        writing `data/universe/catalog-manifest.v1.json`, snapshot, and definitions.csv MUST be recognized
        as catalog metadata/index and NEVER raise `undeclared_partition_format`."""
        import production_catalog as pcat

        cat_remote = self.tmp / "catalog-remote"
        cat_remote.mkdir(parents=True)
        host_root = self.tmp / "catalog-host"
        (host_root / "data").mkdir(parents=True)

        # Write real UnifiedEquityCatalog data via production_catalog.py
        catalog = pcat.UnifiedEquityCatalog(host_root)
        catalog.record_new_listing(
            "AAPL",
            "XNAS",
            "stock",
            "2020-01-02",
            first_known_ns=1577923200_000_000_000,
            source="databento",
        )
        catalog.record_new_listing(
            "MSFT",
            "XNAS",
            "stock",
            "2020-01-02",
            first_known_ns=1577923200_000_000_000,
            source="databento",
        )

        # Minimal Drive proxy forwarding rclone commands to the real local-backend directory
        local_backend = dm.RcloneBackend(local_root=cat_remote)
        self.addCleanup(local_backend.close)

        class _LocalCatalogDrive:
            def run(self, *args: str, body: bytes = b"") -> bytes:
                cmd = args[0]
                rel = args[1].removeprefix("setup:").strip("/")
                if cmd == "lsjson":
                    return json.dumps(local_backend.list_entries(rel)).encode("utf-8")
                if cmd == "rcat":
                    local_backend.write_bytes(rel, body)
                    return b""
                if cmd == "cat":
                    return local_backend.read_bytes(rel)
                raise AssertionError(f"unexpected cmd {cmd}")

        sync_res = catalog.sync_to_drive(_LocalCatalogDrive())
        self.assertEqual(sync_res["status"], "synced")
        self.assertTrue(
            (cat_remote / "data/universe/catalog-manifest.v1.json").is_file()
        )
        self.assertTrue((cat_remote / "data/universe/definitions.csv").is_file())

        # Also place a real SQLite index under data/universe/ and baseline config CSVs
        idx_db = cat_remote / "data/universe/catalog-index.sqlite"
        conn = sqlite3.connect(str(idx_db))
        conn.execute("CREATE TABLE t (id INTEGER PRIMARY KEY)")
        conn.commit()
        conn.close()
        (cat_remote / "config").mkdir(exist_ok=True)
        (cat_remote / "config/equity-symbols.csv").write_text(
            "symbol\nAAPL\nMSFT\n", encoding="utf-8"
        )

        # Run exact CLI dry-run against the real production_catalog output
        proc = subprocess.run(
            [
                sys.executable,
                "-B",
                str(REPO / "scripts/drive_migration.py"),
                "dry-run",
                "--local-remote",
                str(cat_remote),
            ],
            capture_output=True,
            text=True,
            check=True,
        )
        plan = json.loads(proc.stdout)
        self.assertTrue(plan["dry_run"])
        meta_by_path = {m["path"]: m for m in plan["catalog_metadata"]}
        self.assertIn("data/universe/catalog-manifest.v1.json", meta_by_path)
        self.assertEqual(
            meta_by_path["data/universe/catalog-manifest.v1.json"]["kind"],
            "catalog_metadata",
        )
        self.assertEqual(
            meta_by_path["data/universe/catalog-manifest.v1.json"]["schema"],
            "equity-catalog-manifest.v1",
        )
        self.assertIn("data/universe/definitions.csv", meta_by_path)
        self.assertIn("data/universe/catalog-index.sqlite", meta_by_path)
        self.assertTrue(
            any(m["kind"] == "catalog_snapshot" for m in plan["catalog_metadata"])
        )
        self.assertIn("equity-symbols.csv", plan["config_csvs"])

    # ------------------------------------------------------------------
    # 10. Finding #4: Old Host A -> Export -> Blank Host B Write-Lock & Real Unlock Upgrade
    # ------------------------------------------------------------------

    def test_finding_4_host_a_to_blank_host_b_write_lock_and_real_unlock_migration(
        self,
    ) -> None:
        """Exact Finding #4 end-to-end repro on real `host_setup.Console` instances:
        1) Host B imports rclone -> `pending_unlock`, 0 remote writes;
        2) Host B attempts ThetaData / Databento / plain-config / age-bind saves -> ALL blocked with
           `migration_unlock_required`, 0 remote writes (including background monitor());
        3) Host B previews & confirms `age-unlock-apply` -> runs real FreshHostDriveMigration adjacent chain,
           converts Parquet partition in staging, publishes root `manifest.json`, advances state to `completed`,
           separates `files_restored` / `format_migration` / `business_effective`, keeps #308 trade auth OFF;
        4) Only after `completed` does Host B saving ThetaData succeed and sync to remote!"""
        from host_config import Refused, admin_token, initialize, private_dir
        from host_drive import Drive, export_migration_rclone_json
        from host_setup import Console

        class _TTY:
            def isatty(self) -> bool:
                return True

            def write(self, _text: str) -> int:
                return len(_text)

            def flush(self) -> None:
                return None

        def _make_console(name: str) -> tuple[Console, str, str]:
            root = self.tmp / name
            release = self.tmp / "releases" / ("c" * 40)
            release.mkdir(parents=True, exist_ok=True)
            if not (release / "fertile").exists():
                (release / "fertile").symlink_to(REPO)
            for d in ("run", "config", "cache", "data/replay", "data/finance-state"):
                (root / d).mkdir(parents=True, exist_ok=True)
            (root / "config/runtime.env").write_text(
                "FERTILE_MARKET_SOURCE=replay\nFERTILE_ENABLE_STRATEGY_SYNC=0\n",
                encoding="utf-8",
            )
            (root / "run/control.lock").touch(mode=0o600)
            priv = private_dir(root / "secrets")
            initialize(priv, "production", _TTY())
            key = admin_token(priv)
            app = Console(root, release)
            self.addCleanup(app.strategy.stop)
            sess = app.authenticate("login", key)
            return app, key, sess

        def _invoke(app: Console, sess: str, action: str, **kwargs: object) -> dict:
            return app.dispatch(action, kwargs, app.config.revision(), sess)

        # In-memory rclone store tracking exact remote write count!
        remote_root = self.tmp / "f4-remote"
        (remote_root / "data/history/2025").mkdir(parents=True)
        (remote_root / "config").mkdir(parents=True)
        (remote_root / "config/futures-roots.csv").write_text(
            "root\nES\n", encoding="utf-8"
        )
        pq_v1 = _make_real_parquet_bytes(
            columns=[("ts_event", 2), ("symbol", 6), ("close", 5)],
            num_rows=4,
        )
        (remote_root / "data/history/2025/bars.parquet").write_bytes(pq_v1)

        rclone_be = dm.RcloneBackend(local_root=remote_root)
        self.addCleanup(rclone_be.close)
        write_log: list[str] = []

        def _patched_drive_run(
            drive_self: Drive,
            *args: str,
            body: bytes = b"",
            candidate: bytes | None = None,
        ) -> bytes:
            if candidate is not None:
                from host_config import write as cfg_write

                cfg_write(drive_self.path, candidate)
            cmd = args[0]
            rel = args[1].removeprefix("setup:").strip("/") if len(args) > 1 else ""
            if cmd == "lsf":
                return b""
            if cmd == "lsjson":
                return json.dumps(rclone_be.list_entries(rel)).encode("utf-8")
            if cmd == "cat":
                raw = rclone_be.read_bytes_optional(rel)
                if raw is None:
                    raise Refused("drive")
                return raw
            if cmd == "rcat":
                write_log.append(rel)
                rclone_be.write_bytes(rel, body)
                return b""
            if cmd == "mkdir":
                write_log.append(f"mkdir:{rel}")
                rclone_be.mkdir(rel)
                return b""
            raise AssertionError(f"unexpected drive cmd: {cmd}")

        setup_conf = (
            "[setup]\n"
            "type = drive\n"
            "scope = drive.file\n"
            "root_folder_id = synthetic-f4-root-folder-001\n"
            'token = {"access_token":"syn-acc-1","token_type":"Bearer","refresh_token":"syn-ref-1"}\n'
        )
        raw_identity, recipient = hm.generate_ephemeral_keypair(prefer_cli=False)
        host_a, _, sess_a = _make_console("f4-host-a")
        host_b, _, sess_b = _make_console("f4-host-b")

        with patch.object(Drive, "run", new=_patched_drive_run):
            # Host A binds Drive, configures Databento/ThetaData, binds age public key (writes commit.json, no manifest.json yet)
            _invoke(host_a, sess_a, "drive", profile=setup_conf)
            # Clear preflight lock on old Host A (simulating existing v1.1.1 host before upgrade)
            (host_a.config.directory / "fresh-host-migration.json").unlink(
                missing_ok=True
            )
            _invoke(host_a, sess_a, "databento", value="dbk-f4-old-host-a-123456")
            _invoke(host_a, sess_a, "theta", value="thk-f4-old-host-a-123456")
            _invoke(host_a, sess_a, "age-bind", recipient=recipient)
            exported_json = json.dumps(export_migration_rclone_json(host_a.config))

            # ---- Blank Host B: Step 1 import rclone ----
            writes_before_b = len(write_log)
            step1 = _invoke(host_b, sess_b, "drive", profile=exported_json)
            self.assertEqual(step1["driveFormatPreflight"]["state"], "pending_unlock")
            self.assertFalse(step1["driveFormatPreflight"]["business_writes_allowed"])
            self.assertEqual(
                len(write_log),
                writes_before_b,
                "Step 1 rclone import MUST perform ZERO remote writes!",
            )

            # ---- Blank Host B: Pending-unlock global write lock (Finding #4 exact repro!) ----
            for blocked_action, blocked_args in (
                ("theta", {"value": "thk-should-be-blocked-123"}),
                ("databento", {"value": "dbk-should-be-blocked-123"}),
                ("plain-config-save", {"value": {"risk_rules": {"max_dd": "5"}}}),
                ("age-bind", {"recipient": recipient}),
                ("age-retry-sync", {}),
            ):
                with self.subTest(blocked_action=blocked_action):
                    with self.assertRaises(Refused) as cm_blk:
                        _invoke(host_b, sess_b, blocked_action, **blocked_args)
                    self.assertEqual(str(cm_blk.exception), "migration_unlock_required")
            # Background monitor() must ALSO perform ZERO remote writes while pending_unlock!
            host_b.monitor()
            self.assertEqual(
                len(write_log),
                writes_before_b,
                "Blocked writes + monitor() during pending_unlock MUST perform ZERO remote writes!",
            )

            # ---- Blank Host B: Step 2 preview & confirm unlock -> REAL step-by-step migration! ----
            preview = _invoke(
                host_b, sess_b, "age-unlock-preview", identity=raw_identity
            )["preview"]
            apply_res = _invoke(
                host_b,
                sess_b,
                "age-unlock-apply",
                ticket=preview["ticket"],
                confirm_overwrite=False,
                confirm_takeover_isolated=True,
            )
            unlock = apply_res["unlock"]
            self.assertTrue(unlock["restored"])

            # Distinct 3-layer report in unlock response
            self.assertTrue(unlock["files_restored"]["verified"])
            self.assertTrue(unlock["files_restored"]["age_decrypted"])
            self.assertEqual(unlock["format_migration"]["status"], "migrated")
            self.assertEqual(unlock["format_migration"]["state"], "completed")
            self.assertTrue(unlock["format_migration"]["manifest_published"])
            self.assertIsNotNone(unlock["format_migration"]["manifest_summary"])
            self.assertFalse(unlock["business_effective"]["trade_execution_armed"])
            self.assertFalse(unlock["business_effective"]["live_trading_auto_enabled"])
            self.assertFalse(host_b.strategy.subaccounts.armed_channels["paper"])
            self.assertFalse(host_b.strategy.subaccounts.armed_channels["live"])

            # Migration state MUST advance from pending_unlock -> completed, and root manifest.json MUST exist!
            mig_status = _invoke(host_b, sess_b, "drive-migration-status")[
                "driveFormatState"
            ]
            self.assertEqual(mig_status["state"], "completed")
            self.assertTrue(mig_status["business_writes_allowed"])
            root_manifest_bytes = rclone_be.read_bytes_optional(dm.ROOT_MANIFEST_PATH)
            self.assertIsNotNone(root_manifest_bytes)
            assert root_manifest_bytes is not None
            root_manifest = json.loads(root_manifest_bytes.decode("utf-8"))
            self.assertEqual(root_manifest["format_versions"]["layout_version"], 2)
            # The Parquet partition was converted to v2 and referenced in root manifest.json!
            hist_parts = root_manifest["datasets"]["history"]["partitions"]
            self.assertEqual(len(hist_parts), 1)
            self.assertEqual(hist_parts[0]["format_version"], 2)
            staged_pq = rclone_be.read_bytes(hist_parts[0]["storage_path"])
            self.assertEqual(
                dm.read_partition_strict(staged_pq, expected_version=2)[
                    "storage_encoding"
                ],
                "parquet",
            )

            # ---- Step 3: ONLY AFTER takeover completes does saving ThetaData succeed & sync! ----
            writes_after_unlock = len(write_log)
            _invoke(host_b, sess_b, "theta", value="thk-after-completed-takeover-999")
            self.assertGreater(len(write_log), writes_after_unlock)

    # ------------------------------------------------------------------
    # 11. Finding #4: Formal Upgrade Entrypoints (`admin_upgrade.py` & `fertile_admin.py`)
    # ------------------------------------------------------------------

    def test_finding_4_formal_upgrade_entrypoints_admin_upgrade_and_fertile_admin(
        self,
    ) -> None:
        """Exercise real `admin_upgrade.py` and `fertile_admin.py drive-migrate` entrypoints:
        dry-run (0 writes) -> real upgrade with immediate #313 config sync + crash recovery ->
        idempotent repeat run -> post-switch write blocks direct rollback."""
        entry_remote = self.tmp / "formal-entry-remote"
        entry_state = self.tmp / "formal-entry-state"
        entry_root = self.tmp / "formal-entry-host"
        (entry_root / "secrets").mkdir(parents=True)
        entry_state.mkdir(parents=True)

        be = dm.RcloneBackend(local_root=entry_remote)
        self.addCleanup(be.close)
        _, recipient = hm.generate_ephemeral_keypair(prefer_cli=False)
        v1_payload = _make_v1_config_payload(
            revision="rev-entry-v1", batch_id="batch-entry-v1"
        )
        _seed_legacy_fertile_baseline(
            be,
            include_manifest=True,
            format_version=1,
            recipient=recipient,
            payload=v1_payload,
            include_cold_partitions=True,
        )
        # Add a real v1 Parquet partition alongside baseline datasets
        real_pq = _make_real_parquet_bytes(
            columns=[("ts_event", 2), ("symbol", 6), ("close", 5)],
            num_rows=3,
        )
        be.write_and_verify("data/history/2025/real-bars.parquet", real_pq)

        # 1. `fertile_admin.py drive-migrate --dry-run` performs ZERO remote writes
        before_files = sorted(
            str(p.relative_to(entry_remote))
            for p in entry_remote.rglob("*")
            if p.is_file()
        )
        dry_proc = subprocess.run(
            [
                sys.executable,
                "-B",
                str(REPO / "scripts/fertile_admin.py"),
                "drive-migrate",
                "--dry-run",
                "--local-remote",
                str(entry_remote),
            ],
            capture_output=True,
            text=True,
            check=True,
        )
        dry_plan = json.loads(dry_proc.stdout)
        self.assertTrue(dry_plan["dry_run"])
        self.assertGreater(dry_plan["rewrite_bytes"], 0)
        after_dry_files = sorted(
            str(p.relative_to(entry_remote))
            for p in entry_remote.rglob("*")
            if p.is_file()
        )
        self.assertEqual(before_files, after_dry_files)

        # 2. `admin_upgrade.execute_drive_upgrade` with immediate #313 candidate config sync & crash recovery
        synced_candidates: dict[str, dict[str, object]] = {}
        fp = hm.recipient_fingerprint(recipient)
        local_state = {
            "recipient_fingerprint": fp,
            "last_committed_revision": "rev-entry-v1",
            "local_config_complete": True,
            "has_local_config": True,
            "host_id": "entry-prod-host",
        }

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
                "payload_version": from_version,
                "batch_id": batch_id,
                "revision": rev,
                "generation": 2,
                "ciphertext_sha256": _sha256(ct),
                "ciphertext_bytes": len(ct),
                "recipient_fingerprint": fp,
                "verification_state": "ciphertext_verified",
                "created_at": "2026-01-02T00:00:00Z",
            }
            base = f"{hm.REMOTE_CANDIDATES_PREFIX}/{batch_id}/{rev}"
            be.write_and_verify(f"{base}/bundle.age", ct)
            be.write_and_verify(f"{base}/bundle.meta.json", _encode(meta))
            rec = {
                "synced": True,
                "batch_id": batch_id,
                "revision": rev,
                "remote_base": base,
                "ciphertext_sha256": meta["ciphertext_sha256"],
                "verification_state": "ciphertext_verified",
            }
            synced_candidates[rev] = rec
            return rec

        def _commit_cand(bid: str, rev: str) -> dict[str, object]:
            rec = synced_candidates[rev]
            ct_r = be.read_bytes(f"{rec['remote_base']}/bundle.age")
            m_r = be.read_bytes(f"{rec['remote_base']}/bundle.meta.json")
            be.write_and_verify(f"{hm.REMOTE_AGE_REV_PREFIX}/{rev}.age", ct_r)
            be.write_and_verify(f"{hm.REMOTE_AGE_REV_PREFIX}/{rev}.meta.json", m_r)
            be.write_and_verify(hm.REMOTE_AGE_LATEST, m_r)
            return {"committed": True, "batch_id": bid, "revision": rev}

        target_manifest = {
            "fertile_version": "1.2.0",
            "drive_format": dm.build_release_drive_format_spec(REPO),
        }
        with patch.object(ahost, "ROOT", entry_root):
            # Inject crash right before manifest publish -> recover_drive_upgrade safely rolls back pre-publish!
            with self.assertRaises(dm.MigrationError) as cm_crash:
                admin_upgrade.execute_drive_upgrade(
                    {},
                    target_manifest,
                    backend=be,
                    local_state=local_state,
                    state_dir=entry_state,
                    hooks=dm.UpgradeHooks(
                        crash_at_journal_phase="before_manifest_publish",
                        extract_local_payload=lambda rev, bid: deepcopy(v1_payload),
                        sync_candidate_config=_sync_cand,
                        commit_candidate_batch=_commit_cand,
                    ),
                )
            self.assertEqual(cm_crash.exception.code, "injected_crash")
            rec_res = admin_upgrade.recover_drive_upgrade(
                backend=be, state_dir=entry_state
            )
            self.assertEqual(rec_res["status"], "rolled_back_pre_publish")
            self.assertTrue(rec_res["old_version_intact"])

            # Re-run execute_drive_upgrade cleanly -> resumes staged progress & commits v2!
            commit_res = admin_upgrade.execute_drive_upgrade(
                {},
                target_manifest,
                backend=be,
                local_state=local_state,
                state_dir=entry_state,
                hooks=dm.UpgradeHooks(
                    extract_local_payload=lambda rev, bid: deepcopy(v1_payload),
                    sync_candidate_config=_sync_cand,
                    commit_candidate_batch=_commit_cand,
                ),
            )
            self.assertEqual(commit_res["status"], "committed")
            self.assertEqual(
                commit_res["manifest"]["format_versions"]["layout_version"], 2
            )

        # 3. Repeat execution via `fertile_admin.py drive-migrate --execute` is idempotent no-op!
        repeat_proc = subprocess.run(
            [
                sys.executable,
                "-B",
                str(REPO / "scripts/fertile_admin.py"),
                "drive-migrate",
                "--execute",
                "--local-remote",
                str(entry_remote),
                "--state-dir",
                str(entry_state),
                "--host-id",
                "entry-prod-host",
            ],
            capture_output=True,
            text=True,
            check=True,
        )
        repeat_out = json.loads(repeat_proc.stdout)
        self.assertEqual(repeat_out["status"], "already_current")
        self.assertEqual(repeat_out["rewritten_partitions"], 0)

        # 4. Rollback check allowed before new writes; blocked after a post-switch write!
        chk_ok = subprocess.run(
            [
                sys.executable,
                "-B",
                str(REPO / "scripts/fertile_admin.py"),
                "drive-migrate",
                "--rollback-check",
                "--local-remote",
                str(entry_remote),
                "--state-dir",
                str(entry_state),
            ],
            capture_output=True,
            text=True,
            check=True,
        )
        self.assertTrue(json.loads(chk_ok.stdout)["direct_rollback_allowed"])

        # Record a post-switch business write -> direct rollback MUST be blocked!
        orch_post = dm.DriveUpgradeOrchestrator(
            backend=be, state_dir=entry_state, host_id="entry-prod-host"
        )
        orch_post.record_post_switch_write(
            {
                "kind": "new_market_bar",
                "dataset": "history",
                "path": "data/history/2026/new.parquet",
            }
        )
        chk_blocked = subprocess.run(
            [
                sys.executable,
                "-B",
                str(REPO / "scripts/fertile_admin.py"),
                "drive-migrate",
                "--rollback-check",
                "--local-remote",
                str(entry_remote),
                "--state-dir",
                str(entry_state),
            ],
            capture_output=True,
            text=True,
            check=True,
        )
        chk_blocked_doc = json.loads(chk_blocked.stdout)
        self.assertFalse(chk_blocked_doc["direct_rollback_allowed"])
        self.assertTrue(chk_blocked_doc["preserve_new_data"])
        with patch.object(ahost, "ROOT", entry_root):
            with self.assertRaises(dm.MigrationError) as cm_rb:
                admin_upgrade.rollback_drive_upgrade(backend=be, state_dir=entry_state)
            self.assertEqual(
                cm_rb.exception.code, "rollback_blocked_post_switch_writes"
            )

    # ------------------------------------------------------------------
    # 12. Recheck #1 (P0): Default Upgrade Entry Must NEVER Skip Age Conversion
    # ------------------------------------------------------------------

    def test_recheck_1_default_upgrade_entry_fail_closed_and_pubkey_auto_sync_and_apply_recover(
        self,
    ) -> None:
        """Reproduce Recheck #1 (`formal.py`):
        1) Host with only publisher_id/recipient_fingerprint/last_committed_revision (missing local
           config files) calling DEFAULT `admin_upgrade.execute_drive_upgrade({}, target, backend=be)`
           MUST refuse (`require_holder_unlock`), keep root manifest v1, and leave remote `config/`
           byte-for-byte unchanged!
        2) Direct `DriveUpgradeOrchestrator.run_upgrade()` with config upgrade required but missing
           config hooks MUST fail closed (`missing_config_migration_hooks`)!
        3) Complete local host at matching revision & digest (pubkey ONLY, NO private key) calling
           DEFAULT `admin_upgrade.execute_drive_upgrade({}, target, backend=be)` (zero custom hooks!)
           MUST convert & readback-verify encrypted config to `payload_version=2`, publish v2 root
           manifest, and let an independent recovery host decrypt `payload_version == 2` matching
           the final manifest batch & revision!
        4) Crash in `admin_upgrade.apply()` between remote manifest publish and local release switch
           MUST recover cleanly via `admin_upgrade.recover()` into the exact same batch!"""
        import production_policy as policy
        from host_config import Config, private_dir
        from host_config import write as cfg_write

        # --- Subtest A: Incomplete local host (exact formal.py reproduction!) ---
        inc_remote = self.tmp / "recheck1-incomplete-remote"
        inc_root = self.tmp / "recheck1-incomplete-host"
        (inc_root / "secrets").mkdir(parents=True)
        be_inc = dm.RcloneBackend(local_root=inc_remote)
        self.addCleanup(be_inc.close)

        identity, recipient = hm.generate_ephemeral_keypair(prefer_cli=False)
        fp = hm.recipient_fingerprint(recipient)
        v1_payload = _make_v1_config_payload(
            revision="rev-recheck1-v1", batch_id="batch-recheck1-v1"
        )
        _seed_legacy_fertile_baseline(
            be_inc,
            include_manifest=True,
            format_version=1,
            recipient=recipient,
            payload=v1_payload,
            include_cold_partitions=False,
        )
        # Seed ONLY migration-state.json with publisher_id + fingerprint + last_committed_revision
        # (intentionally missing recipient pubkey, production.json, credentials, plain config!)
        (inc_root / "secrets/migration-state.json").write_bytes(
            _encode(
                {
                    "schema": "fertile-migration-state.v1",
                    "publisher_id": "pub-incomplete-host",
                    "recipient_fingerprint": fp,
                    "last_committed_revision": "rev-recheck1-v1",
                }
            )
        )
        config_before = self._snapshot_tree(inc_remote / "config")
        target_manifest = {
            "fertile_version": "1.2.0",
            "drive_format": dm.build_release_drive_format_spec(REPO),
        }

        with (
            patch.object(ahost, "ROOT", inc_root),
            patch.object(ahost, "helper", return_value=None),
        ):
            with self.assertRaises(dm.MigrationError) as cm_inc:
                admin_upgrade.execute_drive_upgrade({}, target_manifest, backend=be_inc)
            self.assertEqual(cm_inc.exception.code, "require_holder_unlock")

        # Root manifest MUST remain v1 and remote config/ MUST be byte-for-byte unchanged!
        manifest_after_inc = json.loads(
            be_inc.read_bytes(dm.ROOT_MANIFEST_PATH).decode("utf-8")
        )
        self.assertEqual(manifest_after_inc["format_versions"]["layout_version"], 1)
        self.assertEqual(
            manifest_after_inc["format_versions"]["config"]["payload_version"], 1
        )
        self.assertEqual(self._snapshot_tree(inc_remote / "config"), config_before)

        # --- Subtest B: Fail-closed orchestrator rejects missing config hooks even with forged local_state ---
        orch_forged = dm.DriveUpgradeOrchestrator(
            backend=be_inc,
            state_dir=self.tmp / "recheck1-forged-state",
            host_id="pub-forged",
        )
        with self.assertRaises(dm.MigrationError) as cm_hooks:
            orch_forged.run_upgrade(
                local_state={
                    "recipient_fingerprint": fp,
                    "last_committed_revision": "rev-recheck1-v1",
                    "local_config_complete": True,
                    "has_local_config": True,
                    "host_id": "pub-forged",
                },
                hooks=dm.UpgradeHooks(),
            )
        self.assertEqual(cm_hooks.exception.code, "missing_config_migration_hooks")
        self.assertEqual(
            json.loads(be_inc.read_bytes(dm.ROOT_MANIFEST_PATH).decode("utf-8"))[
                "format_versions"
            ]["layout_version"],
            1,
        )

        # --- Subtest C: Complete local host (pubkey ONLY, NO private key!) calling DEFAULT entry ---
        ok_remote = self.tmp / "recheck1-complete-remote"
        ok_root = self.tmp / "recheck1-complete-host"
        ok_root.mkdir(parents=True, exist_ok=True)
        private_dir(ok_root / "secrets")
        be_ok = dm.RcloneBackend(local_root=ok_remote)
        self.addCleanup(be_ok.close)

        _seed_legacy_fertile_baseline(
            be_ok,
            include_manifest=True,
            format_version=1,
            recipient=recipient,
            payload=v1_payload,
            include_cold_partitions=True,
        )
        remote_v1_meta = dm._load_remote_config_meta(dm.ReadOnlyBackendView(be_ok))
        assert remote_v1_meta is not None

        def _populate_complete_local_host(host_dir: Path, ref_meta: dict) -> None:
            (host_dir / "cache").mkdir(parents=True, exist_ok=True)
            sec = private_dir(host_dir / "secrets")
            cfg_write(
                sec / "setup-rclone.conf",
                (
                    b"[setup]\n"
                    b"type = drive\n"
                    b"scope = drive.file\n"
                    b"root_folder_id = synthetic-recheck1-folder-001\n"
                    b'token = {"access_token":"syn-r1","token_type":"Bearer","refresh_token":"syn-r1"}\n'
                ),
            )
            cfg_obj = Config(host_dir)
            cfg_obj.save(
                {
                    "databento": "db-recheck1-secret-123456",
                    "theta": "td-recheck1-secret-123456",
                }
            )
            base_prod = {
                k: v
                for k, v in policy.current(cfg_obj).items()
                if k not in ("key", "password", "legacy")
            }
            prod_doc = policy.persisted(
                {
                    **base_prod,
                    "primary": "recheck1-primary-folder-01",
                    "databento": True,
                    "eq_mini": True,
                    "eq_mini_mode": "live_and_history",
                    "eq_mini_start": "2025-01-02",
                    "eq_mini_end": "2025-12-31",
                    "eq_mini_end_mode": "fixed",
                    "eq_daily": True,
                    "eq_daily_start": "2024-01-02",
                    "eq_daily_end": "",
                    "eq_daily_end_mode": "continuous",
                    "theta": "pro",
                    "ib": False,
                    "budget_gib": 48,
                    "key": "1" * 64,
                    "password": "",
                }
            )
            cfg_obj.save({"production": prod_doc})
            cfg_write(
                sec / "plain-migration-config.json",
                _encode(
                    {
                        **deepcopy(hm.DEFAULT_PLAIN_CONFIG),
                        "risk_rules": {"max_drawdown_pct": "11.5"},
                    }
                ),
            )
            cfg_write(
                sec / "research-dispatcher.json",
                _encode(
                    {
                        "colab_account_email": "researcher@example.invalid",
                        "cu_budget_limit": "120",
                        "low_cu_threshold": "15",
                        "max_concurrent_sessions": 2,
                    }
                ),
            )
            cfg_write(
                sec / "migration-state.json",
                _encode(
                    {
                        "schema": "fertile-migration-state.v1",
                        "publisher_id": "pub-complete-host",
                        "recipient": recipient,
                        "recipient_fingerprint": fp,
                        "generation": 1,
                        "last_committed_revision": ref_meta["revision"],
                        "last_committed_batch_id": ref_meta["batch_id"],
                        "last_committed_ciphertext_sha256": ref_meta[
                            "ciphertext_sha256"
                        ],
                        "remote_latest_meta": ref_meta,
                    }
                ),
            )

            # Missing provenance must never silently promote a legacy local copy.
            no_proof = dm.inspect_local_host_config_state(host_dir)
            self.assertFalse(no_proof["local_config_complete"])
            self.assertIn("missing_local_config_proof", no_proof["missing_reasons"])
            # Reproduce the protected local record written at a verified commit.
            state_doc = json.loads((sec / "migration-state.json").read_bytes())
            state_doc["local_config_proof"] = hm.local_config_proof(
                dm.extract_local_host_payload(host_dir),
                dm._load_host_plain_config(host_dir),
                ref_meta,
            )
            cfg_write(sec / "migration-state.json", _encode(state_doc))

        _populate_complete_local_host(ok_root, remote_v1_meta)
        self.assertTrue(
            dm.inspect_local_host_config_state(ok_root, backend=be_ok)[
                "local_config_complete"
            ]
        )
        # A remaining valid credential and matching remote metadata do not prove completeness.
        theta_file = Config(ok_root).theta
        research_file = ok_root / "secrets/research-dispatcher.json"
        original_pointer = be_ok.read_bytes(hm.REMOTE_AGE_LATEST)
        for lost_file in (theta_file, research_file):
            saved_file = lost_file.read_bytes()
            lost_file.unlink()
            with self.subTest(missing=lost_file.name):
                incomplete = dm.inspect_local_host_config_state(ok_root, backend=be_ok)
                self.assertFalse(incomplete["local_config_complete"])
                self.assertIn(
                    "local_config_proof_mismatch", incomplete["missing_reasons"]
                )
                self.assertEqual(
                    be_ok.read_bytes(hm.REMOTE_AGE_LATEST), original_pointer
                )
            cfg_write(lost_file, saved_file)
        budget_doc = json.loads(research_file.read_bytes())
        cfg_write(research_file, _encode({**budget_doc, "cu_budget_limit": "121"}))
        self.assertFalse(
            dm.inspect_local_host_config_state(ok_root, backend=be_ok)[
                "local_config_complete"
            ]
        )
        cfg_write(research_file, _encode(budget_doc))
        # Ensure ZERO age private key exists anywhere under host root!
        for p in ok_root.rglob("*"):
            if p.is_file():
                self.assertNotIn(b"AGE-SECRET-KEY-1", p.read_bytes().upper())

        with (
            patch.object(ahost, "ROOT", ok_root),
            patch.object(ahost, "helper", return_value=None),
        ):
            # Call DEFAULT entry WITHOUT passing hooks or local_state!
            res_ok = admin_upgrade.execute_drive_upgrade(
                {}, target_manifest, backend=be_ok
            )
        self.assertEqual(res_ok["status"], "committed")
        self.assertEqual(res_ok["manifest"]["format_versions"]["layout_version"], 2)
        self.assertEqual(
            res_ok["manifest"]["format_versions"]["config"]["payload_version"], 2
        )

        # Independent recovery end decrypts remote latest snapshot using ephemeral private key!
        live_meta = dm._load_remote_config_meta(dm.ReadOnlyBackendView(be_ok))
        assert live_meta is not None
        self.assertEqual(live_meta["payload_version"], 2)
        self.assertEqual(live_meta["batch_id"], res_ok["manifest"]["batch_id"])
        self.assertEqual(
            live_meta["revision"], res_ok["manifest"]["config_snapshot"]["revision"]
        )
        live_ct = be_ok.read_bytes(live_meta["age_path"])
        self.assertEqual(_sha256(live_ct), live_meta["ciphertext_sha256"])
        decrypted = json.loads(
            hm.age_decrypt(live_ct, identity, use_cli=False).decode("utf-8")
        )
        self.assertEqual(decrypted["payload_version"], 2)
        self.assertEqual(decrypted["batch_id"], res_ok["manifest"]["batch_id"])
        self.assertEqual(
            decrypted["credentials"]["databento"], "db-recheck1-secret-123456"
        )
        self.assertEqual(decrypted["collection"]["eq_mini_end"], "2025-12-31")
        self.assertEqual(decrypted["collection"]["eq_daily_end_mode"], "continuous")
        self.assertEqual(decrypted["research_v4"]["cu_budget_limit"], "120")

        # --- Subtest D: Crash between remote commit & local switch in admin_upgrade.apply -> recover() ---
        rec_remote = self.tmp / "recheck1-apply-remote"
        rec_root = self.tmp / "recheck1-apply-host"
        rec_root.mkdir(parents=True, exist_ok=True)
        private_dir(rec_root / "secrets")
        be_rec = dm.RcloneBackend(local_root=rec_remote)
        self.addCleanup(be_rec.close)
        _seed_legacy_fertile_baseline(
            be_rec,
            include_manifest=True,
            format_version=1,
            recipient=recipient,
            payload=v1_payload,
            include_cold_partitions=False,
        )
        rec_v1_meta = dm._load_remote_config_meta(dm.ReadOnlyBackendView(be_rec))
        assert rec_v1_meta is not None
        _populate_complete_local_host(rec_root, rec_v1_meta)

        old_sha = "a" * 40
        new_sha = "b" * 40
        (rec_root / "releases" / old_sha).mkdir(parents=True)
        (rec_root / "releases" / new_sha).mkdir(parents=True)
        (rec_root / "current").symlink_to(rec_root / "releases" / old_sha)
        (rec_root / "releases" / new_sha / "receipt.json").write_bytes(
            _encode({"manifest": target_manifest})
        )
        switched_releases: list[str] = []

        def _fake_trx_apply(target_rel: str) -> None:
            switched_releases.append(target_rel)
            cur_link = rec_root / "current"
            cur_link.unlink(missing_ok=True)
            cur_link.symlink_to(rec_root / "releases" / target_rel)

        with (
            patch.object(ahost, "ROOT", rec_root),
            patch.object(ahost, "helper", return_value=None),
            patch.multiple(
                trx,
                STATE=rec_root,
                PENDING=rec_root / "pending.json",
                apply=_fake_trx_apply,
            ),
        ):
            # Inject crash RIGHT AFTER remote manifest_published and BEFORE local trx.apply(new_sha)
            with self.assertRaises(dm.MigrationError) as cm_split:
                admin_upgrade.apply(
                    new_sha,
                    maintenance=True,
                    drive_backend=be_rec,
                    drive_hooks=dm.UpgradeHooks(
                        crash_at_journal_phase="after_manifest_publish"
                    ),
                )
            self.assertEqual(cm_split.exception.code, "injected_crash")
            self.assertEqual(switched_releases, [])
            self.assertEqual(trx.current(), old_sha)
            self.assertTrue((rec_root / "secrets/drive-switch-journal.json").is_file())

            # admin_upgrade.recover() finishes the local release switch idempotently to the SAME batch!
            rec_out = admin_upgrade.recover(None, drive_backend=be_rec)
            self.assertEqual(rec_out["status"], "committed")
            self.assertEqual(switched_releases, [new_sha])
            self.assertEqual(trx.current(), new_sha)
            self.assertFalse((rec_root / "secrets/drive-switch-journal.json").is_file())
            final_rec_meta = dm._load_remote_config_meta(dm.ReadOnlyBackendView(be_rec))
            assert final_rec_meta is not None
            self.assertEqual(final_rec_meta["payload_version"], 2)
            self.assertEqual(
                final_rec_meta["batch_id"], rec_out["manifest"]["batch_id"]
            )

    # ------------------------------------------------------------------
    # 13. Recheck #2 (P0): Same-Format Direct Restore MUST Enforce Active Writer & Fail-Closed Confirmation
    # ------------------------------------------------------------------

    def test_recheck_2_same_format_active_writer_and_fail_closed_takeover_confirmation(
        self,
    ) -> None:
        """Reproduce Recheck #2 (`handoff.py` 3-host A/B/C same-format takeover):
        - Host A creates encrypted snapshot; Host B upgrades Drive to current v2 format.
        - Host C binds the SAME v2 Drive while active writer lock exists:
          1) Preflight MUST return `preview_only_old_writer_active` (NEVER `pending_unlock_direct_restore`),
             `business_writes_allowed=False`, 0 remote writes!
          2) `age-unlock-apply` with `confirm_takeover_isolated=False`, omitted, OR even `True` while
             active writer lock exists MUST refuse with 0 remote writes, and subsequent `theta` save
             MUST be refused with 0 remote writes!
          3) When active writer clears, omitting `confirm_takeover_isolated` OR passing `False` MUST
             refuse (`takeover_isolation_confirmation_required`), keeping `business_writes_allowed=False`
             and 0 remote writes!
          4) When active writer re-appears AFTER `age-unlock-preview` and BEFORE `age-unlock-apply`,
             confirm MUST refuse (`old_writer_active_or_unconfirmed`) with 0 remote writes!
          5) ONLY when active writer is stopped AND `confirm_takeover_isolated=True` is explicitly
             passed does same-format takeover succeed!"""
        from host_config import Refused, admin_token, initialize, private_dir
        from host_drive import Drive, export_migration_rclone_json
        from host_setup import Console

        class _TTY:
            def isatty(self) -> bool:
                return True

            def write(self, _text: str) -> int:
                return len(_text)

            def flush(self) -> None:
                return None

        def _make_console(name: str) -> tuple[Console, str]:
            root = self.tmp / name
            release = self.tmp / "releases" / ("d" * 40)
            release.mkdir(parents=True, exist_ok=True)
            if not (release / "fertile").exists():
                (release / "fertile").symlink_to(REPO)
            for d in ("run", "config", "cache", "data/replay", "data/finance-state"):
                (root / d).mkdir(parents=True, exist_ok=True)
            (root / "config/runtime.env").write_text(
                "FERTILE_MARKET_SOURCE=replay\nFERTILE_ENABLE_STRATEGY_SYNC=0\n",
                encoding="utf-8",
            )
            (root / "run/control.lock").touch(mode=0o600)
            priv = private_dir(root / "secrets")
            initialize(priv, "production", _TTY())
            key = admin_token(priv)
            app = Console(root, release)
            self.addCleanup(app.strategy.stop)
            sess = app.authenticate("login", key)
            return app, sess

        def _invoke(app: Console, sess: str, action: str, **kwargs: object) -> dict:
            return app.dispatch(action, kwargs, app.config.revision(), sess)

        remote_root = self.tmp / "recheck2-handoff-remote"
        (remote_root / "data/history/2025").mkdir(parents=True)
        (remote_root / "config").mkdir(parents=True)
        (remote_root / "config/futures-roots.csv").write_text(
            "root\nES\n", encoding="utf-8"
        )
        rclone_be = dm.RcloneBackend(local_root=remote_root)
        self.addCleanup(rclone_be.close)
        write_log: list[str] = []

        def _patched_drive_run(
            drive_self: Drive,
            *args: str,
            body: bytes = b"",
            candidate: bytes | None = None,
        ) -> bytes:
            if candidate is not None:
                from host_config import write as cfg_write

                cfg_write(drive_self.path, candidate)
            cmd = args[0]
            rel = args[1].removeprefix("setup:").strip("/") if len(args) > 1 else ""
            if cmd == "lsf":
                return b""
            if cmd == "lsjson":
                return json.dumps(rclone_be.list_entries(rel)).encode("utf-8")
            if cmd == "cat":
                raw = rclone_be.read_bytes_optional(rel)
                if raw is None:
                    raise Refused("drive")
                return raw
            if cmd == "rcat":
                write_log.append(rel)
                rclone_be.write_bytes(rel, body)
                return b""
            if cmd == "mkdir":
                write_log.append(f"mkdir:{rel}")
                rclone_be.mkdir(rel)
                return b""
            raise AssertionError(f"unexpected drive cmd: {cmd}")

        setup_conf = (
            "[setup]\n"
            "type = drive\n"
            "scope = drive.file\n"
            "root_folder_id = synthetic-recheck2-folder-001\n"
            'token = {"access_token":"syn-acc-2","token_type":"Bearer","refresh_token":"syn-ref-2"}\n'
        )
        raw_identity, recipient = hm.generate_ephemeral_keypair(prefer_cli=False)
        host_a, sess_a = _make_console("recheck2-host-a")
        host_b, sess_b = _make_console("recheck2-host-b")
        host_c, sess_c = _make_console("recheck2-host-c")

        with patch.object(Drive, "run", new=_patched_drive_run):
            # Host A generates snapshot
            _invoke(host_a, sess_a, "drive", profile=setup_conf)
            (host_a.config.directory / "fresh-host-migration.json").unlink(
                missing_ok=True
            )
            _invoke(host_a, sess_a, "databento", value="dbk-recheck2-host-a-123456")
            _invoke(host_a, sess_a, "theta", value="thk-recheck2-host-a-123456")
            _invoke(host_a, sess_a, "age-bind", recipient=recipient)
            exported_json = json.dumps(export_migration_rclone_json(host_a.config))

            # Host B completes upgrade to current v2 format (publishes root manifest.json v2)
            _invoke(host_b, sess_b, "drive", profile=exported_json)
            prev_b = _invoke(
                host_b, sess_b, "age-unlock-preview", identity=raw_identity
            )["preview"]
            _invoke(
                host_b,
                sess_b,
                "age-unlock-apply",
                ticket=prev_b["ticket"],
                confirm_overwrite=False,
                confirm_takeover_isolated=True,
            )
            self.assertIsNotNone(rclone_be.read_bytes_optional(dm.ROOT_MANIFEST_PATH))

            # ---- Case 1: Active writer exists BEFORE Host C imports same-format v2 Drive ----
            rclone_be.write_and_verify(
                dm.WRITER_LOCK_PATH,
                _encode(
                    {
                        "schema": dm.WRITER_LOCK_SCHEMA,
                        "host_id": "host-b-active",
                        "active": True,
                    }
                ),
            )
            writes_before_c = len(write_log)
            step1_c = _invoke(host_c, sess_c, "drive", profile=exported_json)
            self.assertEqual(
                step1_c["driveFormatPreflight"]["state"],
                "preview_only_old_writer_active",
            )
            self.assertFalse(step1_c["driveFormatPreflight"]["business_writes_allowed"])
            self.assertEqual(len(write_log), writes_before_c)

            # Preview allowed (read-only), apply MUST refuse with confirm=False, omitted, OR True!
            prev_c1 = _invoke(
                host_c, sess_c, "age-unlock-preview", identity=raw_identity
            )["preview"]
            self.assertEqual(len(write_log), writes_before_c)
            for bad_args in (
                {
                    "ticket": prev_c1["ticket"],
                    "confirm_overwrite": False,
                    "confirm_takeover_isolated": False,
                },
                {"ticket": prev_c1["ticket"], "confirm_overwrite": False},
                {
                    "ticket": prev_c1["ticket"],
                    "confirm_overwrite": False,
                    "confirm_takeover_isolated": True,
                },
            ):
                with self.assertRaisesRegex(
                    Refused, "old_writer_active_or_unconfirmed"
                ):
                    _invoke(host_c, sess_c, "age-unlock-apply", **bad_args)
            self.assertEqual(len(write_log), writes_before_c)
            # Saving ThetaData MUST be blocked with ZERO remote writes!
            with self.assertRaisesRegex(Refused, "migration_unlock_required"):
                _invoke(host_c, sess_c, "theta", value="thk-must-not-write-1")
            self.assertEqual(len(write_log), writes_before_c)

            # ---- Case 2: Old writer stops; omitted or False confirm_takeover_isolated MUST refuse ----
            rclone_be.write_and_verify(
                dm.WRITER_LOCK_PATH,
                _encode(
                    {
                        "schema": dm.WRITER_LOCK_SCHEMA,
                        "host_id": "host-b-active",
                        "active": False,
                    }
                ),
            )
            writes_case2 = len(write_log)
            prev_c2 = _invoke(
                host_c, sess_c, "age-unlock-preview", identity=raw_identity
            )["preview"]
            st_c2 = _invoke(host_c, sess_c, "drive-migration-status")[
                "driveFormatState"
            ]
            self.assertEqual(st_c2["state"], "pending_unlock_direct_restore")
            self.assertFalse(st_c2["business_writes_allowed"])
            self.assertEqual(len(write_log), writes_case2)

            # Omitting confirm_takeover_isolated -> MUST refuse (NEVER defaults to True!)
            with self.assertRaisesRegex(
                Refused, "takeover_isolation_confirmation_required"
            ):
                _invoke(
                    host_c,
                    sess_c,
                    "age-unlock-apply",
                    ticket=prev_c2["ticket"],
                    confirm_overwrite=False,
                )
            # Explicit confirm_takeover_isolated=False -> MUST refuse!
            with self.assertRaisesRegex(
                Refused, "takeover_isolation_confirmation_required"
            ):
                _invoke(
                    host_c,
                    sess_c,
                    "age-unlock-apply",
                    ticket=prev_c2["ticket"],
                    confirm_overwrite=False,
                    confirm_takeover_isolated=False,
                )
            self.assertEqual(len(write_log), writes_case2)
            # Still read-only -> saving ThetaData MUST fail with 0 remote writes!
            with self.assertRaisesRegex(Refused, "migration_unlock_required"):
                _invoke(host_c, sess_c, "theta", value="thk-must-not-write-2")
            self.assertEqual(len(write_log), writes_case2)

            # ---- Case 3: Active writer appears AFTER preview, BEFORE age-unlock-apply ----
            rclone_be.write_and_verify(
                dm.WRITER_LOCK_PATH,
                _encode(
                    {
                        "schema": dm.WRITER_LOCK_SCHEMA,
                        "host_id": "host-b-resumed-after-preview",
                        "active": True,
                    }
                ),
            )
            writes_case3 = len(write_log)
            with self.assertRaisesRegex(Refused, "old_writer_active_or_unconfirmed"):
                _invoke(
                    host_c,
                    sess_c,
                    "age-unlock-apply",
                    ticket=prev_c2["ticket"],
                    confirm_overwrite=False,
                    confirm_takeover_isolated=True,
                )
            self.assertEqual(len(write_log), writes_case3)
            st_c3 = _invoke(host_c, sess_c, "drive-migration-status")[
                "driveFormatState"
            ]
            self.assertEqual(st_c3["state"], "preview_only_old_writer_active")
            self.assertFalse(st_c3["business_writes_allowed"])
            with self.assertRaisesRegex(Refused, "migration_unlock_required"):
                _invoke(host_c, sess_c, "theta", value="thk-must-not-write-3")
            self.assertEqual(len(write_log), writes_case3)

            # ---- Case 4: Old writer cleanly isolated + refreshed preview + explicit confirm=True ----
            rclone_be.write_and_verify(
                dm.WRITER_LOCK_PATH,
                _encode(
                    {
                        "schema": dm.WRITER_LOCK_SCHEMA,
                        "host_id": "host-b-resumed-after-preview",
                        "active": False,
                    }
                ),
            )
            prev_c4 = _invoke(
                host_c, sess_c, "age-unlock-preview", identity=raw_identity
            )["preview"]
            done_c = _invoke(
                host_c,
                sess_c,
                "age-unlock-apply",
                ticket=prev_c4["ticket"],
                confirm_overwrite=False,
                confirm_takeover_isolated=True,
            )["unlock"]
            self.assertTrue(done_c["restored"])
            self.assertEqual(done_c["format_migration"]["state"], "completed")
            st_c4 = _invoke(host_c, sess_c, "drive-migration-status")[
                "driveFormatState"
            ]
            self.assertEqual(st_c4["state"], "completed")
            self.assertTrue(st_c4["business_writes_allowed"])
            # Only NOW does saving ThetaData succeed and sync!
            writes_before_ok_save = len(write_log)
            _invoke(host_c, sess_c, "theta", value="thk-host-c-after-isolation-999")
            self.assertGreater(len(write_log), writes_before_ok_save)

    # ------------------------------------------------------------------
    # 14. Recheck #5 (P1): Rollback Evaluation Must Scan Remote Tree for Unlogged Post-Switch Writes
    # ------------------------------------------------------------------

    def test_recheck_5_rollback_eval_detects_unlogged_new_partitions_config_and_revocations(
        self,
    ) -> None:
        """Reproduce Recheck #5 (`formal.py`):
        - After cutover, writing `data/history/2025/new-02.json` directly through the storage
          backend (WITHOUT calling `record_post_switch_write`, old partitions untouched!) MUST
          cause `rollback_drive_upgrade(evaluate_only=True)` to return
          `direct_rollback_allowed=False`, `reason="post_switch_writes_detected"`, and report
          `data/history/2025/new-02.json` in `detected_paths`!
        - Unlogged post-switch config revision & credential revocation updates under `config/`
          MUST likewise block direct rollback!"""
        rb_remote = self.tmp / "recheck5-remote"
        rb_root = self.tmp / "recheck5-host"
        rb_state = self.tmp / "recheck5-state"
        (rb_root / "secrets").mkdir(parents=True)
        rb_state.mkdir(parents=True)
        be = dm.RcloneBackend(local_root=rb_remote)
        self.addCleanup(be.close)

        _, recipient = hm.generate_ephemeral_keypair(prefer_cli=False)
        fp = hm.recipient_fingerprint(recipient)
        v1_payload = _make_v1_config_payload(
            revision="rev-recheck5-v1", batch_id="batch-recheck5-v1"
        )
        _seed_legacy_fertile_baseline(
            be,
            include_manifest=True,
            format_version=1,
            recipient=recipient,
            payload=v1_payload,
            include_cold_partitions=False,
        )
        # Complete an upgrade v1 -> v2 (with synced candidate config)
        cands: dict[str, dict[str, object]] = {}

        def _sync_c(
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
                "payload_version": from_version,
                "batch_id": batch_id,
                "revision": rev,
                "generation": 2,
                "ciphertext_sha256": _sha256(ct),
                "ciphertext_bytes": len(ct),
                "recipient_fingerprint": fp,
                "verification_state": "ciphertext_verified",
                "created_at": "2026-01-02T00:00:00Z",
            }
            base = f"{hm.REMOTE_CANDIDATES_PREFIX}/{batch_id}/{rev}"
            be.write_and_verify(f"{base}/bundle.age", ct)
            be.write_and_verify(f"{base}/bundle.meta.json", _encode(meta))
            rec = {
                "synced": True,
                "batch_id": batch_id,
                "revision": rev,
                "remote_base": base,
                "ciphertext_sha256": meta["ciphertext_sha256"],
                "verification_state": "ciphertext_verified",
                "meta": meta,
            }
            cands[rev] = rec
            return rec

        def _commit_c(bid: str, rev: str) -> dict[str, object]:
            rec = cands[rev]
            ct_r = be.read_bytes(f"{rec['remote_base']}/bundle.age")
            m_r = be.read_bytes(f"{rec['remote_base']}/bundle.meta.json")
            be.write_and_verify(f"{hm.REMOTE_AGE_REV_PREFIX}/{rev}.age", ct_r)
            be.write_and_verify(f"{hm.REMOTE_AGE_REV_PREFIX}/{rev}.meta.json", m_r)
            be.write_and_verify(hm.REMOTE_AGE_LATEST, m_r)
            return {"committed": True, "batch_id": bid, "revision": rev}

        target_manifest = {
            "fertile_version": "1.2.0",
            "drive_format": dm.build_release_drive_format_spec(REPO),
        }
        with patch.object(ahost, "ROOT", rb_root):
            up_res = admin_upgrade.execute_drive_upgrade(
                {},
                target_manifest,
                backend=be,
                state_dir=rb_state,
                local_state={
                    "recipient_fingerprint": fp,
                    "last_committed_revision": "rev-recheck5-v1",
                    "local_config_complete": True,
                    "has_local_config": True,
                    "host_id": "recheck5-host",
                },
                hooks=dm.UpgradeHooks(
                    extract_local_payload=lambda _r, _b: deepcopy(v1_payload),
                    sync_candidate_config=_sync_c,
                    commit_candidate_batch=_commit_c,
                ),
            )
            self.assertEqual(up_res["status"], "committed")
            self.assertIn("post_switch_baseline_objects", up_res["manifest"])

            # Before any write -> direct rollback allowed
            eval_clean = admin_upgrade.rollback_drive_upgrade(
                evaluate_only=True, backend=be, state_dir=rb_state
            )
            self.assertTrue(eval_clean["direct_rollback_allowed"])
            self.assertEqual(eval_clean["reason"], "no_post_switch_writes")

            # Case A: Direct write of `data/history/2025/new-02.json` WITHOUT record_post_switch_write!
            new_part_path = "data/history/2025/new-02.json"
            be.write_and_verify(
                new_part_path,
                _make_partition_bytes(
                    dataset="history",
                    partition_id="hist-new-02",
                    format_version=2,
                ),
            )
            eval_new_part = admin_upgrade.rollback_drive_upgrade(
                evaluate_only=True, backend=be, state_dir=rb_state
            )
            self.assertFalse(eval_new_part["direct_rollback_allowed"])
            self.assertEqual(eval_new_part["reason"], "post_switch_writes_detected")
            self.assertTrue(eval_new_part["preserve_new_data"])
            self.assertTrue(eval_new_part["isolated_recovery_required"])
            self.assertIn(new_part_path, eval_new_part["detected_paths"])
            with self.assertRaises(dm.MigrationError) as cm_blk:
                admin_upgrade.rollback_drive_upgrade(
                    evaluate_only=False, backend=be, state_dir=rb_state
                )
            self.assertEqual(
                cm_blk.exception.code, "rollback_blocked_post_switch_writes"
            )

            # Remove new partition so Case B isolates unlogged config/revocation update
            be.delete_file(new_part_path)
            eval_clean2 = admin_upgrade.rollback_drive_upgrade(
                evaluate_only=True, backend=be, state_dir=rb_state
            )
            self.assertTrue(eval_clean2["direct_rollback_allowed"])

            # Case B: Unlogged post-switch config revision & credential revocation record!
            rev_payload = deepcopy(v1_payload)
            rev_payload["payload_version"] = 2
            rev_payload["revision"] = "rev-post-switch-revoke-01"
            rev_payload["credentials"]["revoked"] = ["theta"]  # type: ignore[index]
            _write_encrypted_age_snapshot(
                be,
                payload=rev_payload,
                recipient=recipient,
                revision="rev-post-switch-revoke-01",
                batch_id="batch-post-switch-revoke-01",
                layout_version=2,
                payload_version=2,
                generation=3,
                update_latest=True,
            )
            eval_cfg = admin_upgrade.rollback_drive_upgrade(
                evaluate_only=True, backend=be, state_dir=rb_state
            )
            self.assertFalse(eval_cfg["direct_rollback_allowed"])
            self.assertEqual(eval_cfg["reason"], "post_switch_writes_detected")
            self.assertTrue(
                any(
                    w.get("kind")
                    in (
                        "config_or_revocation_updated",
                        "post_switch_object_added",
                        "post_switch_object_modified",
                    )
                    for w in eval_cfg["post_switch_writes"]
                )
            )


if __name__ == "__main__":
    unittest.main()
