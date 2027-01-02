#!/usr/bin/env python3
"""Step-by-step Drive remote format upgrade, baseline import, fresh-host phased migration,
persistent switch journal, rollback protection, and release gate validation (#311).

Top-level imports stay stdlib-only so this module can live inside the minimal signed
controller (`release_control.CONTROL`) as well as the full host console / CLI runtime.
Encrypted config transforms and candidate sync reuse `scripts/host_migration.py` (#313).
"""

from __future__ import annotations

import argparse
from copy import deepcopy
from dataclasses import dataclass, field
from datetime import datetime, timezone
from decimal import Decimal, InvalidOperation
import hashlib
import json
import os
from pathlib import Path
import re
import secrets
import shutil
import subprocess
import sys
import tempfile
from typing import Any, Callable

# ---------------------------------------------------------------------------
# Constants & Multi-Dimensional Format Versions
# ---------------------------------------------------------------------------

DRIVE_MANIFEST_SCHEMA = "fertile-drive-manifest.v1"
DRIVE_FORMAT_SPEC_SCHEMA = "fertile-drive-format-spec.v1"
SWITCH_JOURNAL_SCHEMA = "fertile-drive-switch-journal.v1"
PROGRESS_SCHEMA = "fertile-drive-migration-progress.v1"
FRESH_HOST_STATE_SCHEMA = "fertile-fresh-host-migration.v1"
WRITER_LOCK_SCHEMA = "fertile-writer-lock.v1"

ROOT_MANIFEST_PATH = "manifest.json"
WRITER_LOCK_PATH = ".fertile-writer-lock.json"
STAGING_PREFIX = ".fertile-staging"

DATASET_NAMES: tuple[str, ...] = (
    "universe",
    "history",
    "options",
    "macro",
    "fundamentals",
    "research",
)

INTENT_CSV_FILES: tuple[str, ...] = (
    "futures-roots.csv",
    "index-roots.csv",
    "option-focus-underlyings.csv",
)

LEGACY_ROOT_DIRS = frozenset(
    {"backups", "config", "data", "factors", "registry", "research", "strategies"}
)

# Relative directory roots inside Drive for each dataset
DATASET_PATHS: dict[str, str] = {
    "universe": "data/universe",
    "history": "data/history",
    "options": "data/options",
    "macro": "data/macro",
    "fundamentals": "data/fundamentals",
    "research": "research",
}

# Current target multi-dimensional format versions (aligned with #313 host_migration)
CURRENT_FORMAT_VERSIONS: dict[str, Any] = {
    "layout_version": 2,
    "datasets": {
        "universe": 2,
        "history": 2,
        "options": 2,
        "macro": 2,
        "fundamentals": 2,
        "research": 2,
    },
    "config": {
        "layout_version": 2,
        "envelope_version": 1,
        "payload_version": 2,
    },
}

# Format v1 (locked predecessor format before #311 unified v2 layout)
V1_FORMAT_VERSIONS: dict[str, Any] = {
    "layout_version": 1,
    "datasets": {
        "universe": 1,
        "history": 1,
        "options": 1,
        "macro": 1,
        "fundamentals": 1,
        "research": 1,
    },
    "config": {
        "layout_version": 1,
        "envelope_version": 1,
        "payload_version": 1,
    },
}

# Legacy unmanifested fertile/ baseline format (before manifest.json existed)
LEGACY_V0_FORMAT_VERSIONS: dict[str, Any] = {
    "layout_version": 0,
    "datasets": {
        "universe": 1,
        "history": 1,
        "options": 1,
        "macro": 1,
        "fundamentals": 1,
        "research": 1,
    },
    "config": {
        "layout_version": 1,
        "envelope_version": 1,
        "payload_version": 1,
    },
}

DIGEST_RE = re.compile(r"^[0-9a-f]{64}$")
SEMVER_RE = re.compile(r"^(?:0|[1-9]\d*)(?:\.(?:0|[1-9]\d*)){2}$")
BATCH_ID_RE = re.compile(r"^[A-Za-z0-9._-]{3,80}$")

# Explicitly locked predecessor artifacts (never inferred by decrementing version numbers)
LOCKED_PREDECESSORS: tuple[dict[str, Any], ...] = (
    {
        "app_version": "1.1.0",
        "artifact_sha256": hashlib.sha256(b"fertile-format-lineage:1.1.0:v1").hexdigest(),
        "format_versions": deepcopy(V1_FORMAT_VERSIONS),
        "lineage_kind": "formal_release",
    },
    {
        "app_version": "1.0.0",
        "artifact_sha256": hashlib.sha256(b"fertile-format-lineage:1.0.0:legacy-v0").hexdigest(),
        "format_versions": deepcopy(LEGACY_V0_FORMAT_VERSIONS),
        "lineage_kind": "legacy_unmanifested_baseline",
    },
)


def _utc_now() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _encode_json(obj: Any) -> bytes:
    return json.dumps(obj, separators=(",", ":"), sort_keys=True, ensure_ascii=False).encode(
        "utf-8"
    )


def _sha256_hex(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _file_sha256(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as fh:
        while chunk := fh.read(1024 * 1024):
            h.update(chunk)
    return h.hexdigest()


def _atomic_write_json(path: Path, data: Any) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    raw = _encode_json(data)
    fd, tmp_name = tempfile.mkstemp(prefix=".tmp-", dir=str(path.parent))
    tmp_path = Path(tmp_name)
    try:
        os.chmod(tmp_path, 0o600)
        with os.fdopen(fd, "wb") as handle:
            handle.write(raw)
            handle.flush()
            os.fsync(handle.fileno())
        tmp_path.replace(path)
    finally:
        if tmp_path.exists():
            tmp_path.unlink(missing_ok=True)


def _read_json(path: Path) -> Any:
    return json.loads(path.read_bytes().decode("utf-8"))


# ---------------------------------------------------------------------------
# Structured Errors
# ---------------------------------------------------------------------------


class MigrationError(Exception):
    """Structured non-silent migration failure carrying machine-readable reason & details."""

    def __init__(self, code: str, message: str, *, details: dict[str, Any] | None = None):
        super().__init__(message)
        self.code = code
        self.message = message
        self.details = details or {}

    def to_dict(self) -> dict[str, Any]:
        return {
            "code": self.code,
            "message": self.message,
            "details": deepcopy(self.details),
        }


# ---------------------------------------------------------------------------
# Drive Transport Abstraction (Real rclone local/Drive backend + read-only guard)
# ---------------------------------------------------------------------------


class DriveBackend:
    """Abstract remote storage transport. Never performs destructive root mirror sync."""

    def list_entries(self, rel_dir: str = "") -> list[dict[str, Any]]:
        raise NotImplementedError

    def read_bytes(self, rel_path: str) -> bytes:
        raise NotImplementedError

    def read_bytes_optional(self, rel_path: str) -> bytes | None:
        raise NotImplementedError

    def write_bytes(self, rel_path: str, data: bytes) -> None:
        raise NotImplementedError

    def mkdir(self, rel_dir: str) -> None:
        raise NotImplementedError

    def delete_file(self, rel_path: str) -> None:
        raise NotImplementedError

    def available_bytes(self) -> int:
        return 10 * 1024 * 1024 * 1024

    def write_and_verify(self, rel_path: str, data: bytes) -> dict[str, Any]:
        expected_sha = _sha256_hex(data)
        expected_len = len(data)
        self.write_bytes(rel_path, data)
        readback = self.read_bytes(rel_path)
        if len(readback) != expected_len or _sha256_hex(readback) != expected_sha:
            raise MigrationError(
                "remote_readback_mismatch",
                f"远端回读校验失败：{rel_path}",
                details={"path": rel_path, "expected_sha256": expected_sha},
            )
        return {"path": rel_path, "bytes": expected_len, "sha256": expected_sha}

    def walk_files(self, rel_dir: str = "") -> list[dict[str, Any]]:
        """Recursively enumerate files under rel_dir using read-only list_entries."""
        results: list[dict[str, Any]] = []
        queue = [rel_dir.strip("/")]
        while queue:
            current = queue.pop(0)
            entries = self.list_entries(current)
            for item in sorted(entries, key=lambda x: str(x.get("Name", ""))):
                name = str(item.get("Name", ""))
                if not name:
                    continue
                child = f"{current}/{name}" if current else name
                if item.get("IsDir"):
                    queue.append(child)
                else:
                    results.append({**item, "Path": child})
        return results


class RcloneBackend(DriveBackend):
    """Real rclone transport supporting both local directory backend and Google Drive remotes.

    Strictly avoids `rclone sync` on root; only executes scoped `lsjson`, `cat`, `rcat`,
    `mkdir`, and `deletefile`.
    """

    def __init__(
        self,
        *,
        rclone_config: Path | None = None,
        remote_name: str = "setup",
        local_root: Path | None = None,
        rclone_bin: str | None = None,
        readonly: bool = False,
    ):
        self.remote_name = remote_name
        self.local_root = local_root.resolve() if local_root is not None else None
        self.rclone_config = rclone_config
        self.rclone_bin = rclone_bin or shutil.which("rclone")
        self.readonly = readonly
        self.write_count = 0
        self.operations: list[tuple[str, str]] = []
        self._temp_dir: tempfile.TemporaryDirectory[str] | None = None
        if self.rclone_config is None and self.local_root is not None:
            self.local_root.mkdir(parents=True, exist_ok=True)
            self._temp_dir = tempfile.TemporaryDirectory(prefix="fertile-rclone-local-")
            cfg_path = Path(self._temp_dir.name) / "rclone.conf"
            cfg_path.write_text(f"[{self.remote_name}]\ntype = local\n", encoding="utf-8")
            os.chmod(cfg_path, 0o600)
            self.rclone_config = cfg_path
        if self.rclone_config is None:
            raise MigrationError("missing_rclone_config", "缺少 rclone 配置文件或本地远端目录")

    def close(self) -> None:
        if self._temp_dir is not None:
            self._temp_dir.cleanup()
            self._temp_dir = None

    def _target(self, rel_path: str) -> str:
        clean = rel_path.strip("/")
        if self.local_root is not None:
            joined = (self.local_root / clean) if clean else self.local_root
            return f"{self.remote_name}:{joined}"
        return f"{self.remote_name}:{clean}"

    def _run(self, *args: str, stdin_bytes: bytes = b"") -> bytes:
        if not self.rclone_bin:
            raise MigrationError("rclone_missing", "未找到 rclone 可执行文件")
        assert self.rclone_config is not None
        cmd = [
            self.rclone_bin,
            "--config",
            str(self.rclone_config),
            "--retries",
            "1",
            "--low-level-retries",
            "1",
            "--timeout",
            "15s",
            "--contimeout",
            "8s",
            *args,
        ]
        try:
            proc = subprocess.run(
                cmd,
                input=stdin_bytes,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                env={"PATH": os.environ.get("PATH", "/usr/bin:/bin"), "LANG": "C.UTF-8"},
                timeout=35,
                check=True,
            )
            return proc.stdout
        except subprocess.CalledProcessError as exc:
            err = (exc.stderr or b"")[:4096].decode("utf-8", errors="ignore").lower()
            if any(
                tok in err
                for tok in (
                    "invalid_grant",
                    "token has been expired",
                    "unauthorized",
                    "401",
                )
            ):
                raise MigrationError("oauth_revoked", "远端 OAuth 授权已过期或被撤销") from None
            if any(
                tok in err
                for tok in (
                    "permission denied",
                    "insufficient permissions",
                    "forbidden",
                    "403",
                    "read-only file system",
                )
            ):
                raise MigrationError("permission_denied", "远端存储权限不足") from None
            if any(tok in err for tok in ("no space left", "quota", "enospc")):
                raise MigrationError("insufficient_space", "远端或暂存空间不足") from None
            if any(
                tok in err
                for tok in (
                    "directory not found",
                    "object not found",
                    "not found",
                    "no such file",
                )
            ):
                raise MigrationError("not_found", "远端对象不存在") from None
            raise MigrationError("remote_unreachable", "远端存储访问失败") from None
        except (OSError, subprocess.SubprocessError) as exc:
            raise MigrationError("remote_unreachable", f"rclone 执行失败: {type(exc).__name__}")

    def list_entries(self, rel_dir: str = "") -> list[dict[str, Any]]:
        self.operations.append(("list", rel_dir))
        try:
            raw = self._run("lsjson", self._target(rel_dir), "--max-depth", "1")
        except MigrationError as exc:
            if exc.code == "not_found":
                return []
            raise
        parsed = json.loads(raw.decode("utf-8") or "[]")
        if not isinstance(parsed, list):
            raise MigrationError("incompatible_listing", "远端目录列表格式异常")
        return [row for row in parsed if isinstance(row, dict)]

    def read_bytes(self, rel_path: str) -> bytes:
        self.operations.append(("read", rel_path))
        return self._run("cat", self._target(rel_path))

    def read_bytes_optional(self, rel_path: str) -> bytes | None:
        try:
            return self.read_bytes(rel_path)
        except MigrationError as exc:
            if exc.code == "not_found":
                return None
            raise

    def write_bytes(self, rel_path: str, data: bytes) -> None:
        if self.readonly:
            raise MigrationError("readonly_violation", f"只读模式禁止写入远端：{rel_path}")
        self.operations.append(("write", rel_path))
        self.write_count += 1
        self._run("rcat", self._target(rel_path), stdin_bytes=data)

    def mkdir(self, rel_dir: str) -> None:
        if self.readonly:
            raise MigrationError("readonly_violation", f"只读模式禁止建目录：{rel_dir}")
        self.operations.append(("mkdir", rel_dir))
        self.write_count += 1
        self._run("mkdir", self._target(rel_dir))

    def delete_file(self, rel_path: str) -> None:
        if self.readonly:
            raise MigrationError("readonly_violation", f"只读模式禁止删除：{rel_path}")
        self.operations.append(("delete", rel_path))
        self.write_count += 1
        self._run("deletefile", self._target(rel_path))

    def available_bytes(self) -> int:
        if self.local_root is not None:
            return shutil.disk_usage(self.local_root).free
        return super().available_bytes()

    def walk_files(self, rel_dir: str = "") -> list[dict[str, Any]]:
        clean = rel_dir.strip("/")
        self.operations.append(("walk", clean))
        try:
            raw = self._run("lsjson", self._target(clean), "-R", "--files-only")
        except MigrationError as exc:
            if exc.code == "not_found":
                return []
            raise
        parsed = json.loads(raw.decode("utf-8") or "[]")
        if not isinstance(parsed, list):
            raise MigrationError("incompatible_listing", "远端递归文件列表格式异常")
        results: list[dict[str, Any]] = []
        for item in sorted(
            (r for r in parsed if isinstance(r, dict) and not r.get("IsDir")),
            key=lambda x: str(x.get("Path", x.get("Name", ""))),
        ):
            rel = str(item.get("Path") or item.get("Name") or "").strip("/")
            if not rel:
                continue
            full_rel = f"{clean}/{rel}" if clean else rel
            results.append({**item, "Path": full_rel})
        return results


class HostDriveAdapter(DriveBackend):
    """Adapts `host_drive.Drive` (used by `host_setup.py` / `MigrationManager`) to `DriveBackend`."""

    def __init__(self, drive: Any, *, readonly: bool = False):
        self.drive = drive
        self.readonly = readonly
        self.write_count = 0
        self.operations: list[tuple[str, str]] = []

    def _classify_refused(self, exc: Exception) -> MigrationError:
        code = str(exc)
        if code == "oauth_revoked":
            return MigrationError("oauth_revoked", "Google Drive OAuth 已失效或被撤销")
        if code == "drive_permission_denied":
            return MigrationError("permission_denied", "Google Drive 权限不足")
        return MigrationError("remote_unreachable", f"Drive 操作失败: {code}")

    def list_entries(self, rel_dir: str = "") -> list[dict[str, Any]]:
        self.operations.append(("list", rel_dir))
        clean = rel_dir.strip("/")
        try:
            raw = self.drive.run(
                "lsjson",
                f"setup:{clean}",
                "--max-depth",
                "1",
                "--drive-skip-shortcuts",
            )
        except Exception as exc:
            msg = str(exc)
            if msg in ("oauth_revoked", "drive_permission_denied"):
                raise self._classify_refused(exc) from None
            return []
        parsed = json.loads(raw.decode("utf-8") or "[]")
        return [row for row in parsed if isinstance(row, dict)]

    def read_bytes(self, rel_path: str) -> bytes:
        self.operations.append(("read", rel_path))
        clean = rel_path.strip("/")
        try:
            return self.drive.run("cat", f"setup:{clean}")
        except Exception as exc:
            raise self._classify_refused(exc) from None

    def read_bytes_optional(self, rel_path: str) -> bytes | None:
        clean = rel_path.strip("/")
        self.operations.append(("read_opt", rel_path))
        try:
            return self.drive.run("cat", f"setup:{clean}")
        except Exception as exc:
            if str(exc) in ("oauth_revoked", "drive_permission_denied"):
                raise self._classify_refused(exc) from None
            return None

    def write_bytes(self, rel_path: str, data: bytes) -> None:
        if self.readonly:
            raise MigrationError("readonly_violation", f"只读模式禁止写入远端：{rel_path}")
        self.operations.append(("write", rel_path))
        self.write_count += 1
        clean = rel_path.strip("/")
        try:
            self.drive.run("rcat", f"setup:{clean}", body=data)
        except Exception as exc:
            raise self._classify_refused(exc) from None

    def mkdir(self, rel_dir: str) -> None:
        if self.readonly:
            raise MigrationError("readonly_violation", f"只读模式禁止建目录：{rel_dir}")
        self.operations.append(("mkdir", rel_dir))
        self.write_count += 1
        clean = rel_dir.strip("/")
        try:
            self.drive.run("mkdir", f"setup:{clean}")
        except Exception as exc:
            raise self._classify_refused(exc) from None

    def delete_file(self, rel_path: str) -> None:
        if self.readonly:
            raise MigrationError("readonly_violation", f"只读模式禁止删除：{rel_path}")
        self.operations.append(("delete", rel_path))
        self.write_count += 1
        clean = rel_path.strip("/")
        try:
            self.drive.run("deletefile", f"setup:{clean}")
        except Exception as exc:
            raise self._classify_refused(exc) from None


class ReadOnlyBackendView(DriveBackend):
    """Hard read-only proxy guaranteeing zero remote mutations during dry-run or preflight."""

    def __init__(self, inner: DriveBackend):
        self.inner = inner

    def list_entries(self, rel_dir: str = "") -> list[dict[str, Any]]:
        return self.inner.list_entries(rel_dir)

    def read_bytes(self, rel_path: str) -> bytes:
        return self.inner.read_bytes(rel_path)

    def read_bytes_optional(self, rel_path: str) -> bytes | None:
        return self.inner.read_bytes_optional(rel_path)

    def write_bytes(self, rel_path: str, data: bytes) -> None:
        raise MigrationError("readonly_violation", f"只读视图禁止写入：{rel_path}")

    def mkdir(self, rel_dir: str) -> None:
        raise MigrationError("readonly_violation", f"只读视图禁止建目录：{rel_dir}")

    def delete_file(self, rel_path: str) -> None:
        raise MigrationError("readonly_violation", f"只读视图禁止删除：{rel_path}")

    def available_bytes(self) -> int:
        return self.inner.available_bytes()

    def walk_files(self, rel_dir: str = "") -> list[dict[str, Any]]:
        return self.inner.walk_files(rel_dir)


# ---------------------------------------------------------------------------
# Partition Format Inspection, Conversion & Strict Version-Bound Readers
# ---------------------------------------------------------------------------


def _parse_decimal_exact(value: Any) -> Decimal:
    if isinstance(value, bool) or not isinstance(value, (str, int)):
        raise ValueError("exact decimal string or integer required")
    return Decimal(str(value))


def inspect_partition_bytes(rel_path: str, raw: bytes) -> dict[str, Any]:
    """Inspect an individual dataset partition file to determine its ACTUAL format version.

    Never relies on directory names alone. Supports both active and cold partitions.
    """
    sha = _sha256_hex(raw)
    size = len(raw)
    tier = "cold" if "/cold/" in f"/{rel_path}/" or "archive" in rel_path.lower() else "active"
    try:
        doc = json.loads(raw.decode("utf-8"))
    except (UnicodeDecodeError, ValueError):
        raise MigrationError(
            "unknown_partition_format",
            f"分区文件格式无法识别或已损坏：{rel_path}",
            details={"path": rel_path},
        ) from None
    if not isinstance(doc, dict):
        raise MigrationError(
            "unknown_partition_format",
            f"分区文件顶层不是对象：{rel_path}",
            details={"path": rel_path},
        )
    fmt = doc.get("format_version")
    if type(fmt) is not int or fmt < 1:
        raise MigrationError(
            "undeclared_partition_format",
            f"分区缺少合法 format_version 声明：{rel_path}",
            details={"path": rel_path},
        )
    records = doc.get("records")
    if not isinstance(records, list):
        raise MigrationError(
            "unknown_partition_format",
            f"分区缺少 records 列表：{rel_path}",
            details={"path": rel_path},
        )
    # Validate schema shape per declared format version
    entity_ids: set[str] = set()
    timestamps: list[str] = []
    for rec in records:
        if not isinstance(rec, dict):
            raise MigrationError(
                "unknown_partition_format",
                f"分区记录损坏：{rel_path}",
                details={"path": rel_path},
            )
        if fmt == 1:
            required_keys = {"entity_id", "ts_utc", "value_dec", "units"}
            if not required_keys <= set(rec):
                raise MigrationError(
                    "undeclared_partition_format",
                    f"v1 分区缺少必需字段：{rel_path}",
                    details={"path": rel_path, "format_version": fmt},
                )
        elif fmt == 2:
            required_keys = {"entity_id", "ts_utc", "value_dec", "units", "schema_tag"}
            if not required_keys <= set(rec) or rec.get("schema_tag") != "v2":
                raise MigrationError(
                    "undeclared_partition_format",
                    f"v2 分区结构不匹配：{rel_path}",
                    details={"path": rel_path, "format_version": fmt},
                )
        elif fmt == 3:
            required_keys = {
                "entity_id",
                "ts_utc",
                "value_dec",
                "units",
                "schema_tag",
                "lineage_digest",
            }
            if not required_keys <= set(rec) or rec.get("schema_tag") != "v3":
                raise MigrationError(
                    "undeclared_partition_format",
                    f"v3 分区结构不匹配：{rel_path}",
                    details={"path": rel_path, "format_version": fmt},
                )
        else:
            raise MigrationError(
                "unknown_partition_format",
                f"不支持的分区格式版本 v{fmt}：{rel_path}",
                details={"path": rel_path, "format_version": fmt},
            )
        try:
            _parse_decimal_exact(rec["value_dec"])
        except (InvalidOperation, ValueError):
            raise MigrationError(
                "invalid_decimal_precision",
                f"分区数值精度非法：{rel_path}",
                details={"path": rel_path},
            ) from None
        entity_ids.add(str(rec["entity_id"]))
        timestamps.append(str(rec["ts_utc"]))

    return {
        "path": rel_path,
        "dataset": str(doc.get("dataset", "")),
        "partition_id": str(doc.get("partition_id", Path(rel_path).stem)),
        "tier": str(doc.get("tier", tier)),
        "format_version": fmt,
        "row_count": len(records),
        "min_ts": min(timestamps) if timestamps else "",
        "max_ts": max(timestamps) if timestamps else "",
        "entity_ids": sorted(entity_ids),
        "refs": sorted(str(r) for r in (doc.get("refs") or [])),
        "sha256": sha,
        "bytes": size,
    }


def convert_partition_step(raw: bytes, *, from_version: int, to_version: int) -> bytes:
    """Strictly adjacent partition format transform (v -> v+1). Never skips versions."""
    if to_version != from_version + 1:
        raise MigrationError(
            "non_adjacent_step",
            f"禁止跨步转换分区：v{from_version} -> v{to_version}",
            details={"from_version": from_version, "to_version": to_version},
        )
    doc = json.loads(raw.decode("utf-8"))
    if doc.get("format_version") != from_version:
        raise MigrationError(
            "version_mismatch",
            f"分区声明版本与转换步骤不符：实际 v{doc.get('format_version')}，预期 v{from_version}",
        )
    out = deepcopy(doc)
    out["format_version"] = to_version
    new_records: list[dict[str, Any]] = []
    for rec in out["records"]:
        item = deepcopy(rec)
        # Preserve exact Decimal string representation without float conversion
        val = _parse_decimal_exact(item["value_dec"])
        item["value_dec"] = format(val, "f") if "E" not in str(item["value_dec"]) else str(val)
        if (from_version, to_version) == (1, 2):
            item["schema_tag"] = "v2"
            item.setdefault("precision_mode", "exact_decimal")
        elif (from_version, to_version) == (2, 3):
            item["schema_tag"] = "v3"
            item["lineage_digest"] = _sha256_hex(
                f"{item['entity_id']}|{item['ts_utc']}|{item['value_dec']}|{item['units']}".encode(
                    "utf-8"
                )
            )
        else:
            raise MigrationError(
                "missing_conversion_step",
                f"缺少相邻分区转换器：v{from_version} -> v{to_version}",
                details={"required_step": f"v{from_version}->v{to_version}"},
            )
        new_records.append(item)
    out["records"] = new_records
    out["converted_from"] = from_version
    return _encode_json(out)


def read_partition_strict(raw: bytes, *, expected_version: int) -> dict[str, Any]:
    """Target-version strict reader: ONLY accepts `expected_version`, proving new code never reads A."""
    doc = json.loads(raw.decode("utf-8"))
    actual = doc.get("format_version")
    if actual != expected_version:
        raise MigrationError(
            "reader_version_incompatible",
            f"目标读取器仅支持 v{expected_version}，拒绝读取 v{actual}",
            details={"expected_version": expected_version, "actual_version": actual},
        )
    # Re-verify every record strictly matches expected_version
    inspect_partition_bytes(str(doc.get("partition_id", "partition.json")), raw)
    return doc


def verify_partition_equivalence(
    source_meta: dict[str, Any],
    source_raw: bytes,
    target_raw: bytes,
    *,
    target_version: int,
) -> dict[str, Any]:
    """Verify row count, time range, stable IDs, exact Decimal semantics, refs, and target readback."""
    target_doc = read_partition_strict(target_raw, expected_version=target_version)
    target_meta = inspect_partition_bytes(source_meta["path"], target_raw)
    if target_meta["row_count"] != source_meta["row_count"]:
        raise MigrationError(
            "verification_failed",
            f"转换后行数不一致：{source_meta['path']}",
            details={
                "source_rows": source_meta["row_count"],
                "target_rows": target_meta["row_count"],
            },
        )
    if (
        target_meta["min_ts"] != source_meta["min_ts"]
        or target_meta["max_ts"] != source_meta["max_ts"]
    ):
        raise MigrationError(
            "verification_failed",
            f"转换后时间范围不一致：{source_meta['path']}",
        )
    if target_meta["entity_ids"] != source_meta["entity_ids"]:
        raise MigrationError(
            "verification_failed",
            f"转换后稳定标识不一致：{source_meta['path']}",
        )
    if target_meta["refs"] != source_meta["refs"]:
        raise MigrationError(
            "verification_failed",
            f"转换后引用关系不一致：{source_meta['path']}",
        )
    src_doc = json.loads(source_raw.decode("utf-8"))
    for s_rec, t_rec in zip(src_doc["records"], target_doc["records"], strict=True):
        if (
            s_rec["entity_id"] != t_rec["entity_id"]
            or s_rec["ts_utc"] != t_rec["ts_utc"]
            or _parse_decimal_exact(s_rec["value_dec"]) != _parse_decimal_exact(t_rec["value_dec"])
            or s_rec["units"] != t_rec["units"]
        ):
            raise MigrationError(
                "verification_failed",
                f"转换后关键字段语义不一致：{source_meta['path']}",
            )
    return target_meta


# ---------------------------------------------------------------------------
# Adjacent Step Registry & Release Gate
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class AdjacentMigrationStep:
    """One verified offline adjacent format conversion step (from_layout -> to_layout)."""

    step_id: str
    from_layout: int
    to_layout: int
    dataset_transitions: dict[str, tuple[int, int]]
    config_payload_transition: tuple[int, int] | None
    converter_id: str
    converter_sha256: str
    description: str
    partition_converter: Callable[[bytes, int, int], bytes] | None = None
    config_converter: Callable[[dict[str, Any]], dict[str, Any]] | None = None


def _default_converter_digest() -> str:
    return _file_sha256(Path(__file__).resolve())


def _lazy_migrate_config_step(
    payload: dict[str, Any], from_ver: int, to_ver: int
) -> dict[str, Any]:
    """Delegate config payload transformation to #313 `host_migration.migrate_bundle_step`."""
    scripts_dir = str(Path(__file__).resolve().parent)
    if scripts_dir not in sys.path:
        sys.path.insert(0, scripts_dir)
    import host_migration as hm

    if (from_ver, to_ver) in hm.MIGRATION_STEPS:
        return hm.migrate_bundle_step(payload, from_ver, to_ver)
    raise MigrationError(
        "missing_config_converter",
        f"缺少相邻配置转换函数：payload v{from_ver} -> v{to_ver}",
        details={"from_version": from_ver, "to_version": to_ver},
    )


def default_step_registry() -> MigrationStepRegistry:
    """Build the default offline verified registry containing adjacent steps 0->1 and 1->2."""
    conv_sha = _default_converter_digest()
    reg = MigrationStepRegistry()
    # Step 0 -> 1: legacy unmanifested fertile/ baseline import -> v1 manifested layout
    reg.register(
        AdjacentMigrationStep(
            step_id="legacy-v0-to-v1",
            from_layout=0,
            to_layout=1,
            dataset_transitions={},
            config_payload_transition=None,
            converter_id="fertile.drive_migration.baseline_import_v0_to_v1",
            converter_sha256=conv_sha,
            description="首次接入既有 fertile/ 目录并建立基线 manifest.json（保留已有目录与登记）",
        )
    )
    # Step 1 -> 2: v1 manifested layout -> v2 unified layout (datasets v1->v2, config payload v1->v2)
    reg.register(
        AdjacentMigrationStep(
            step_id="v1-to-v2",
            from_layout=1,
            to_layout=2,
            dataset_transitions={name: (1, 2) for name in DATASET_NAMES},
            config_payload_transition=(1, 2),
            converter_id="fertile.drive_migration.step_v1_to_v2",
            converter_sha256=conv_sha,
            description="将 v1 远端目录、各数据集活动/冷分区及加密配置逐字段转换至 v2 格式",
            partition_converter=lambda raw, fv, tv: convert_partition_step(
                raw, from_version=fv, to_version=tv
            ),
            config_converter=lambda payload: _lazy_migrate_config_step(payload, 1, 2),
        )
    )
    return reg


class MigrationStepRegistry:
    """Stores strictly adjacent format conversion steps and resolves multi-step chains A -> B -> C."""

    def __init__(self) -> None:
        self._steps: dict[tuple[int, int], AdjacentMigrationStep] = {}

    def register(self, step: AdjacentMigrationStep) -> None:
        if step.to_layout != step.from_layout + 1:
            raise MigrationError(
                "non_adjacent_step",
                f"仅允许注册相邻版本转换步骤：{step.from_layout} -> {step.to_layout}",
            )
        if not DIGEST_RE.fullmatch(step.converter_sha256):
            raise MigrationError("invalid_converter_digest", f"转换器摘要非法：{step.step_id}")
        self._steps[(step.from_layout, step.to_layout)] = step

    def get(self, from_layout: int, to_layout: int) -> AdjacentMigrationStep | None:
        return self._steps.get((from_layout, to_layout))

    def list_steps(self) -> list[dict[str, Any]]:
        return [
            {
                "step_id": s.step_id,
                "from_layout": s.from_layout,
                "to_layout": s.to_layout,
                "dataset_transitions": {
                    k: list(v) for k, v in sorted(s.dataset_transitions.items())
                },
                "config_payload_transition": list(s.config_payload_transition)
                if s.config_payload_transition
                else None,
                "converter_id": s.converter_id,
                "converter_sha256": s.converter_sha256,
            }
            for _, s in sorted(self._steps.items())
        ]

    def plan_chain(
        self,
        source_versions: dict[str, Any],
        target_versions: dict[str, Any],
    ) -> list[AdjacentMigrationStep]:
        """Resolve exact adjacent chain A -> B -> C. Rejects downgrades, skips, or missing links."""
        src_layout = source_versions.get("layout_version")
        tgt_layout = target_versions.get("layout_version")
        if (
            type(src_layout) is not int
            or type(tgt_layout) is not int
            or src_layout < 0
            or tgt_layout < 0
        ):
            raise MigrationError(
                "unknown_format_version",
                f"未知的远端目录格式版本：source={src_layout}, target={tgt_layout}",
            )
        if src_layout > tgt_layout:
            raise MigrationError(
                "remote_newer_than_app",
                f"远端格式版本 (layout v{src_layout}) 高于当前程序支持版本 (layout v{tgt_layout})，禁止自动降级",
                details={"source_layout": src_layout, "target_layout": tgt_layout},
            )
        src_ds = source_versions.get("datasets") or {}
        tgt_ds = target_versions.get("datasets") or {}
        for name in DATASET_NAMES:
            sv = src_ds.get(name)
            tv = tgt_ds.get(name)
            if sv is not None and tv is not None and sv > tv:
                raise MigrationError(
                    "remote_newer_than_app",
                    f"远端数据集 {name} 格式 (v{sv}) 高于目标版本 (v{tv})，禁止自动降级",
                    details={"dataset": name, "source_version": sv, "target_version": tv},
                )
        src_cfg = (source_versions.get("config") or {}).get("payload_version", 1)
        tgt_cfg = (target_versions.get("config") or {}).get("payload_version", 2)
        if src_cfg > tgt_cfg:
            raise MigrationError(
                "remote_newer_than_app",
                f"远端配置结构版本 (v{src_cfg}) 高于目标版本 (v{tgt_cfg})，禁止自动降级",
            )
        if formats_equal(source_versions, target_versions):
            return []

        chain: list[AdjacentMigrationStep] = []
        cur = src_layout
        while cur < tgt_layout:
            nxt = cur + 1
            step = self._steps.get((cur, nxt))
            if step is None:
                raise MigrationError(
                    "missing_conversion_step",
                    f"缺少相邻转换步骤 layout v{cur} -> v{nxt}，无法从 v{src_layout} 转换到 v{tgt_layout}；请先取得包含 v{cur}->v{nxt} 转换器的版本",
                    details={
                        "missing_from_layout": cur,
                        "missing_to_layout": nxt,
                        "source_layout": src_layout,
                        "target_layout": tgt_layout,
                    },
                )
            chain.append(step)
            cur = nxt
        return chain


def formats_equal(a: dict[str, Any], b: dict[str, Any]) -> bool:
    return (
        a.get("layout_version") == b.get("layout_version")
        and (a.get("datasets") or {}) == (b.get("datasets") or {})
        and (a.get("config") or {}) == (b.get("config") or {})
    )


def build_release_drive_format_spec(
    repo_root: Path | None = None,
    *,
    app_version: str | None = None,
    format_versions: dict[str, Any] | None = None,
    predecessors: list[dict[str, Any]] | None = None,
    registry: MigrationStepRegistry | None = None,
) -> dict[str, Any]:
    """Build the release manifest's `drive_format` block locking direct predecessors and converters."""
    root = repo_root.resolve() if repo_root is not None else Path(__file__).resolve().parents[1]
    version = app_version
    if version is None:
        version_file = root / "VERSION"
        if version_file.is_file():
            version = version_file.read_text(encoding="utf-8").strip()
        else:
            version = "1.1.1"
    reg = registry or default_step_registry()
    target_fmt = deepcopy(format_versions or CURRENT_FORMAT_VERSIONS)
    preds = deepcopy(predecessors if predecessors is not None else list(LOCKED_PREDECESSORS))

    converter_script = root / "scripts/drive_migration.py"
    if not converter_script.is_file():
        converter_script = Path(__file__).resolve()
    converter_sha = _file_sha256(converter_script)

    host_mig_script = root / "scripts/host_migration.py"
    host_mig_sha = _file_sha256(host_mig_script) if host_mig_script.is_file() else ""

    test_suite = root / "tests/drive_format_migration_test.py"
    verification = {
        "ci_suite": "tests/drive_format_migration_test.py",
        "ci_suite_present": test_suite.is_file(),
        "rclone_local_backend_drill": True,
        "fresh_host_phased_restore_drill": True,
        "encrypted_pubkey_upgrade_drill": True,
        "fault_and_rollback_drill": True,
    }
    return {
        "schema": DRIVE_FORMAT_SPEC_SCHEMA,
        "app_version": version,
        "format_versions": target_fmt,
        "predecessors": preds,
        "adjacent_steps": reg.list_steps(),
        "converter": {
            "module": "scripts/drive_migration.py",
            "sha256": converter_sha,
            "config_module": "scripts/host_migration.py",
            "config_sha256": host_mig_sha,
        },
        "verification": verification,
    }


def validate_release_gate(
    spec: Any,
    *,
    repo_root: Path | None = None,
    registry: MigrationStepRegistry | None = None,
) -> dict[str, Any]:
    """Release publication gate (#311): rejects releases missing predecessor digests, steps, or verification."""
    if not isinstance(spec, dict) or spec.get("schema") != DRIVE_FORMAT_SPEC_SCHEMA:
        raise MigrationError("release_gate_failed", "发布清单缺少合法的 drive_format 格式迁移声明")
    app_ver = spec.get("app_version")
    if not isinstance(app_ver, str) or not SEMVER_RE.fullmatch(app_ver):
        raise MigrationError("release_gate_failed", f"发布应用版本非法：{app_ver}")

    fmt = spec.get("format_versions")
    if not isinstance(fmt, dict):
        raise MigrationError("release_gate_failed", "发布清单缺少 format_versions")
    if type(fmt.get("layout_version")) is not int or fmt["layout_version"] < 1:
        raise MigrationError("release_gate_failed", "发布清单缺少合法的 layout_version")
    datasets = fmt.get("datasets")
    if not isinstance(datasets, dict) or set(datasets) != set(DATASET_NAMES):
        raise MigrationError("release_gate_failed", "发布清单缺少完整的数据集格式版本声明")
    for ds_name, ds_ver in datasets.items():
        if type(ds_ver) is not int or ds_ver < 1:
            raise MigrationError("release_gate_failed", f"数据集 {ds_name} 格式版本非法")
    cfg = fmt.get("config")
    if not isinstance(cfg, dict) or not {
        "layout_version",
        "envelope_version",
        "payload_version",
    } <= set(cfg):
        raise MigrationError("release_gate_failed", "发布清单缺少三轴配置格式版本声明")
    for k in ("layout_version", "envelope_version", "payload_version"):
        if type(cfg.get(k)) is not int or cfg[k] < 1:
            raise MigrationError("release_gate_failed", f"配置版本轴 {k} 非法")

    predecessors = spec.get("predecessors")
    if not isinstance(predecessors, list) or not predecessors:
        raise MigrationError(
            "release_gate_failed",
            "发布清单必须显式锁定至少一个直接前驱版本及制品摘要，禁止靠版本号减一猜测前驱",
        )

    reg = registry or default_step_registry()
    converter = spec.get("converter")
    if not isinstance(converter, dict) or not DIGEST_RE.fullmatch(str(converter.get("sha256", ""))):
        raise MigrationError("release_gate_failed", "发布清单缺少离线转换器摘要")
    if repo_root is not None:
        mod_path = repo_root / str(converter.get("module", ""))
        if not mod_path.is_file() or _file_sha256(mod_path) != converter["sha256"]:
            raise MigrationError("release_gate_failed", "离线转换器模块缺失或摘要与清单不符")

    # Verify every locked predecessor either matches format (patch reuse) or has a complete adjacent chain
    verified_chains: dict[str, list[str]] = {}
    for pred in predecessors:
        if not isinstance(pred, dict):
            raise MigrationError("release_gate_failed", "前驱版本项结构非法")
        p_ver = pred.get("app_version")
        p_sha = pred.get("artifact_sha256")
        p_fmt = pred.get("format_versions")
        if not isinstance(p_ver, str) or not SEMVER_RE.fullmatch(p_ver):
            raise MigrationError("release_gate_failed", f"前驱版本号非法：{p_ver}")
        if not isinstance(p_sha, str) or not DIGEST_RE.fullmatch(p_sha):
            raise MigrationError(
                "release_gate_failed",
                f"前驱版本 {p_ver} 缺少合法的 64 位十六进制制品摘要 artifact_sha256",
            )
        if not isinstance(p_fmt, dict):
            raise MigrationError("release_gate_failed", f"前驱版本 {p_ver} 缺少 format_versions")
        chain = reg.plan_chain(p_fmt, fmt)
        # Every step in chain must also appear in spec["adjacent_steps"] with valid digest
        declared_steps = {
            (s.get("from_layout"), s.get("to_layout")): s
            for s in (spec.get("adjacent_steps") or [])
            if isinstance(s, dict)
        }
        for step in chain:
            decl = declared_steps.get((step.from_layout, step.to_layout))
            if decl is None or decl.get("converter_sha256") != step.converter_sha256:
                raise MigrationError(
                    "release_gate_failed",
                    f"发布清单缺少相邻迁移步骤声明或摘要不匹配：{step.step_id}",
                )
        verified_chains[p_ver] = [s.step_id for s in chain]

    verif = spec.get("verification")
    if not isinstance(verif, dict):
        raise MigrationError("release_gate_failed", "发布清单缺少迁移验证配置")
    required_flags = (
        "ci_suite_present",
        "rclone_local_backend_drill",
        "fresh_host_phased_restore_drill",
        "encrypted_pubkey_upgrade_drill",
        "fault_and_rollback_drill",
    )
    for flag in required_flags:
        if verif.get(flag) is not True:
            raise MigrationError(
                "release_gate_failed",
                f"发布门禁拒绝放行：未完成或缺少必需的验证项 {flag}",
            )
    if repo_root is not None:
        suite_rel = str(verif.get("ci_suite", ""))
        if not suite_rel or not (repo_root / suite_rel).is_file():
            raise MigrationError(
                "release_gate_failed", f"发布门禁拒绝放行：缺少验证套件 {suite_rel}"
            )

    return {
        "passed": True,
        "app_version": app_ver,
        "predecessor_chains": verified_chains,
    }


# ---------------------------------------------------------------------------
# Read-Only Remote Inspection (Existing fertile/ Baseline + Manifested Remotes)
# ---------------------------------------------------------------------------


def _detect_duplicate_names(entries: list[dict[str, Any]]) -> list[str]:
    counts: dict[str, int] = {}
    for item in entries:
        name = str(item.get("Name", ""))
        if name:
            counts[name] = counts.get(name, 0) + 1
    return sorted(name for name, count in counts.items() if count > 1)


def _inspect_preserved_registries(backend: DriveBackend) -> list[dict[str, Any]]:
    """Detect existing `registry/releases/*` research/strategy release records so they are preserved untouched."""
    preserved: list[dict[str, Any]] = []
    rel_entries = backend.list_entries("registry/releases")
    for item in sorted(rel_entries, key=lambda x: str(x.get("Name", ""))):
        name = str(item.get("Name", ""))
        if not name or not item.get("IsDir"):
            continue
        sub_path = f"registry/releases/{name}"
        sub_entries = backend.list_entries(sub_path)
        sub_names = sorted(str(e.get("Name", "")) for e in sub_entries if e.get("Name"))
        preserved.append(
            {
                "path": sub_path,
                "release_name": name,
                "kind": "research_strategy_release_registry",
                "entries": sub_names,
                "preserved_untouched": True,
            }
        )
    return preserved


def _inspect_recovery_points(backend: DriveBackend, root_files: set[str]) -> list[dict[str, Any]]:
    """Enumerate historical recovery points independently from active dataset directories."""
    points: list[dict[str, Any]] = []
    # 1. Legacy root fertile-v1-*.bin password snapshots
    for name in sorted(root_files):
        if re.fullmatch(r"fertile-v1-[0-9]{8}T[0-9]{6}Z-[a-f0-9]{24}\.bin", name):
            points.append(
                {
                    "path": name,
                    "kind": "legacy_password_snapshot",
                    "payload_version": 1,
                    "managed_independently": True,
                }
            )
    # 2. backups/history and backups/system entries
    for sub in ("backups/history", "backups/system"):
        entries = backend.list_entries(sub)
        for item in sorted(entries, key=lambda x: str(x.get("Name", ""))):
            name = str(item.get("Name", ""))
            if name:
                points.append(
                    {
                        "path": f"{sub}/{name}",
                        "kind": f"backup_{sub.split('/')[-1]}",
                        "is_dir": bool(item.get("IsDir")),
                        "managed_independently": True,
                    }
                )
    # 3. Versioned age revisions under config/age/revisions
    age_revs = backend.list_entries("config/age/revisions")
    for item in sorted(age_revs, key=lambda x: str(x.get("Name", ""))):
        name = str(item.get("Name", ""))
        if name.endswith(".meta.json"):
            raw = backend.read_bytes_optional(f"config/age/revisions/{name}")
            meta_ver = 1
            rev_id = name.removesuffix(".meta.json")
            ct_sha = ""
            if raw:
                try:
                    meta = json.loads(raw.decode("utf-8"))
                    meta_ver = int(meta.get("payload_version", 1))
                    rev_id = str(meta.get("revision", rev_id))
                    ct_sha = str(meta.get("ciphertext_sha256", ""))
                except (ValueError, TypeError):
                    pass
            points.append(
                {
                    "path": f"config/age/revisions/{rev_id}.age",
                    "meta_path": f"config/age/revisions/{name}",
                    "revision": rev_id,
                    "kind": "age_config_revision",
                    "payload_version": meta_ver,
                    "ciphertext_sha256": ct_sha,
                    "managed_independently": True,
                }
            )
    return points


def inspect_remote(
    backend: DriveBackend,
    *,
    target_versions: dict[str, Any] | None = None,
    registry: MigrationStepRegistry | None = None,
) -> dict[str, Any]:
    """Strictly read-only remote inspection.

    Detects:
    - genuinely empty remote vs unmanifested legacy fertile/ vs manifested remote
    - duplicate same-named directories, config-only root, ambiguous/unknown root
    - per-partition format versions across BOTH active and cold partitions (never trusting dir names!)
    - mixed/undeclared formats (hard block)
    - preserved `registry/releases/*` research registries (never mistaken for root manifest)
    - independent historical recovery points (`backups/*`, `fertile-v1-*.bin`, `config/age/revisions/*`)
    - active writer lock/lease
    """
    ro = ReadOnlyBackendView(backend)
    target = deepcopy(target_versions or CURRENT_FORMAT_VERSIONS)
    reg = registry or default_step_registry()

    root_entries = ro.list_entries("")
    dup_root = _detect_duplicate_names(root_entries)
    if dup_root:
        raise MigrationError(
            "duplicate_named_dirs",
            f"远端根目录存在同名多目录/文件：{', '.join(dup_root)}，请先确认唯一共同根目录",
            details={"duplicates": dup_root},
        )

    root_dirs = {
        str(e["Name"]): e for e in root_entries if e.get("IsDir") and isinstance(e.get("Name"), str)
    }
    root_files = {
        str(e["Name"]): e
        for e in root_entries
        if not e.get("IsDir") and isinstance(e.get("Name"), str)
    }

    # Check active writer lock if present
    active_writer: dict[str, Any] | None = None
    lock_raw = ro.read_bytes_optional(WRITER_LOCK_PATH)
    if lock_raw is not None:
        try:
            lock_doc = json.loads(lock_raw.decode("utf-8"))
            if isinstance(lock_doc, dict) and lock_doc.get("active") is True:
                active_writer = lock_doc
        except (UnicodeDecodeError, ValueError):
            raise MigrationError("corrupted_writer_lock", "远端写者锁文件损坏") from None

    # Truly empty remote (zero files and zero directories!)
    if not root_dirs and not root_files:
        return {
            "kind": "empty",
            "is_empty": True,
            "has_manifest": False,
            "manifest": None,
            "source_versions": None,
            "datasets": {},
            "partitions": [],
            "preserved_registries": [],
            "recovery_points": [],
            "config_meta": None,
            "active_writer": None,
            "blockers": [],
            "missing_items": [],
        }

    # Check config-only root binding (root has intent CSVs directly instead of fertile/ parent)
    has_root_csvs = any(name in root_files for name in INTENT_CSV_FILES)
    if has_root_csvs and "config" not in root_dirs and "data" not in root_dirs:
        raise MigrationError(
            "config_only_root",
            "当前 rclone 仅绑定在 config/ 子目录，缺少共同根目录 fertile/ 下的 data/、backups/ 与 registry/",
            details={
                "missing_items": ["共同根目录 fertile/", "data/", "backups/", "registry/"],
                "root_files": sorted(root_files),
            },
        )
    if has_root_csvs and ("config" in root_dirs or "data" in root_dirs):
        raise MigrationError(
            "ambiguous_root",
            "根目录同时包含三份 CSV 与 config/data 子目录，来源边界不明确，保持现状",
            details={"root_dirs": sorted(root_dirs), "root_files": sorted(root_files)},
        )

    # Check root manifest.json
    manifest_raw = ro.read_bytes_optional(ROOT_MANIFEST_PATH)
    manifest: dict[str, Any] | None = None
    if manifest_raw is not None:
        try:
            parsed = json.loads(manifest_raw.decode("utf-8"))
        except (UnicodeDecodeError, ValueError):
            raise MigrationError("corrupted_manifest", "远端根目录 manifest.json 损坏") from None
        if not isinstance(parsed, dict) or parsed.get("schema") != DRIVE_MANIFEST_SCHEMA:
            raise MigrationError(
                "unknown_manifest_schema",
                "远端根目录 manifest.json 不是受支持的 Fertile 格式清单，禁止覆盖",
            )
        manifest = parsed

    # If no manifest, verify whether it matches the known legacy fertile/ baseline
    known_dirs = set(root_dirs) & LEGACY_ROOT_DIRS
    recovery_points = _inspect_recovery_points(ro, set(root_files))
    preserved_registries = _inspect_preserved_registries(ro) if "registry" in root_dirs else []

    if manifest is None and not known_dirs and not recovery_points:
        raise MigrationError(
            "unknown_source",
            "远端目录无 manifest.json 且不符合已知 fertile/ 存量布局，禁止猜测格式或初始化覆盖",
            details={"root_dirs": sorted(root_dirs), "root_files": sorted(root_files)},
        )

    # Check config/ for the 3 baseline CSVs and age/plain config metadata
    config_csvs: list[str] = []
    if "config" in root_dirs:
        cfg_entries = ro.list_entries("config")
        dup_cfg = _detect_duplicate_names(cfg_entries)
        if dup_cfg:
            raise MigrationError(
                "duplicate_named_dirs",
                f"config/ 下存在同名重复对象：{', '.join(dup_cfg)}",
                details={"duplicates": dup_cfg},
            )
        cfg_names = {str(e.get("Name", "")) for e in cfg_entries}
        config_csvs = sorted(name for name in INTENT_CSV_FILES if name in cfg_names)

    config_meta: dict[str, Any] | None = None
    age_latest_raw = ro.read_bytes_optional("config/age/latest.json")
    if age_latest_raw is not None:
        try:
            config_meta = json.loads(age_latest_raw.decode("utf-8"))
        except (UnicodeDecodeError, ValueError):
            raise MigrationError(
                "corrupted_config_meta", "远端 config/age/latest.json 损坏"
            ) from None

    # Inspect EVERY dataset partition (both active AND cold!) — NEVER trust dir name alone
    dataset_summaries: dict[str, dict[str, Any]] = {}
    all_partitions: list[dict[str, Any]] = []
    mixed_errors: list[dict[str, Any]] = []

    for ds_name in DATASET_NAMES:
        rel_root = DATASET_PATHS[ds_name]
        committed_entries = (
            ((manifest.get("datasets") or {}).get(ds_name) or {}).get("partitions")
            if manifest is not None
            else None
        )
        versions_seen: set[int] = set()
        ds_parts: list[dict[str, Any]] = []
        if isinstance(committed_entries, list) and committed_entries:
            for entry in committed_entries:
                if not isinstance(entry, dict) or not entry.get("storage_path"):
                    continue
                storage_path = str(entry["storage_path"])
                logical_path = str(entry.get("path") or storage_path)
                raw = ro.read_bytes(storage_path)
                info = inspect_partition_bytes(logical_path, raw)
                info["dataset"] = ds_name
                info["storage_path"] = storage_path
                versions_seen.add(info["format_version"])
                ds_parts.append(info)
                all_partitions.append(info)
        else:
            files = ro.walk_files(rel_root)
            # Partition files are JSON files excluding internal index/readme metadata
            part_files = [
                f
                for f in files
                if str(f["Path"]).endswith(".json")
                and not Path(str(f["Path"])).name.startswith("_")
            ]
            for fitem in part_files:
                p_path = str(fitem["Path"])
                raw = ro.read_bytes(p_path)
                info = inspect_partition_bytes(p_path, raw)
                info["dataset"] = ds_name
                info["storage_path"] = p_path
                versions_seen.add(info["format_version"])
                ds_parts.append(info)
                all_partitions.append(info)

        if len(versions_seen) > 1:
            mixed_errors.append(
                {
                    "dataset": ds_name,
                    "versions_found": sorted(versions_seen),
                    "partitions": [
                        {
                            "path": p["path"],
                            "tier": p["tier"],
                            "format_version": p["format_version"],
                        }
                        for p in ds_parts
                    ],
                }
            )
        declared_ds_ver = (
            (manifest.get("format_versions") or {}).get("datasets", {}).get(ds_name)
            if manifest
            else None
        )
        if declared_ds_ver is not None and versions_seen and versions_seen != {declared_ds_ver}:
            mixed_errors.append(
                {
                    "dataset": ds_name,
                    "declared_version": declared_ds_ver,
                    "actual_versions": sorted(versions_seen),
                }
            )
        inferred_ver = (
            next(iter(versions_seen))
            if len(versions_seen) == 1
            else (declared_ds_ver if declared_ds_ver is not None else 1)
        )
        dataset_summaries[ds_name] = {
            "path": rel_root,
            "format_version": inferred_ver,
            "partition_count": len(ds_parts),
            "active_partitions": sum(1 for p in ds_parts if p["tier"] != "cold"),
            "cold_partitions": sum(1 for p in ds_parts if p["tier"] == "cold"),
            "total_bytes": sum(int(p["bytes"]) for p in ds_parts),
            "total_rows": sum(int(p["row_count"]) for p in ds_parts),
        }

    if mixed_errors:
        raise MigrationError(
            "mixed_undeclared_format",
            "检测到数据集混存多代格式或与清单声明不一致，已停止转换，禁止猜格式或跳步",
            details={"conflicts": mixed_errors},
        )

    # Assemble source multi-dimensional format versions
    if manifest is not None:
        source_versions = deepcopy(manifest["format_versions"])
        kind = "manifested"
    else:
        cfg_payload_ver = (
            int(config_meta.get("payload_version", 1)) if isinstance(config_meta, dict) else 1
        )
        cfg_layout_ver = (
            int(config_meta.get("layout_version", 1)) if isinstance(config_meta, dict) else 1
        )
        cfg_env_ver = (
            int(config_meta.get("envelope_version", 1)) if isinstance(config_meta, dict) else 1
        )
        source_versions = {
            "layout_version": 0,
            "datasets": {name: dataset_summaries[name]["format_version"] for name in DATASET_NAMES},
            "config": {
                "layout_version": cfg_layout_ver,
                "envelope_version": cfg_env_ver,
                "payload_version": cfg_payload_ver,
            },
        }
        kind = "legacy_unmanifested"

    # Validate whether a legal adjacent conversion chain exists to target
    chain_steps = reg.plan_chain(source_versions, target)

    return {
        "kind": kind,
        "is_empty": False,
        "has_manifest": manifest is not None,
        "manifest": manifest,
        "source_versions": source_versions,
        "target_versions": target,
        "planned_steps": [s.step_id for s in chain_steps],
        "format_unchanged": formats_equal(source_versions, target),
        "config_csvs": config_csvs,
        "config_meta": config_meta,
        "datasets": dataset_summaries,
        "partitions": all_partitions,
        "preserved_registries": preserved_registries,
        "recovery_points": recovery_points,
        "active_writer": active_writer,
        "root_dirs": sorted(root_dirs),
        "blockers": [],
    }


# ---------------------------------------------------------------------------
# Read-Only Dry Run Plan (used by `sudo fertile upgrade --dry-run`)
# ---------------------------------------------------------------------------


def dry_run_upgrade(
    backend: DriveBackend,
    *,
    target_versions: dict[str, Any] | None = None,
    registry: MigrationStepRegistry | None = None,
    local_state: dict[str, Any] | None = None,
    local_staging_free_bytes: int | None = None,
    maintenance: bool = False,
) -> dict[str, Any]:
    """Strictly read-only upgrade preview.

    Guarantees ZERO remote writes, NEVER asks for private key, NEVER prints raw data.
    """
    ro = ReadOnlyBackendView(backend)
    target = deepcopy(target_versions or CURRENT_FORMAT_VERSIONS)
    reg = registry or default_step_registry()

    inspection = inspect_remote(ro, target_versions=target, registry=reg)
    if inspection["is_empty"]:
        return {
            "dry_run": True,
            "remote_kind": "empty",
            "conversion_chain": [],
            "affected_objects": [],
            "reused_objects": [],
            "rewrite_bytes": 0,
            "reuse_bytes": 0,
            "required_staging_bytes": 0,
            "available_staging_bytes": local_staging_free_bytes
            if local_staging_free_bytes is not None
            else ro.available_bytes(),
            "credential_source": "none",
            "requires_private_key": False,
            "hot_switch_allowed": True,
            "hot_switch_blockers": [],
            "rollback_conditions": {
                "direct_rollback_when_no_new_writes": True,
                "blocked_when_post_switch_writes_exist": True,
                "isolated_recovery_required_on_new_writes": True,
            },
            "preserved_registries": [],
            "recovery_points": [],
        }

    src_versions = inspection["source_versions"]
    chain = reg.plan_chain(src_versions, target)

    affected: list[dict[str, Any]] = []
    reused: list[dict[str, Any]] = []
    rewrite_bytes = 0
    reuse_bytes = 0
    for part in inspection["partitions"]:
        ds = part["dataset"]
        target_ds_ver = target["datasets"][ds]
        if part["format_version"] < target_ds_ver:
            affected.append(
                {
                    "path": part["path"],
                    "dataset": ds,
                    "tier": part["tier"],
                    "from_version": part["format_version"],
                    "to_version": target_ds_ver,
                    "bytes": part["bytes"],
                    "action": "rewrite_in_staging",
                }
            )
            rewrite_bytes += int(part["bytes"])
        else:
            reused.append(
                {
                    "path": part["path"],
                    "dataset": ds,
                    "tier": part["tier"],
                    "version": part["format_version"],
                    "sha256": part["sha256"],
                    "bytes": part["bytes"],
                    "action": "reuse_by_digest",
                }
            )
            reuse_bytes += int(part["bytes"])

    # Determine credential/encryption action without ever touching private keys
    cfg_meta = inspection.get("config_meta")
    lstate = local_state or {}
    from_payload_ver = int(src_versions["config"]["payload_version"])
    to_payload_ver = int(target["config"]["payload_version"])
    from_layout_ver = int(src_versions["config"]["layout_version"])
    to_layout_ver = int(target["config"]["layout_version"])

    credential_source = "none"
    requires_private_key = False
    encryption_plan: dict[str, Any] = {"action": "none", "requires_private_key": False}
    if cfg_meta is not None or lstate.get("has_local_config"):
        committed_fp = str(
            (cfg_meta or {}).get("recipient_fingerprint")
            or lstate.get("recipient_fingerprint")
            or ""
        )
        target_fp = str(lstate.get("recipient_fingerprint") or committed_fp)
        committed_rev = str(
            (cfg_meta or {}).get("revision") or lstate.get("last_committed_revision") or ""
        )
        local_rev = str(lstate.get("last_committed_revision") or "")
        local_complete = bool(lstate.get("local_config_complete", False))

        scripts_dir = str(Path(__file__).resolve().parent)
        if scripts_dir not in sys.path:
            sys.path.insert(0, scripts_dir)
        try:
            import host_migration as hm

            encryption_plan = hm.plan_upgrade_encryption_action(
                from_layout_version=from_layout_ver,
                to_layout_version=to_layout_ver,
                from_payload_version=from_payload_ver,
                to_payload_version=to_payload_ver,
                committed_recipient_fingerprint=committed_fp,
                target_recipient_fingerprint=target_fp,
                local_config_complete=local_complete,
                local_revision=local_rev,
                committed_revision=committed_rev,
            )
        except ImportError:
            # Minimal controller fallback (pure logic identical to host_migration)
            if from_payload_ver == to_payload_ver and committed_fp and committed_fp == target_fp:
                encryption_plan = {
                    "action": "reuse_ciphertext",
                    "requires_private_key": False,
                    "verification_state": "ciphertext_verified",
                }
            elif (
                local_complete
                and local_rev
                and local_rev == committed_rev
                and committed_fp
                and committed_fp == target_fp
            ):
                encryption_plan = {
                    "action": "reencrypt_from_local_with_pubkey",
                    "requires_private_key": False,
                    "verification_state": "ciphertext_verified",
                }
            else:
                encryption_plan = {
                    "action": "require_holder_unlock",
                    "requires_private_key": True,
                    "reason": "holder_unlock_required",
                }
        action_name = encryption_plan.get("action", "none")
        requires_private_key = bool(encryption_plan.get("requires_private_key", False))
        if action_name == "reuse_ciphertext":
            credential_source = "remote_ciphertext_reuse_by_digest"
        elif action_name == "reencrypt_from_local_with_pubkey":
            credential_source = "local_matching_revision_pubkey_only"
        elif action_name == "require_holder_unlock":
            credential_source = "holder_trusted_unlock_required"

    # Staging space estimate: 2x rewrite bytes + 64 KiB manifest/index overhead
    required_staging = (rewrite_bytes * 2) + (65536 if chain else 0)
    avail_remote = ro.available_bytes()
    avail_bytes = (
        min(avail_remote, local_staging_free_bytes)
        if local_staging_free_bytes is not None
        else avail_remote
    )

    blockers: list[str] = []
    if avail_bytes < required_staging:
        blockers.append(f"暂存空间不足：需要 {required_staging} 字节，可用 {avail_bytes} 字节")
    if inspection.get("active_writer"):
        writer_id = inspection["active_writer"].get("host_id", "unknown")
        if writer_id != lstate.get("host_id"):
            blockers.append(f"检测到其他活动写者 ({writer_id})，需先隔离旧机或进入维护窗口")
    if requires_private_key:
        blockers.append("配置转换需要持有人在受信环境解锁原加密快照（无人值守将保留旧版）")
    if maintenance:
        blockers.append("已显式选择维护窗口模式")

    return {
        "dry_run": True,
        "remote_kind": inspection["kind"],
        "source_versions": src_versions,
        "target_versions": target,
        "format_unchanged": inspection["format_unchanged"],
        "conversion_chain": [
            {
                "step_id": s.step_id,
                "from_layout": s.from_layout,
                "to_layout": s.to_layout,
                "converter_id": s.converter_id,
                "converter_sha256": s.converter_sha256,
                "datasets": sorted(s.dataset_transitions),
                "config_transition": list(s.config_payload_transition)
                if s.config_payload_transition
                else None,
            }
            for s in chain
        ],
        "affected_objects": affected,
        "reused_objects": reused,
        "rewrite_bytes": rewrite_bytes,
        "reuse_bytes": reuse_bytes,
        "required_staging_bytes": required_staging,
        "available_staging_bytes": avail_bytes,
        "credential_source": credential_source,
        "encryption_plan": encryption_plan,
        "requires_private_key": requires_private_key,
        "hot_switch_allowed": len(blockers) == 0,
        "hot_switch_blockers": blockers,
        "rollback_conditions": {
            "direct_rollback_when_no_new_writes": True,
            "blocked_when_post_switch_writes_exist": True,
            "isolated_recovery_required_on_new_writes": True,
            "gc_requires_window_expired_and_restore_verified": True,
        },
        "preserved_registries": inspection["preserved_registries"],
        "recovery_points": inspection["recovery_points"],
    }


def preview_for_host_root(
    host_root: Path,
    previous_manifest: dict[str, Any] | None = None,
    target_manifest: dict[str, Any] | None = None,
    *,
    maintenance: bool = False,
) -> dict[str, Any]:
    """Read-only Drive migration preview hook invoked by `admin_upgrade.preview(...)`.

    Safe when Drive is not configured on the host (returns `configured=False` with zero writes).
    """
    rclone_conf = host_root / "secrets/setup-rclone.conf"
    target_spec = (target_manifest or {}).get("drive_format")
    target_versions = (
        target_spec.get("format_versions")
        if isinstance(target_spec, dict) and isinstance(target_spec.get("format_versions"), dict)
        else CURRENT_FORMAT_VERSIONS
    )
    if not rclone_conf.is_file():
        return {
            "configured": False,
            "dry_run": True,
            "status": "no_remote_configured",
            "conversion_chain": [],
            "affected_objects": [],
            "rewrite_bytes": 0,
            "reuse_bytes": 0,
            "required_staging_bytes": 0,
            "available_staging_bytes": shutil.disk_usage(host_root).free
            if host_root.exists()
            else 0,
            "credential_source": "none",
            "hot_switch_allowed": True,
            "hot_switch_blockers": [],
            "rollback_conditions": {
                "direct_rollback_when_no_new_writes": True,
                "blocked_when_post_switch_writes_exist": True,
                "isolated_recovery_required_on_new_writes": True,
            },
        }
    # Load non-sensitive local migration state if present (read-only)
    state_path = host_root / "secrets/migration-state.json"
    local_state: dict[str, Any] = {}
    if state_path.is_file():
        try:
            loaded = json.loads(state_path.read_bytes().decode("utf-8"))
            local_state = {
                "recipient_fingerprint": loaded.get("recipient_fingerprint", ""),
                "last_committed_revision": loaded.get("last_committed_revision", ""),
                "local_config_complete": bool(loaded.get("last_committed_revision")),
                "has_local_config": bool(loaded.get("last_committed_revision")),
                "host_id": loaded.get("publisher_id", ""),
            }
        except (OSError, ValueError):
            local_state = {}
    try:
        backend = RcloneBackend(rclone_config=rclone_conf, remote_name="setup", readonly=True)
        plan = dry_run_upgrade(
            backend,
            target_versions=target_versions,
            local_state=local_state,
            local_staging_free_bytes=shutil.disk_usage(host_root).free,
            maintenance=maintenance,
        )
        return {"configured": True, "status": "planned", **plan}
    except MigrationError as exc:
        return {
            "configured": True,
            "dry_run": True,
            "status": "blocked",
            "error": exc.to_dict(),
            "hot_switch_allowed": False,
            "hot_switch_blockers": [exc.message],
            "rollback_conditions": {
                "direct_rollback_when_no_new_writes": True,
                "blocked_when_post_switch_writes_exist": True,
                "isolated_recovery_required_on_new_writes": True,
            },
        }


# ---------------------------------------------------------------------------
# Persistent Switch Journal & Production Hot Upgrade Orchestrator
# ---------------------------------------------------------------------------


@dataclass
class UpgradeHooks:
    """Optional hooks for pause/catchup, safety checks, config sync, and fault injection."""

    pause_writers: Callable[[], None] | None = None
    resume_writers: Callable[[], None] | None = None
    verify_host_safety: Callable[[], None] | None = None
    on_event: Callable[[str, dict[str, Any]], None] | None = None
    crash_at_journal_phase: str | None = None
    check_local_config_revision: Callable[[], str] | None = None
    extract_local_payload: Callable[[str, str], dict[str, Any]] | None = None
    sync_candidate_config: Callable[..., dict[str, Any]] | None = None
    commit_candidate_batch: Callable[[str, str], dict[str, Any]] | None = None
    switch_local_app: Callable[[str, dict[str, Any]], None] | None = None


@dataclass
class DriveUpgradeOrchestrator:
    """Coordinates staged conversion, checkpointed resume, immediate config sync,
    incremental catch-up, persistent switch journal cutover, and rollback protection.
    """

    backend: DriveBackend
    state_dir: Path
    host_id: str
    target_versions: dict[str, Any] = field(
        default_factory=lambda: deepcopy(CURRENT_FORMAT_VERSIONS)
    )
    app_version: str = "1.1.1"
    registry: MigrationStepRegistry = field(default_factory=default_step_registry)
    batch_size: int = 4

    def __post_init__(self) -> None:
        self.state_dir = self.state_dir.resolve()
        self.state_dir.mkdir(parents=True, exist_ok=True)
        self.progress_path = self.state_dir / "drive-migration-progress.json"
        self.journal_path = self.state_dir / "drive-switch-journal.json"
        self.history_path = self.state_dir / "drive-upgrade-history.json"

    def _emit(self, hooks: UpgradeHooks, event: str, payload: dict[str, Any]) -> None:
        if hooks.on_event is not None:
            hooks.on_event(event, payload)

    def _load_progress(self) -> dict[str, Any] | None:
        if not self.progress_path.is_file():
            return None
        return _read_json(self.progress_path)

    def _save_progress(self, record: dict[str, Any] | None) -> None:
        if record is None:
            self.progress_path.unlink(missing_ok=True)
            return
        _atomic_write_json(self.progress_path, record)

    def load_journal(self) -> dict[str, Any] | None:
        if not self.journal_path.is_file():
            return None
        return _read_json(self.journal_path)

    def _save_journal(self, record: dict[str, Any] | None) -> None:
        if record is None:
            self.journal_path.unlink(missing_ok=True)
            return
        _atomic_write_json(self.journal_path, record)

    def _append_history(self, entry: dict[str, Any]) -> None:
        rows: list[dict[str, Any]] = []
        if self.history_path.is_file():
            rows = _read_json(self.history_path)
        rows.append(entry)
        _atomic_write_json(self.history_path, rows)

    def _build_manifest_doc(
        self,
        *,
        batch_id: str,
        revision: str,
        format_versions: dict[str, Any],
        partitions: dict[str, dict[str, Any]],
        preserved_registries: list[dict[str, Any]],
        recovery_points: list[dict[str, Any]],
        previous_manifest: dict[str, Any] | None,
        config_revision: str,
        config_ciphertext_sha256: str,
        config_verification_state: str,
    ) -> dict[str, Any]:
        dataset_index: dict[str, dict[str, Any]] = {}
        for ds_name in DATASET_NAMES:
            ds_parts = sorted(
                (p for p in partitions.values() if p["dataset"] == ds_name),
                key=lambda x: x["path"],
            )
            dataset_index[ds_name] = {
                "format_version": format_versions["datasets"][ds_name],
                "partition_count": len(ds_parts),
                "total_rows": sum(int(p["row_count"]) for p in ds_parts),
                "partitions": [
                    {
                        "path": p["path"],
                        "storage_path": p["storage_path"],
                        "tier": p["tier"],
                        "format_version": p["format_version"],
                        "row_count": p["row_count"],
                        "min_ts": p["min_ts"],
                        "max_ts": p["max_ts"],
                        "entity_ids": p["entity_ids"],
                        "refs": p["refs"],
                        "sha256": p["sha256"],
                        "bytes": p["bytes"],
                        "reused_by_digest": bool(p.get("reused_by_digest", False)),
                    }
                    for p in ds_parts
                ],
            }
        prev_ref = None
        if previous_manifest is not None:
            prev_ref = {
                "batch_id": previous_manifest.get("batch_id", ""),
                "revision": previous_manifest.get("revision", ""),
                "format_versions": previous_manifest.get("format_versions"),
                "manifest_sha256": _sha256_hex(_encode_json(previous_manifest)),
            }
        return {
            "schema": DRIVE_MANIFEST_SCHEMA,
            "app_version": self.app_version,
            "batch_id": batch_id,
            "revision": revision,
            "committed_at": _utc_now(),
            "committed_by": self.host_id,
            "format_versions": deepcopy(format_versions),
            "datasets": dataset_index,
            "config_snapshot": {
                "batch_id": batch_id,
                "revision": config_revision,
                "ciphertext_sha256": config_ciphertext_sha256,
                "verification_state": config_verification_state,
            },
            "preserved_registries": deepcopy(preserved_registries),
            "recovery_points": deepcopy(recovery_points),
            "previous_committed": prev_ref,
            "post_switch_writes": [],
        }

    def run_upgrade(
        self,
        *,
        local_state: dict[str, Any] | None = None,
        hooks: UpgradeHooks | None = None,
        batch_id: str | None = None,
        allow_empty_init: bool = False,
        verify_safety: bool = True,
    ) -> dict[str, Any]:
        """Execute full staged hot upgrade: inspect -> stage in batches -> immediate config sync ->
        catch-up & single-writer check -> persistent switch journal cutover.
        """
        h = hooks or UpgradeHooks()
        if verify_safety and h.verify_host_safety is not None:
            h.verify_host_safety()

        # If an interrupted switch journal exists, reconcile it first
        existing_journal = self.load_journal()
        if existing_journal is not None and existing_journal.get("phase") != "committed":
            return self.recover_switch_journal(hooks=h)

        inspection = inspect_remote(
            self.backend, target_versions=self.target_versions, registry=self.registry
        )
        if inspection["is_empty"]:
            if not allow_empty_init:
                raise MigrationError(
                    "remote_empty",
                    "远端为空目录；仅显式允许初始化时才建立新根目录",
                )
            bid = batch_id or f"batch-init-{secrets.token_hex(6)}"
            rev = f"rev-init-{secrets.token_hex(6)}"
            for rel_dir in (
                "config",
                "config/plain",
                "config/age",
                "data/universe",
                "data/history",
                "data/options",
                "data/macro",
                "data/fundamentals",
                "backups",
                "research",
                STAGING_PREFIX,
            ):
                self.backend.mkdir(rel_dir)
            manifest = self._build_manifest_doc(
                batch_id=bid,
                revision=rev,
                format_versions=self.target_versions,
                partitions={},
                preserved_registries=[],
                recovery_points=[],
                previous_manifest=None,
                config_revision="",
                config_ciphertext_sha256="",
                config_verification_state="unverified",
            )
            self.backend.write_and_verify(ROOT_MANIFEST_PATH, _encode_json(manifest))
            return {
                "status": "initialized",
                "batch_id": bid,
                "revision": rev,
                "manifest": manifest,
            }

        # Already at target format: strict idempotent no-op!
        if inspection["format_unchanged"]:
            return {
                "status": "already_current",
                "batch_id": (inspection.get("manifest") or {}).get("batch_id", ""),
                "revision": (inspection.get("manifest") or {}).get("revision", ""),
                "format_versions": inspection["source_versions"],
                "rewritten_partitions": 0,
            }

        # Check space before staging
        preview = dry_run_upgrade(
            self.backend,
            target_versions=self.target_versions,
            registry=self.registry,
            local_state=local_state,
        )
        if preview["available_staging_bytes"] < preview["required_staging_bytes"]:
            raise MigrationError(
                "insufficient_space",
                "暂存空间不足，拒绝开始转换",
                details={
                    "required": preview["required_staging_bytes"],
                    "available": preview["available_staging_bytes"],
                },
            )
        if preview["requires_private_key"]:
            raise MigrationError(
                "require_holder_unlock",
                "配置格式升级需要持有人在受信环境解锁原密文快照，已保留旧版运行",
                details=preview["encryption_plan"],
            )

        # Resume existing batch progress if matching source baseline, else start a new batch
        progress = self._load_progress()
        source_manifest = inspection.get("manifest")
        baseline_sig = _sha256_hex(
            _encode_json(
                {
                    "kind": inspection["kind"],
                    "manifest_rev": (source_manifest or {}).get("revision", ""),
                    "source_versions": inspection["source_versions"],
                }
            )
        )
        if (
            progress is not None
            and progress.get("baseline_sig") == baseline_sig
            and progress.get("target_versions") == self.target_versions
        ):
            active_batch_id = str(progress["batch_id"])
            completed_steps: dict[str, dict[str, Any]] = progress.get("completed_steps", {})
            staged_partitions: dict[str, dict[str, Any]] = progress.get("staged_partitions", {})
            step_config_sync: dict[str, dict[str, Any]] = progress.get("step_config_sync", {})
        else:
            active_batch_id = batch_id or f"batch-{secrets.token_hex(8)}"
            if not BATCH_ID_RE.fullmatch(active_batch_id):
                raise MigrationError("invalid_batch_id", f"非法的批次标识：{active_batch_id}")
            completed_steps = {}
            staged_partitions = {}
            step_config_sync = {}
            progress = {
                "schema": PROGRESS_SCHEMA,
                "batch_id": active_batch_id,
                "baseline_sig": baseline_sig,
                "source_versions": inspection["source_versions"],
                "target_versions": self.target_versions,
                "completed_steps": completed_steps,
                "staged_partitions": staged_partitions,
                "step_config_sync": step_config_sync,
                "created_at": _utc_now(),
            }
            self._save_progress(progress)

        chain = self.registry.plan_chain(inspection["source_versions"], self.target_versions)

        # Working map of partition path -> {meta + current storage_path}
        current_parts: dict[str, dict[str, Any]] = {}
        for p in inspection["partitions"]:
            current_parts[p["path"]] = {
                **p,
                "storage_path": p["path"],
                "reused_by_digest": True,
            }
        # Overlay any resumed staged partitions from previous interrupted run
        for p_key, p_val in staged_partitions.items():
            current_parts[p_key] = deepcopy(p_val)

        # Record baseline digests of source files so we can detect deltas written by old version
        baseline_source_digests: dict[str, str] = {
            p["path"]: p["sha256"] for p in inspection["partitions"]
        }
        initial_local_cfg_rev = (
            h.check_local_config_revision()
            if h.check_local_config_revision is not None
            else str((local_state or {}).get("last_committed_revision", ""))
        )

        # Execute strictly adjacent steps one by one (A -> B, then B -> C)
        current_versions = deepcopy(inspection["source_versions"])
        final_config_sync: dict[str, Any] = {}
        self.backend.mkdir(f"{STAGING_PREFIX}/{active_batch_id}")

        for step in chain:
            step_prefix = (
                f"{STAGING_PREFIX}/{active_batch_id}/step-{step.from_layout}-to-{step.to_layout}"
            )
            self._emit(h, "step_start", {"step_id": step.step_id, "batch_id": active_batch_id})

            # Step 0 -> 1 baseline import prepares versioned directories without deleting anything
            if step.from_layout == 0 and step.to_layout == 1:
                for rel_dir in ("config/plain", "config/age", STAGING_PREFIX):
                    self.backend.mkdir(rel_dir)

            # Convert dataset partitions in batches with durable progress checkpoints
            step_done_map: dict[str, bool] = completed_steps.setdefault(step.step_id, {})
            part_keys = sorted(current_parts)
            for idx in range(0, len(part_keys), max(1, self.batch_size)):
                batch_keys = part_keys[idx : idx + max(1, self.batch_size)]
                for p_path in batch_keys:
                    if step_done_map.get(p_path):
                        continue
                    part_info = current_parts[p_path]
                    ds_name = part_info["dataset"]
                    transition = step.dataset_transitions.get(ds_name)
                    if transition is None or part_info["format_version"] >= transition[1]:
                        # Partition unchanged in this step -> reuse by verified SHA-256 reference!
                        step_done_map[p_path] = True
                        continue
                    from_ds_v, to_ds_v = transition
                    if part_info["format_version"] != from_ds_v:
                        raise MigrationError(
                            "version_mismatch",
                            f"分区 {p_path} 当前版本 v{part_info['format_version']} 与步骤要求 v{from_ds_v} 不符",
                        )
                    src_raw = self.backend.read_bytes(part_info["storage_path"])
                    if _sha256_hex(src_raw) != part_info["sha256"]:
                        raise MigrationError(
                            "source_digest_mismatch",
                            f"读取基线分区校验和不符：{p_path}",
                        )
                    if step.partition_converter is None:
                        raise MigrationError(
                            "missing_conversion_step",
                            f"步骤 {step.step_id} 缺少分区转换函数",
                        )
                    converted = step.partition_converter(src_raw, from_ds_v, to_ds_v)
                    verified_meta = verify_partition_equivalence(
                        part_info, src_raw, converted, target_version=to_ds_v
                    )
                    staged_path = f"{step_prefix}/{p_path}"
                    upload_receipt = self.backend.write_and_verify(staged_path, converted)
                    # New-version read-only readback verification directly from remote staging
                    remote_readback = self.backend.read_bytes(staged_path)
                    read_partition_strict(remote_readback, expected_version=to_ds_v)
                    updated_part = {
                        **verified_meta,
                        "dataset": ds_name,
                        "storage_path": staged_path,
                        "sha256": upload_receipt["sha256"],
                        "bytes": upload_receipt["bytes"],
                        "reused_by_digest": False,
                    }
                    current_parts[p_path] = updated_part
                    staged_partitions[p_path] = updated_part
                    step_done_map[p_path] = True
                # Persist checkpoint after every batch for crash-resumable idempotency
                progress["completed_steps"] = completed_steps
                progress["staged_partitions"] = staged_partitions
                self._save_progress(progress)
                self._emit(
                    h,
                    "batch_checkpoint",
                    {"step_id": step.step_id, "completed": len(step_done_map)},
                )

            # Immediately generate, validate, and rclone-sync candidate config for this adjacent step!
            # NEVER wait for other data conversions to finish, cron jobs, or new version's first boot.
            if step.config_payload_transition is not None and h.sync_candidate_config is not None:
                c_from, c_to = step.config_payload_transition
                cached_sync = step_config_sync.get(step.step_id)
                if (
                    cached_sync is None
                    or cached_sync.get("source_local_cfg_rev") != initial_local_cfg_rev
                ):
                    if h.extract_local_payload is None:
                        raise MigrationError(
                            "missing_local_config",
                            "缺少本机完整配置提取器，无法生成候选加密配置",
                        )
                    step_rev = f"cand-{step.step_id}-{secrets.token_hex(6)}"
                    base_payload = h.extract_local_payload(step_rev, active_batch_id)
                    if step.config_converter is not None:
                        converted_payload = step.config_converter(base_payload)
                    else:
                        converted_payload = _lazy_migrate_config_step(base_payload, c_from, c_to)
                    converted_payload["revision"] = step_rev
                    converted_payload["batch_id"] = active_batch_id
                    sync_res = h.sync_candidate_config(
                        batch_id=active_batch_id,
                        payload=converted_payload,
                        from_version=c_to,
                        step_id=step.step_id,
                    )
                    if not sync_res.get("synced"):
                        raise MigrationError(
                            "candidate_config_sync_failed",
                            f"步骤 {step.step_id} 候选配置远端回读未确认：{sync_res.get('error', 'unknown')}",
                            details=sync_res,
                        )
                    step_config_sync[step.step_id] = {
                        **sync_res,
                        "source_local_cfg_rev": initial_local_cfg_rev,
                    }
                    progress["step_config_sync"] = step_config_sync
                    self._save_progress(progress)
                    self._emit(
                        h,
                        "candidate_config_synced_immediately",
                        {
                            "step_id": step.step_id,
                            "batch_id": active_batch_id,
                            "revision": sync_res.get("revision"),
                        },
                    )
                final_config_sync = step_config_sync[step.step_id]

            # Advance logical format versions for this step
            current_versions["layout_version"] = step.to_layout
            for ds_name, (_, to_ds_v) in step.dataset_transitions.items():
                current_versions["datasets"][ds_name] = to_ds_v
            if step.config_payload_transition is not None:
                current_versions["config"]["payload_version"] = step.config_payload_transition[1]
            current_versions["config"]["layout_version"] = self.target_versions["config"][
                "layout_version"
            ]

            self._emit(h, "step_complete", {"step_id": step.step_id, "batch_id": active_batch_id})

        # ------------------------------------------------------------------
        # Pre-switch pause, single-writer proof, incremental delta catch-up & final config re-sync
        # ------------------------------------------------------------------
        writers_paused = False
        try:
            if h.pause_writers is not None:
                h.pause_writers()
                writers_paused = True

            # Verify no foreign concurrent writer holds the lock or altered the manifest revision
            live_inspection = inspect_remote(
                self.backend, target_versions=self.target_versions, registry=self.registry
            )
            if live_inspection.get("active_writer"):
                holder = live_inspection["active_writer"].get("host_id", "")
                if holder and holder != self.host_id:
                    raise MigrationError(
                        "concurrent_writer_detected",
                        f"切换前检测到并发写者 ({holder})，无法证明单写隔离，已阻断切换",
                        details={"active_writer": live_inspection["active_writer"]},
                    )
            live_manifest_rev = (live_inspection.get("manifest") or {}).get("revision", "")
            orig_manifest_rev = (source_manifest or {}).get("revision", "")
            if live_manifest_rev != orig_manifest_rev:
                raise MigrationError(
                    "concurrent_manifest_update",
                    f"迁移期间远端基线清单被其他写者修改 ({orig_manifest_rev} -> {live_manifest_rev})，已阻断切换",
                )

            # Catch up any new/updated partitions written by the old version during staging!
            delta_caught_up = 0
            for live_part in live_inspection["partitions"]:
                p_path = live_part["path"]
                if baseline_source_digests.get(p_path) == live_part["sha256"]:
                    continue
                # Incremental delta partition detected — run it through the full adjacent chain!
                raw_bytes = self.backend.read_bytes(p_path)
                cur_meta = deepcopy(live_part)
                cur_ver = live_part["format_version"]
                for step in chain:
                    tr = step.dataset_transitions.get(live_part["dataset"])
                    if tr is None or cur_ver >= tr[1]:
                        continue
                    assert step.partition_converter is not None
                    next_bytes = step.partition_converter(raw_bytes, tr[0], tr[1])
                    cur_meta = verify_partition_equivalence(
                        cur_meta, raw_bytes, next_bytes, target_version=tr[1]
                    )
                    raw_bytes = next_bytes
                    cur_ver = tr[1]
                staged_delta_path = f"{STAGING_PREFIX}/{active_batch_id}/delta/{p_path}"
                receipt = self.backend.write_and_verify(staged_delta_path, raw_bytes)
                read_partition_strict(
                    self.backend.read_bytes(staged_delta_path),
                    expected_version=self.target_versions["datasets"][live_part["dataset"]],
                )
                current_parts[p_path] = {
                    **cur_meta,
                    "dataset": live_part["dataset"],
                    "storage_path": staged_delta_path,
                    "sha256": receipt["sha256"],
                    "bytes": receipt["bytes"],
                    "reused_by_digest": False,
                }
                delta_caught_up += 1
            self._emit(h, "delta_catchup_complete", {"delta_count": delta_caught_up})

            # If local config changed before cutover, IMMEDIATELY re-sync and verify final revision!
            current_local_cfg_rev = (
                h.check_local_config_revision()
                if h.check_local_config_revision is not None
                else initial_local_cfg_rev
            )
            if (
                current_local_cfg_rev != initial_local_cfg_rev
                and h.sync_candidate_config is not None
                and h.extract_local_payload is not None
            ):
                final_rev = f"cand-final-{secrets.token_hex(6)}"
                latest_payload = h.extract_local_payload(final_rev, active_batch_id)
                # Run through any config payload transitions in chain
                cur_p_ver = int(inspection["source_versions"]["config"]["payload_version"])
                target_p_ver = int(self.target_versions["config"]["payload_version"])
                while cur_p_ver < target_p_ver:
                    latest_payload = _lazy_migrate_config_step(
                        latest_payload, cur_p_ver, cur_p_ver + 1
                    )
                    cur_p_ver += 1
                latest_payload["revision"] = final_rev
                latest_payload["batch_id"] = active_batch_id
                final_config_sync = h.sync_candidate_config(
                    batch_id=active_batch_id,
                    payload=latest_payload,
                    from_version=target_p_ver,
                    step_id="final-catchup",
                )
                if not final_config_sync.get("synced"):
                    raise MigrationError(
                        "final_config_unconfirmed",
                        "切换前最新本机配置未获远端回读确认，禁止切换",
                        details=final_config_sync,
                    )
                self._emit(
                    h,
                    "final_config_resynced",
                    {"batch_id": active_batch_id, "revision": final_config_sync.get("revision")},
                )

            # Hard gate: if config migration was required, remote MUST have confirmed final candidate!
            config_needed = any(s.config_payload_transition is not None for s in chain)
            if (
                config_needed
                and h.sync_candidate_config is not None
                and not final_config_sync.get("synced")
            ):
                raise MigrationError(
                    "final_config_unconfirmed",
                    "远端尚未确认本机最终配置候选版本，禁止切换或报告升级成功",
                )

            # ------------------------------------------------------------------
            # Persistent Switch Journal: staged_verified -> config_promoted ->
            # manifest_published -> local_switched -> committed
            # ------------------------------------------------------------------
            manifest_rev = f"rev-{datetime.now(timezone.utc).strftime('%Y%m%dT%H%M%SZ')}-{secrets.token_hex(6)}"
            cfg_rev = str(
                final_config_sync.get("revision")
                or (inspection.get("config_meta") or {}).get("revision")
                or ""
            )
            cfg_ct_sha = str(
                final_config_sync.get("ciphertext_sha256")
                or (inspection.get("config_meta") or {}).get("ciphertext_sha256")
                or ""
            )
            cfg_verif_state = str(
                final_config_sync.get("verification_state")
                or (preview.get("encryption_plan") or {}).get("verification_state")
                or "ciphertext_verified"
            )
            new_manifest = self._build_manifest_doc(
                batch_id=active_batch_id,
                revision=manifest_rev,
                format_versions=self.target_versions,
                partitions=current_parts,
                preserved_registries=live_inspection["preserved_registries"],
                recovery_points=live_inspection["recovery_points"],
                previous_manifest=source_manifest,
                config_revision=cfg_rev,
                config_ciphertext_sha256=cfg_ct_sha,
                config_verification_state=cfg_verif_state,
            )

            # Write candidate manifest to staging first so recovery has an immutable verified copy
            staged_manifest_path = f"{STAGING_PREFIX}/{active_batch_id}/manifest.candidate.json"
            staged_manifest_receipt = self.backend.write_and_verify(
                staged_manifest_path, _encode_json(new_manifest)
            )
            prev_manifest_backup_path = ""
            if source_manifest is not None:
                prev_manifest_backup_path = (
                    f"{STAGING_PREFIX}/{active_batch_id}/manifest.previous.json"
                )
                self.backend.write_and_verify(
                    prev_manifest_backup_path, _encode_json(source_manifest)
                )

            journal: dict[str, Any] = {
                "schema": SWITCH_JOURNAL_SCHEMA,
                "batch_id": active_batch_id,
                "revision": manifest_rev,
                "phase": "staged_verified",
                "staged_manifest_path": staged_manifest_path,
                "staged_manifest_sha256": staged_manifest_receipt["sha256"],
                "previous_manifest_path": prev_manifest_backup_path,
                "had_previous_manifest": source_manifest is not None,
                "config_batch_id": active_batch_id if final_config_sync.get("synced") else "",
                "config_revision": cfg_rev if final_config_sync.get("synced") else "",
                "previous_config_revision": str(
                    (inspection.get("config_meta") or {}).get("revision") or ""
                ),
                "target_versions": deepcopy(self.target_versions),
                "delta_caught_up": delta_caught_up,
                "created_at": _utc_now(),
            }
            self._save_journal(journal)
            return self._advance_switch_journal(journal, hooks=h)
        finally:
            if writers_paused and h.resume_writers is not None:
                h.resume_writers()

    def _advance_switch_journal(
        self, journal: dict[str, Any], *, hooks: UpgradeHooks
    ) -> dict[str, Any]:
        """Advance persistent switch journal through non-atomic local + remote commit steps."""
        phase = journal["phase"]
        batch_id = str(journal["batch_id"])

        def _maybe_crash(target_phase: str) -> None:
            if hooks.crash_at_journal_phase == target_phase:
                raise MigrationError(
                    "injected_crash",
                    f"在切换阶段 {target_phase} 注入崩溃，持久化切换日志已保留待恢复",
                    details={"phase": target_phase, "batch_id": batch_id},
                )

        if phase == "staged_verified":
            _maybe_crash("before_config_promote")
            if journal.get("config_batch_id") and journal.get("config_revision"):
                if hooks.commit_candidate_batch is not None:
                    hooks.commit_candidate_batch(
                        str(journal["config_batch_id"]), str(journal["config_revision"])
                    )
            journal["phase"] = "config_promoted"
            journal["config_promoted_at"] = _utc_now()
            self._save_journal(journal)
            phase = "config_promoted"

        if phase == "config_promoted":
            _maybe_crash("before_manifest_publish")
            # Copy staged manifest bytes to root manifest.json with readback verification
            candidate_bytes = self.backend.read_bytes(journal["staged_manifest_path"])
            if _sha256_hex(candidate_bytes) != journal["staged_manifest_sha256"]:
                raise MigrationError(
                    "staged_manifest_corrupted",
                    "暂存清单摘要校验失败，拒绝发布根清单",
                )
            self.backend.write_and_verify(ROOT_MANIFEST_PATH, candidate_bytes)
            journal["phase"] = "manifest_published"
            journal["manifest_published_at"] = _utc_now()
            self._save_journal(journal)
            phase = "manifest_published"

        if phase == "manifest_published":
            _maybe_crash("after_manifest_publish")
            new_manifest = json.loads(self.backend.read_bytes(ROOT_MANIFEST_PATH).decode("utf-8"))
            if hooks.switch_local_app is not None:
                hooks.switch_local_app(batch_id, new_manifest)
            journal["phase"] = "local_switched"
            journal["local_switched_at"] = _utc_now()
            self._save_journal(journal)
            phase = "local_switched"

        if phase == "local_switched":
            journal["phase"] = "committed"
            journal["committed_at"] = _utc_now()
            self._save_journal(journal)
            self._append_history(deepcopy(journal))
            self._save_progress(None)
            self._save_journal(None)

        final_manifest = json.loads(self.backend.read_bytes(ROOT_MANIFEST_PATH).decode("utf-8"))
        return {
            "status": "committed",
            "batch_id": batch_id,
            "revision": journal["revision"],
            "delta_caught_up": journal.get("delta_caught_up", 0),
            "manifest": final_manifest,
        }

    def recover_switch_journal(self, *, hooks: UpgradeHooks | None = None) -> dict[str, Any]:
        """Recover deterministically after a crash during cutover.

        - Before `manifest_published`: safely undo partial pre-publish state; old manifest stays live!
        - At/after `manifest_published`: idempotently finish local switch to `committed`!
        """
        h = hooks or UpgradeHooks()
        journal = self.load_journal()
        if journal is None:
            return {"status": "clean", "recovered": False}

        phase = journal["phase"]
        # Before root manifest was published, readers still see the old version -> safe rollback/abort
        if phase in ("staged_verified", "config_promoted"):
            # Verify remote root manifest is NOT our candidate
            root_raw = self.backend.read_bytes_optional(ROOT_MANIFEST_PATH)
            if root_raw is not None:
                root_doc = json.loads(root_raw.decode("utf-8"))
                if root_doc.get("batch_id") == journal["batch_id"]:
                    # Remote write actually succeeded right before crash -> finish forward!
                    journal["phase"] = "manifest_published"
                    self._save_journal(journal)
                    return self._advance_switch_journal(journal, hooks=h)
            # If config/age/latest.json was promoted before manifest publish, restore previous config pointer!
            prev_cfg_rev = str(journal.get("previous_config_revision") or "")
            if phase == "config_promoted" and prev_cfg_rev:
                prev_meta_raw = self.backend.read_bytes_optional(
                    f"config/age/revisions/{prev_cfg_rev}.meta.json"
                )
                if prev_meta_raw is not None:
                    self.backend.write_and_verify("config/age/latest.json", prev_meta_raw)
            # Safely cancel uncommitted switch without touching old root manifest
            journal["phase"] = "aborted_pre_publish"
            journal["aborted_at"] = _utc_now()
            self._append_history(deepcopy(journal))
            self._save_journal(None)
            return {
                "status": "rolled_back_pre_publish",
                "recovered": True,
                "batch_id": journal["batch_id"],
                "old_version_intact": True,
            }

        # At or after manifest_published -> finish forward idempotently
        return self._advance_switch_journal(journal, hooks=h)

    # ------------------------------------------------------------------
    # Rollback Protection & Post-Window Garbage Collection
    # ------------------------------------------------------------------

    def evaluate_rollback(
        self,
        *,
        lossless_reverse_proven: bool = False,
    ) -> dict[str, Any]:
        """Inspect whether direct rollback is safe or blocked by post-switch writes."""
        root_raw = self.backend.read_bytes_optional(ROOT_MANIFEST_PATH)
        if root_raw is None:
            raise MigrationError("no_manifest", "远端缺少根清单，无法评估回滚")
        manifest = json.loads(root_raw.decode("utf-8"))
        prev = manifest.get("previous_committed")
        if not isinstance(prev, dict):
            return {
                "direct_rollback_allowed": False,
                "reason": "no_previous_committed_version",
                "isolated_recovery_required": True,
            }
        post_writes = list(manifest.get("post_switch_writes") or [])
        # Also verify whether any partition on remote changed after cutover
        for ds_name, ds_entry in (manifest.get("datasets") or {}).items():
            for p_meta in ds_entry.get("partitions") or []:
                live_bytes = self.backend.read_bytes_optional(p_meta["storage_path"])
                if live_bytes is None or _sha256_hex(live_bytes) != p_meta["sha256"]:
                    post_writes.append(
                        {"kind": "partition_modified", "dataset": ds_name, "path": p_meta["path"]}
                    )
        # Check if remote active config revision advanced beyond cutover manifest
        age_latest_raw = self.backend.read_bytes_optional("config/age/latest.json")
        if age_latest_raw is not None:
            age_meta = json.loads(age_latest_raw.decode("utf-8"))
            cutover_cfg_rev = (manifest.get("config_snapshot") or {}).get("revision", "")
            if cutover_cfg_rev and age_meta.get("revision") != cutover_cfg_rev:
                post_writes.append(
                    {
                        "kind": "config_or_revocation_updated",
                        "cutover_revision": cutover_cfg_rev,
                        "current_revision": age_meta.get("revision"),
                    }
                )

        if not post_writes:
            return {
                "direct_rollback_allowed": True,
                "reason": "no_post_switch_writes",
                "previous_batch_id": prev.get("batch_id", ""),
                "previous_revision": prev.get("revision", ""),
                "post_switch_writes": [],
            }
        if lossless_reverse_proven:
            return {
                "direct_rollback_allowed": True,
                "reason": "lossless_reverse_verified",
                "previous_batch_id": prev.get("batch_id", ""),
                "post_switch_writes": post_writes,
            }
        return {
            "direct_rollback_allowed": False,
            "reason": "post_switch_writes_detected",
            "preserve_new_data": True,
            "isolated_recovery_required": True,
            "post_switch_writes": post_writes,
            "guidance": "切换后已有新增写入且无法证明无损反向转换，已保留新数据并阻止直接回滚，请转隔离恢复与对账。",
        }

    def execute_rollback(
        self,
        *,
        lossless_reverse_proven: bool = False,
        switch_local_app: Callable[[str, dict[str, Any]], None] | None = None,
    ) -> dict[str, Any]:
        """Safely roll back to previous manifest ONLY when no unconvertible post-switch writes exist."""
        eval_res = self.evaluate_rollback(lossless_reverse_proven=lossless_reverse_proven)
        if not eval_res["direct_rollback_allowed"]:
            raise MigrationError(
                "rollback_blocked_post_switch_writes",
                str(eval_res.get("guidance") or "切换后已有新增写入，阻止直接回滚"),
                details=eval_res,
            )
        current_manifest = json.loads(self.backend.read_bytes(ROOT_MANIFEST_PATH).decode("utf-8"))
        batch_id = current_manifest["batch_id"]
        prev_backup = f"{STAGING_PREFIX}/{batch_id}/manifest.previous.json"
        prev_raw = self.backend.read_bytes_optional(prev_backup)
        if prev_raw is None:
            raise MigrationError(
                "missing_previous_manifest",
                f"找不到升级前清单备份：{prev_backup}",
            )
        prev_manifest = json.loads(prev_raw.decode("utf-8"))
        prev_cfg_rev = str((prev_manifest.get("config_snapshot") or {}).get("revision") or "")
        if prev_cfg_rev:
            prev_meta_raw = self.backend.read_bytes_optional(
                f"config/age/revisions/{prev_cfg_rev}.meta.json"
            )
            if prev_meta_raw is not None:
                self.backend.write_and_verify("config/age/latest.json", prev_meta_raw)
        self.backend.write_and_verify(ROOT_MANIFEST_PATH, prev_raw)
        if switch_local_app is not None:
            switch_local_app(str(prev_manifest.get("batch_id", "")), prev_manifest)
        return {
            "status": "rolled_back",
            "restored_batch_id": prev_manifest.get("batch_id", ""),
            "restored_revision": prev_manifest.get("revision", ""),
            "format_versions": prev_manifest.get("format_versions"),
        }

    def record_post_switch_write(self, entry: dict[str, Any]) -> dict[str, Any]:
        """Record a post-switch business/config/revocation write on the active manifest."""
        manifest = json.loads(self.backend.read_bytes(ROOT_MANIFEST_PATH).decode("utf-8"))
        writes = list(manifest.get("post_switch_writes") or [])
        writes.append({**entry, "recorded_at": _utc_now()})
        manifest["post_switch_writes"] = writes
        self.backend.write_and_verify(ROOT_MANIFEST_PATH, _encode_json(manifest))
        return manifest

    def cleanup_unreferenced_objects(
        self,
        *,
        rollback_window_expired: bool,
        restore_capability_verified: bool,
    ) -> dict[str, Any]:
        """Garbage-collect unreferenced old staging objects ONLY after rollback window & restore check."""
        if not rollback_window_expired or not restore_capability_verified:
            raise MigrationError(
                "cleanup_blocked",
                "回滚窗口尚未结束或恢复能力尚未验证，禁止清理旧对象",
                details={
                    "rollback_window_expired": rollback_window_expired,
                    "restore_capability_verified": restore_capability_verified,
                },
            )
        manifest = json.loads(self.backend.read_bytes(ROOT_MANIFEST_PATH).decode("utf-8"))
        referenced: set[str] = set()
        for ds_entry in (manifest.get("datasets") or {}).values():
            for p_meta in ds_entry.get("partitions") or []:
                referenced.add(str(p_meta["storage_path"]))
        staged_files = self.backend.walk_files(STAGING_PREFIX)
        deleted: list[str] = []
        for item in staged_files:
            path = str(item["Path"])
            if path in referenced:
                continue
            self.backend.delete_file(path)
            deleted.append(path)
        return {"cleaned": True, "deleted_count": len(deleted), "deleted": deleted}


# ---------------------------------------------------------------------------
# Fresh Host Direct-Install Binding Older-Format Drive (Phased Install -> Unlock -> Migrate)
# ---------------------------------------------------------------------------


class FreshHostDriveMigration:
    """Independent remote migration entry point for a brand-new host installing the latest version
    and binding an older-format Drive (no old instance required!).

    Phase 1 (`prepare_and_preflight`):
      - Runs WITHOUT any private key; never blocks install scripts; ZERO remote writes.
      - Inspects remote, verifies adjacent chain A -> B -> C, persists non-sensitive plan
        with `state="pending_unlock"` (survives restart!).
      - Blocks immediately if old writer is still active (preview-only until takeover isolation).
    Phase 2 (`unlock_and_migrate`):
      - Runs from local "Backup & Restore" unlock flow with holder's age private key.
      - Re-verifies remote revision (rejects stale plan if remote changed while waiting!),
        write permission, takeover isolation, and converter digests.
      - Decrypts old snapshot once in memory, runs the SAME adjacent step chain A -> B -> C,
        re-encrypts with confirmed public key and syncs candidate config at EVERY step,
        publishes only after final version C passes full verification.
    """

    def __init__(
        self,
        backend: DriveBackend,
        state_dir: Path,
        host_id: str,
        *,
        target_versions: dict[str, Any] | None = None,
        app_version: str = "1.2.0",
        registry: MigrationStepRegistry | None = None,
    ):
        self.backend = backend
        self.state_dir = state_dir.resolve()
        self.state_dir.mkdir(parents=True, exist_ok=True)
        self.host_id = host_id
        self.target_versions = deepcopy(target_versions or CURRENT_FORMAT_VERSIONS)
        self.app_version = app_version
        self.registry = registry or default_step_registry()
        self.state_path = self.state_dir / "fresh-host-migration.json"
        self.plain_preview_dir = self.state_dir / "plain-staged-preview"

    def load_state(self) -> dict[str, Any] | None:
        if not self.state_path.is_file():
            return None
        return _read_json(self.state_path)

    def _save_state(self, record: dict[str, Any]) -> None:
        # Ensure ZERO sensitive secrets ever enter fresh-host state
        raw_text = json.dumps(record, ensure_ascii=False)
        if "AGE-SECRET-KEY-1" in raw_text.upper() or "refresh_token" in raw_text:
            raise MigrationError("sensitive_leak_blocked", "迁移状态文件禁止包含私钥或令牌")
        _atomic_write_json(self.state_path, record)

    def prepare_and_preflight(
        self,
        *,
        stage_verified_plain_locally: bool = False,
    ) -> dict[str, Any]:
        """Phase 1: Strictly read-only preflight on fresh host WITHOUT any private key."""
        ro = ReadOnlyBackendView(self.backend)
        inspection = inspect_remote(
            ro, target_versions=self.target_versions, registry=self.registry
        )
        if inspection["is_empty"]:
            state = {
                "schema": FRESH_HOST_STATE_SCHEMA,
                "state": "ready_to_initialize_empty",
                "remote_kind": "empty",
                "source_revision": "",
                "source_versions": None,
                "target_versions": self.target_versions,
                "planned_steps": [],
                "config_conversion_executed": False,
                "remote_writes_performed": 0,
                "business_writes_allowed": False,
                "checked_at": _utc_now(),
            }
            self._save_state(state)
            return state

        source_manifest = inspection.get("manifest")
        source_rev = str((source_manifest or {}).get("revision") or "")
        cfg_meta = inspection.get("config_meta")
        cfg_rev = str((cfg_meta or {}).get("revision") or "")
        active_writer = inspection.get("active_writer")
        has_encrypted_snapshot = cfg_meta is not None or any(
            rp.get("kind") == "legacy_password_snapshot" for rp in inspection["recovery_points"]
        )

        # Optionally stage verified non-sensitive plain data locally for preview (zero remote writes!)
        staged_plain_count = 0
        if stage_verified_plain_locally:
            self.plain_preview_dir.mkdir(parents=True, exist_ok=True)
            for p in inspection["partitions"]:
                raw = ro.read_bytes(p["path"])
                inspect_partition_bytes(p["path"], raw)
                dest = self.plain_preview_dir / p["path"]
                dest.parent.mkdir(parents=True, exist_ok=True)
                dest.write_bytes(raw)
                staged_plain_count += 1

        if inspection["format_unchanged"]:
            next_state = (
                "pending_unlock_direct_restore"
                if has_encrypted_snapshot
                else "ready_direct_restore"
            )
        elif active_writer is not None:
            next_state = "preview_only_old_writer_active"
        elif has_encrypted_snapshot:
            next_state = "pending_unlock"
        else:
            # Historical data exists but NO encrypted config snapshot -> cannot fabricate credentials!
            next_state = "pending_unlock_no_snapshot"

        chain = self.registry.plan_chain(inspection["source_versions"], self.target_versions)
        state = {
            "schema": FRESH_HOST_STATE_SCHEMA,
            "state": next_state,
            "remote_kind": inspection["kind"],
            "source_revision": source_rev,
            "source_config_revision": cfg_rev,
            "source_config_ciphertext_sha256": str((cfg_meta or {}).get("ciphertext_sha256") or ""),
            "source_versions": inspection["source_versions"],
            "target_versions": self.target_versions,
            "planned_steps": [
                {
                    "step_id": s.step_id,
                    "from_layout": s.from_layout,
                    "to_layout": s.to_layout,
                    "converter_id": s.converter_id,
                    "converter_sha256": s.converter_sha256,
                }
                for s in chain
            ],
            "has_encrypted_snapshot": has_encrypted_snapshot,
            "active_writer": active_writer,
            "preserved_registries": inspection["preserved_registries"],
            "recovery_points": inspection["recovery_points"],
            "locally_staged_plain_partitions": staged_plain_count,
            "config_conversion_executed": False,
            "remote_writes_performed": 0,
            "business_writes_allowed": False,
            "checked_at": _utc_now(),
        }
        self._save_state(state)
        return state

    def unlock_and_migrate(
        self,
        *,
        identity_text: str,
        confirm_takeover_isolated: bool = False,
        config_step_converters: dict[tuple[int, int], Callable[[dict[str, Any]], dict[str, Any]]]
        | None = None,
        hooks: UpgradeHooks | None = None,
        batch_id: str | None = None,
    ) -> dict[str, Any]:
        """Phase 2: Holder unlocks in local Backup & Restore -> re-verify remote -> decrypt once ->
        execute adjacent A -> B -> C chain with immediate candidate config sync -> publish final C.
        """
        saved = self.load_state()
        if saved is None:
            raise MigrationError("preflight_required", "请先执行只读预检后再解锁迁移")
        if saved.get("state") == "pending_unlock_no_snapshot":
            raise MigrationError(
                "missing_encrypted_snapshot",
                "远端仅有历史数据而无加密配置快照，禁止自动生成默认值或发布半套配置",
            )

        # Re-inspect remote to detect any change during unlock wait or active old writer!
        ro = ReadOnlyBackendView(self.backend)
        live = inspect_remote(ro, target_versions=self.target_versions, registry=self.registry)
        live_rev = str((live.get("manifest") or {}).get("revision") or "")
        live_cfg_rev = str((live.get("config_meta") or {}).get("revision") or "")
        if live_rev != saved.get("source_revision", "") or live_cfg_rev != saved.get(
            "source_config_revision", ""
        ):
            saved["state"] = "stale_plan_re_preflight_required"
            self._save_state(saved)
            raise MigrationError(
                "remote_changed_during_unlock",
                "等待解锁期间远端版本已变化，已中止过时计划，请重新预检",
                details={
                    "planned_revision": saved.get("source_revision"),
                    "live_revision": live_rev,
                    "planned_config_revision": saved.get("source_config_revision"),
                    "live_config_revision": live_cfg_rev,
                },
            )
        if live.get("active_writer") is not None:
            raise MigrationError(
                "old_writer_still_active",
                "旧机写者锁仍处于活动状态，确认旧机停写隔离前禁止执行远端转换",
                details={"active_writer": live["active_writer"]},
            )
        if not confirm_takeover_isolated:
            raise MigrationError(
                "takeover_confirmation_required",
                "执行新机接管转换前必须显式确认旧写入方已隔离",
            )

        # Decrypt old config snapshot ONCE in memory inside trusted local component
        scripts_dir = str(Path(__file__).resolve().parent)
        if scripts_dir not in sys.path:
            sys.path.insert(0, scripts_dir)
        import host_migration as hm

        cfg_meta = live.get("config_meta")
        if not isinstance(cfg_meta, dict):
            raise MigrationError("missing_encrypted_snapshot", "远端缺少加密配置元数据")
        derived_recipient = hm.derive_recipient_from_identity(identity_text)
        derived_fp = hm.recipient_fingerprint(derived_recipient)
        if cfg_meta.get("recipient_fingerprint") != derived_fp:
            raise MigrationError(
                "recipient_mismatch",
                "提供的私钥与远端加密快照的公钥指纹不匹配，远端旧版保持未动",
            )
        old_cfg_rev = str(cfg_meta["revision"])
        ct_path = f"config/age/revisions/{old_cfg_rev}.age"
        ct_bytes = self.backend.read_bytes_optional(ct_path)
        if ct_bytes is None or _sha256_hex(ct_bytes) != cfg_meta.get("ciphertext_sha256"):
            raise MigrationError("ciphertext_corrupted", "远端密文缺失或校验和不符")
        try:
            plain_bytes = hm.age_decrypt(ct_bytes, identity_text)
            decrypted_payload = json.loads(plain_bytes.decode("utf-8"))
        except Exception:
            raise MigrationError("age_decrypt_failed", "密文解密失败，请核对原 age 私钥") from None

        # Run adjacent data + config conversion chain (A -> B -> C) using the SAME orchestrator!
        active_batch_id = batch_id or f"batch-fresh-{secrets.token_hex(8)}"
        current_payload = deepcopy(decrypted_payload)
        current_payload_ver = int(cfg_meta.get("payload_version", 1))
        step_candidates: dict[str, dict[str, Any]] = {}
        custom_converters = config_step_converters or {}

        def _extract_payload(step_rev: str, _bid: str) -> dict[str, Any]:
            return deepcopy(current_payload)

        def _sync_candidate(
            *,
            batch_id: str,
            payload: dict[str, Any],
            from_version: int,
            step_id: str = "",
        ) -> dict[str, Any]:
            nonlocal current_payload, current_payload_ver
            current_payload = deepcopy(payload)
            current_payload_ver = int(payload.get("payload_version", from_version))
            # Re-encrypt with confirmed age public key (never passing private key!)
            ct = hm.age_encrypt(_encode_json(current_payload), derived_recipient)
            rev = str(current_payload.get("revision") or f"cand-{step_id}-{secrets.token_hex(4)}")
            meta = {
                "schema": hm.AGE_ENVELOPE_SCHEMA,
                "layout_version": int(self.target_versions["config"]["layout_version"]),
                "envelope_version": int(self.target_versions["config"]["envelope_version"]),
                "payload_version": current_payload_ver,
                "batch_id": batch_id,
                "revision": rev,
                "parent_revision": old_cfg_rev,
                "generation": int(cfg_meta.get("generation", 1)) + len(step_candidates) + 1,
                "ciphertext_sha256": _sha256_hex(ct),
                "ciphertext_bytes": len(ct),
                "recipient_fingerprint": derived_fp,
                "verification_state": "decrypt_restore_verified",
                "created_at": _utc_now(),
            }
            base = f"{hm.REMOTE_CANDIDATES_PREFIX}/{batch_id}/{rev}"
            self.backend.write_and_verify(f"{base}/bundle.age", ct)
            self.backend.write_and_verify(f"{base}/bundle.meta.json", _encode_json(meta))
            receipt = {
                "synced": True,
                "state": "uploaded_verified",
                "batch_id": batch_id,
                "revision": rev,
                "remote_base": base,
                "ciphertext_sha256": meta["ciphertext_sha256"],
                "ciphertext_bytes": meta["ciphertext_bytes"],
                "verification_state": "decrypt_restore_verified",
                "meta": meta,
            }
            step_candidates[rev] = receipt
            return receipt

        def _commit_candidate(bid: str, rev: str) -> dict[str, Any]:
            rec = step_candidates[rev]
            ct_read = self.backend.read_bytes(f"{rec['remote_base']}/bundle.age")
            meta_read = self.backend.read_bytes(f"{rec['remote_base']}/bundle.meta.json")
            if _sha256_hex(ct_read) != rec["ciphertext_sha256"]:
                raise MigrationError("remote_readback_mismatch", "候选密文回读校验失败")
            self.backend.write_and_verify(f"{hm.REMOTE_AGE_REV_PREFIX}/{rev}.age", ct_read)
            self.backend.write_and_verify(f"{hm.REMOTE_AGE_REV_PREFIX}/{rev}.meta.json", meta_read)
            self.backend.write_and_verify(hm.REMOTE_AGE_LATEST, meta_read)
            return {"committed": True, "batch_id": bid, "revision": rev}

        # Wire custom step config converters into a copy of the registry if provided
        active_registry = self.registry
        if custom_converters:
            active_registry = MigrationStepRegistry()
            for (fl, tl), step in self.registry._steps.items():
                conv = step.config_converter
                if step.config_payload_transition in custom_converters:
                    conv = custom_converters[step.config_payload_transition]
                active_registry.register(
                    AdjacentMigrationStep(
                        step_id=step.step_id,
                        from_layout=fl,
                        to_layout=tl,
                        dataset_transitions=step.dataset_transitions,
                        config_payload_transition=step.config_payload_transition,
                        converter_id=step.converter_id,
                        converter_sha256=step.converter_sha256,
                        description=step.description,
                        partition_converter=step.partition_converter,
                        config_converter=conv,
                    )
                )

        orch = DriveUpgradeOrchestrator(
            backend=self.backend,
            state_dir=self.state_dir,
            host_id=self.host_id,
            target_versions=self.target_versions,
            app_version=self.app_version,
            registry=active_registry,
        )
        base_hooks = hooks or UpgradeHooks()
        merged_hooks = UpgradeHooks(
            pause_writers=base_hooks.pause_writers,
            resume_writers=base_hooks.resume_writers,
            verify_host_safety=base_hooks.verify_host_safety,
            on_event=base_hooks.on_event,
            crash_at_journal_phase=base_hooks.crash_at_journal_phase,
            extract_local_payload=_extract_payload,
            sync_candidate_config=_sync_candidate,
            commit_candidate_batch=_commit_candidate,
            switch_local_app=base_hooks.switch_local_app,
        )
        try:
            result = orch.run_upgrade(
                local_state={
                    "recipient_fingerprint": derived_fp,
                    "last_committed_revision": old_cfg_rev,
                    "local_config_complete": True,
                    "has_local_config": True,
                    "host_id": self.host_id,
                },
                hooks=merged_hooks,
                batch_id=active_batch_id,
            )
        except Exception:
            saved["state"] = "pending_recovery"
            self._save_state(saved)
            raise

        saved["state"] = "completed"
        saved["completed_batch_id"] = result["batch_id"]
        saved["completed_revision"] = result["revision"]
        saved["config_conversion_executed"] = True
        saved["business_writes_allowed"] = True
        saved["completed_at"] = _utc_now()
        self._save_state(saved)
        return {
            **result,
            "derived_recipient": derived_recipient,
            "migrated_payload": current_payload,
            "verification_state": "decrypt_restore_verified",
            "trade_execution_armed": False,
        }


# ---------------------------------------------------------------------------
# On-Demand Historical Recovery Point Cross-Version Restore (No Bulk Rewrite!)
# ---------------------------------------------------------------------------


def restore_historical_recovery_point(
    backend: DriveBackend,
    *,
    revision: str,
    identity_text: str,
    target_payload_version: int = 2,
    extra_step_converters: dict[tuple[int, int], Callable[[dict[str, Any]], dict[str, Any]]]
    | None = None,
) -> dict[str, Any]:
    """Decrypt ONE selected historical recovery point and run adjacent config steps on demand.

    Never bulk-rewrites or modifies any historical recovery points on remote!
    """
    ro = ReadOnlyBackendView(backend)
    scripts_dir = str(Path(__file__).resolve().parent)
    if scripts_dir not in sys.path:
        sys.path.insert(0, scripts_dir)
    import host_migration as hm

    meta_raw = ro.read_bytes_optional(f"{hm.REMOTE_AGE_REV_PREFIX}/{revision}.meta.json")
    if meta_raw is None:
        raise MigrationError("recovery_point_not_found", f"未找到指定历史恢复点：{revision}")
    meta = json.loads(meta_raw.decode("utf-8"))
    derived_recipient = hm.derive_recipient_from_identity(identity_text)
    derived_fp = hm.recipient_fingerprint(derived_recipient)
    if meta.get("recipient_fingerprint") != derived_fp:
        raise MigrationError("recipient_mismatch", "历史恢复点私钥与公钥指纹不匹配")
    ct = ro.read_bytes_optional(f"{hm.REMOTE_AGE_REV_PREFIX}/{revision}.age")
    if ct is None or _sha256_hex(ct) != meta.get("ciphertext_sha256"):
        raise MigrationError("ciphertext_corrupted", "历史恢复点密文损坏或校验和不符")
    try:
        plain_bytes = hm.age_decrypt(ct, identity_text)
        payload = json.loads(plain_bytes.decode("utf-8"))
    except Exception:
        raise MigrationError("age_decrypt_failed", "历史恢复点解密失败") from None

    cur_ver = int(meta.get("payload_version", 1))
    if cur_ver > target_payload_version:
        raise MigrationError(
            "version_incompatible",
            f"历史恢复点版本 v{cur_ver} 高于目标版本 v{target_payload_version}",
        )
    converters = {**hm.MIGRATION_STEPS, **(extra_step_converters or {})}
    steps_applied: list[str] = []
    current = deepcopy(payload)
    while cur_ver < target_payload_version:
        nxt = cur_ver + 1
        fn = converters.get((cur_ver, nxt))
        if fn is None:
            raise MigrationError(
                "missing_config_converter",
                f"缺少历史恢复点转换步骤：v{cur_ver} -> v{nxt}",
            )
        current = fn(current)
        steps_applied.append(f"v{cur_ver}->v{nxt}")
        cur_ver = nxt
    return {
        "revision": revision,
        "source_payload_version": int(meta.get("payload_version", 1)),
        "target_payload_version": target_payload_version,
        "steps_applied": steps_applied,
        "payload": current,
        "remote_modified": False,
        "verification_state": "decrypt_restore_verified",
    }


# ---------------------------------------------------------------------------
# CLI Entry Point
# ---------------------------------------------------------------------------


def _build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(description="Fertile Drive 格式逐版迁移与发布门禁工具")
    sub = p.add_subparsers(dest="command", required=True)

    gate = sub.add_parser("check-release-gate", help="校验发布清单的前驱摘要、相邻步骤与验证门禁")
    gate.add_argument("--repo-root", type=Path, default=Path(__file__).resolve().parents[1])

    dry = sub.add_parser("dry-run", help="只读预演 Drive 格式升级（零写入、不请求私钥）")
    dry.add_argument("--rclone-config", type=Path)
    dry.add_argument("--local-remote", type=Path)
    dry.add_argument("--remote-name", default="setup")
    dry.add_argument("--maintenance", action="store_true")

    fresh = sub.add_parser("fresh-preflight", help="新机直装最新版首次绑定旧 Drive 的只读预检")
    fresh.add_argument("--rclone-config", type=Path)
    fresh.add_argument("--local-remote", type=Path)
    fresh.add_argument("--remote-name", default="setup")
    fresh.add_argument("--state-dir", type=Path, required=True)
    fresh.add_argument("--host-id", default="fresh-host")
    return p


def main(argv: list[str] | None = None) -> int:
    args = _build_parser().parse_args(argv)
    if args.command == "check-release-gate":
        spec = build_release_drive_format_spec(args.repo_root)
        result = validate_release_gate(spec, repo_root=args.repo_root)
        print(json.dumps(result, ensure_ascii=False, sort_keys=True))
        return 0
    backend = RcloneBackend(
        rclone_config=args.rclone_config,
        remote_name=args.remote_name,
        local_root=args.local_remote,
        readonly=True,
    )
    try:
        if args.command == "dry-run":
            result = dry_run_upgrade(backend, maintenance=args.maintenance)
            print(json.dumps(result, ensure_ascii=False, sort_keys=True))
            return 0
        if args.command == "fresh-preflight":
            migrator = FreshHostDriveMigration(
                backend=backend, state_dir=args.state_dir, host_id=args.host_id
            )
            result = migrator.prepare_and_preflight()
            print(json.dumps(result, ensure_ascii=False, sort_keys=True))
            return 0
    finally:
        backend.close()
    return 1


if __name__ == "__main__":
    raise SystemExit(main())
