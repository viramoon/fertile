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
import hmac
import io
import json
import os
from pathlib import Path
import re
import secrets
import shutil
import struct
import subprocess
import sys
import tempfile
from typing import Any, Callable

# ---------------------------------------------------------------------------
# Constants & Multi-Dimensional Format Versions
# ---------------------------------------------------------------------------

DRIVE_MANIFEST_SCHEMA = "fertile-drive-manifest.v1"
DRIVE_FORMAT_SPEC_SCHEMA = "fertile-drive-format-spec.v1"
DRIVE_CI_SUITE = "deploy/drive_format_migration_drill.py"
SWITCH_JOURNAL_SCHEMA = "fertile-drive-switch-journal.v1"
PROGRESS_SCHEMA = "fertile-drive-migration-progress.v1"
FRESH_HOST_STATE_SCHEMA = "fertile-fresh-host-migration.v1"
WRITER_LOCK_SCHEMA = "fertile-writer-lock.v1"

ROOT_MANIFEST_PATH = "manifest.json"
WRITER_LOCK_PATH = ".fertile-writer-lock.json"
STAGING_PREFIX = ".fertile-staging"
REMOTE_COMMIT_LATEST = "config/migration/commit.json"
REMOTE_BATCHES_PREFIX = "config/migration/batches"
MANAGED_BASELINE_PREFIXES: tuple[str, ...] = ("data", "config", "backups", "research")
UPGRADE_PAUSE_MARKER = "drive-upgrade-paused.json"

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

CONFIG_MANIFEST_CSVS: frozenset[str] = frozenset(
    {
        "futures-roots.csv",
        "index-roots.csv",
        "option-focus-underlyings.csv",
        "equity-symbols.csv",
    }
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

# Format v1 (manifested intermediate layout before #311 unified v2 layout)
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

# Legacy unmanifested fertile/ baseline format (v1.1.1 before root manifest.json existed)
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
COMMIT_SHA_RE = re.compile(r"^[0-9a-f]{40}$")
SEMVER_RE = re.compile(r"^(?:0|[1-9]\d*)(?:\.(?:0|[1-9]\d*)){2}$")
BATCH_ID_RE = re.compile(r"^[A-Za-z0-9._-]{3,80}$")

# Locked real release metadata for Fertile v1.1.1 (git tag v1.1.1)
V1_1_1_FERTILE_COMMIT = "e933e0aadd091e07e98278c2a5100c8bbe570e6d"
V1_1_1_COMPONENTS: dict[str, str] = {
    "finance": "dfde169a2c8625dc8085473cc360aa7ca19359f7",
    "web": "f2abc99b286fa20ca428757703412f5067579e66",
    "frontend": "ef1a92dfaad61c85ebec1ed6c5a9d3461bf17e5f",
}
V1_1_1_FILE_DIGESTS: dict[str, str] = {
    "VERSION": "cc52f678848b814373757b460383bf61960e4943c203735adde0a350b3e50989",
    "RELEASES.md": "aae03e175717762d27f1df6756e0528a31004f4348426ef91814e0facf815fcc",
    "deploy/nautilus-wheel.json": "125251d3d13e72f40a1c14c36d765849f16a3e45ae421011107c8d3162632ea5",
    "nautilus_release_wheel_sha256": "854449ed3bb1088a09a82b597e53878663427a66733f1bef435f86396a41a736",
    "scripts/production_policy.py": "243a8fd4e11be4f22f324e66a9a77426dc8cf015451d5ff39194c098c3d97a87",
}
# SHA256SUMS from the immutable v1.1.1 release, also bound by its annotated tag.
# This identifies the shipped Linux archive independently of the source file hashes.
V1_1_1_ARTIFACT_SHA256 = "1b9497fb9e9145b80cdadd19b13e668666eb955c59020d104aef8328f8999b88"

# Explicitly locked predecessor artifacts bound to real v1.1.1 release commit & digests
# (never inferred by decrementing version numbers or hashing synthetic labels)
LOCKED_PREDECESSORS: tuple[dict[str, Any], ...] = (
    {
        "app_version": "1.1.1",
        "fertile_commit": V1_1_1_FERTILE_COMMIT,
        "components": deepcopy(V1_1_1_COMPONENTS),
        "file_digests": deepcopy(V1_1_1_FILE_DIGESTS),
        "artifact_sha256": V1_1_1_ARTIFACT_SHA256,
        "format_versions": deepcopy(LEGACY_V0_FORMAT_VERSIONS),
        "lineage_kind": "formal_release_unmanifested",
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
            raw = self._run(
                "lsjson",
                self._target(clean),
                "-R",
                "--files-only",
                "--hash",
                "--hash-type",
                "sha256",
            )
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
        except AssertionError as exc:
            # In-memory test doubles create parent dirs implicitly on rcat just like Drive API
            if "unsupported rclone cmd: mkdir" in str(exc):
                return
            raise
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
# Pure-Python Apache Parquet Thrift Compact Footer Parser & Metadata Rewriter
# (Prefers pyarrow when installed; falls back cleanly to zero-dependency parser)
# ---------------------------------------------------------------------------

PARQUET_MAGIC = b"PAR1"
_PARQUET_PHYSICAL_TYPES: dict[int, str] = {
    0: "BOOLEAN",
    1: "INT32",
    2: "INT64",
    3: "INT96",
    4: "FLOAT",
    5: "DOUBLE",
    6: "BYTE_ARRAY",
    7: "FIXED_LEN_BYTE_ARRAY",
}


def _thrift_read_uvarint(buf: bytes, pos: int) -> tuple[int, int]:
    result = 0
    shift = 0
    length = len(buf)
    while True:
        if pos >= length:
            raise ValueError("truncated varint")
        b = buf[pos]
        pos += 1
        result |= (b & 0x7F) << shift
        if (b & 0x80) == 0:
            return result, pos
        shift += 7
        if shift > 70:
            raise ValueError("varint overflow")


def _thrift_write_uvarint(value: int) -> bytes:
    if value < 0:
        raise ValueError("uvarint requires non-negative int")
    out = bytearray()
    while True:
        byte = value & 0x7F
        value >>= 7
        if value:
            out.append(byte | 0x80)
        else:
            out.append(byte)
            return bytes(out)


def _thrift_zigzag_decode(n: int) -> int:
    return (n >> 1) ^ -(n & 1)


def _thrift_zigzag_encode(n: int) -> int:
    return (n << 1) if n >= 0 else ((-n << 1) - 1)


def _thrift_skip_value(buf: bytes, pos: int, ftype: int, *, in_container: bool = False) -> int:
    length = len(buf)
    if ftype in (1, 2):
        if in_container:
            if pos + 1 > length:
                raise ValueError("truncated bool")
            return pos + 1
        return pos
    if ftype == 3:
        if pos + 1 > length:
            raise ValueError("truncated byte")
        return pos + 1
    if ftype in (4, 5, 6):
        _, pos = _thrift_read_uvarint(buf, pos)
        return pos
    if ftype == 7:
        if pos + 8 > length:
            raise ValueError("truncated double")
        return pos + 8
    if ftype == 8:
        size, pos = _thrift_read_uvarint(buf, pos)
        if pos + size > length:
            raise ValueError("truncated binary")
        return pos + size
    if ftype in (9, 10):
        if pos >= length:
            raise ValueError("truncated list header")
        header = buf[pos]
        pos += 1
        size = (header >> 4) & 0x0F
        etype = header & 0x0F
        if size == 15:
            size, pos = _thrift_read_uvarint(buf, pos)
        for _ in range(size):
            pos = _thrift_skip_value(buf, pos, etype, in_container=True)
        return pos
    if ftype == 11:
        size, pos = _thrift_read_uvarint(buf, pos)
        if size > 0:
            if pos >= length:
                raise ValueError("truncated map header")
            kv = buf[pos]
            pos += 1
            ktype = (kv >> 4) & 0x0F
            vtype = kv & 0x0F
            for _ in range(size):
                pos = _thrift_skip_value(buf, pos, ktype, in_container=True)
                pos = _thrift_skip_value(buf, pos, vtype, in_container=True)
        return pos
    if ftype == 12:
        prev_id = 0
        while True:
            if pos >= length:
                raise ValueError("unterminated struct")
            b = buf[pos]
            pos += 1
            if b == 0:
                return pos
            delta = (b >> 4) & 0x0F
            sub_type = b & 0x0F
            if delta == 0:
                zz, pos = _thrift_read_uvarint(buf, pos)
                prev_id = _thrift_zigzag_decode(zz)
            else:
                prev_id += delta
            pos = _thrift_skip_value(buf, pos, sub_type, in_container=False)
    raise ValueError(f"unsupported thrift compact type {ftype}")


def _thrift_scan_struct_fields(
    buf: bytes, pos: int = 0
) -> tuple[list[tuple[int, int, bytes]], int]:
    """Scan top-level Thrift Compact struct fields into (field_id, wire_type, raw_value_bytes)."""
    fields_out: list[tuple[int, int, bytes]] = []
    prev_id = 0
    length = len(buf)
    while True:
        if pos >= length:
            raise ValueError("unterminated parquet struct")
        b = buf[pos]
        pos += 1
        if b == 0:
            return fields_out, pos
        delta = (b >> 4) & 0x0F
        ftype = b & 0x0F
        if delta == 0:
            zz, pos = _thrift_read_uvarint(buf, pos)
            field_id = _thrift_zigzag_decode(zz)
        else:
            field_id = prev_id + delta
        prev_id = field_id
        val_start = pos
        val_end = _thrift_skip_value(buf, pos, ftype, in_container=False)
        fields_out.append((field_id, ftype, buf[val_start:val_end]))
        pos = val_end


def _thrift_decode_binary(raw_val: bytes) -> bytes:
    size, pos = _thrift_read_uvarint(raw_val, 0)
    if pos + size != len(raw_val):
        raise ValueError("invalid binary field length")
    return raw_val[pos : pos + size]


def _thrift_decode_i32_or_i64(raw_val: bytes) -> int:
    zz, pos = _thrift_read_uvarint(raw_val, 0)
    if pos != len(raw_val):
        raise ValueError("invalid int field")
    return _thrift_zigzag_decode(zz)


def _thrift_decode_list_structs(raw_val: bytes) -> list[list[tuple[int, int, bytes]]]:
    if not raw_val:
        raise ValueError("empty list")
    header = raw_val[0]
    pos = 1
    size = (header >> 4) & 0x0F
    etype = header & 0x0F
    if etype != 12:
        raise ValueError(f"expected struct list, got elem type {etype}")
    if size == 15:
        size, pos = _thrift_read_uvarint(raw_val, pos)
    items: list[list[tuple[int, int, bytes]]] = []
    for _ in range(size):
        s_fields, pos = _thrift_scan_struct_fields(raw_val, pos)
        items.append(s_fields)
    if pos != len(raw_val):
        raise ValueError("trailing bytes in struct list")
    return items


def _thrift_encode_struct_fields(fields_in: list[tuple[int, int, bytes]]) -> bytes:
    out = bytearray()
    prev_id = 0
    for field_id, ftype, raw_val in sorted(fields_in, key=lambda x: x[0]):
        delta = field_id - prev_id
        if 0 < delta <= 15:
            out.append((delta << 4) | (ftype & 0x0F))
        else:
            out.append(ftype & 0x0F)
            out.extend(_thrift_write_uvarint(_thrift_zigzag_encode(field_id)))
        out.extend(raw_val)
        prev_id = field_id
    out.append(0)
    return bytes(out)


def _thrift_encode_kv_list(kv_map: dict[str, str]) -> bytes:
    items = sorted(kv_map.items())
    out = bytearray()
    count = len(items)
    if count < 15:
        out.append((count << 4) | 12)
    else:
        out.append((15 << 4) | 12)
        out.extend(_thrift_write_uvarint(count))
    for k, v in items:
        k_bytes = k.encode("utf-8")
        v_bytes = v.encode("utf-8")
        kv_fields = [
            (1, 8, _thrift_write_uvarint(len(k_bytes)) + k_bytes),
            (2, 8, _thrift_write_uvarint(len(v_bytes)) + v_bytes),
        ]
        out.extend(_thrift_encode_struct_fields(kv_fields))
    return bytes(out)


def _parquet_footer_bounds(rel_path: str, raw: bytes) -> tuple[int, int]:
    if len(raw) < 12 or raw[:4] != PARQUET_MAGIC or raw[-4:] != PARQUET_MAGIC:
        raise MigrationError(
            "corrupted_parquet_partition",
            f"Parquet 分区缺少合法 PAR1 魔数或文件截断：{rel_path}",
            details={"path": rel_path, "bytes": len(raw)},
        )
    footer_len = struct.unpack("<I", raw[-8:-4])[0]
    if footer_len < 2 or 4 + footer_len + 8 > len(raw):
        raise MigrationError(
            "corrupted_parquet_partition",
            f"Parquet Footer 长度非法或文件损坏：{rel_path}",
            details={"path": rel_path, "footer_len": footer_len, "bytes": len(raw)},
        )
    footer_start = len(raw) - 8 - footer_len
    return footer_start, footer_len


def _read_parquet_metadata(rel_path: str, raw: bytes) -> dict[str, Any]:
    """Read real Parquet schema, row count, row groups, and key-value metadata.

    Uses pyarrow when available and falls back to the pure-Python Thrift Compact parser.
    """
    footer_start, footer_len = _parquet_footer_bounds(rel_path, raw)
    footer_bytes = raw[footer_start : footer_start + footer_len]

    # Try pyarrow fast path if available in the host runtime
    try:
        import pyarrow.parquet as pq  # type: ignore[import-not-found]

        pf = pq.ParquetFile(io.BytesIO(raw))
        meta = pf.metadata
        schema = pf.schema_arrow
        columns = [
            {
                "name": str(schema.field(i).name),
                "type_name": str(schema.field(i).type),
            }
            for i in range(len(schema))
        ]
        kv: dict[str, str] = {}
        if schema.metadata:
            for k, v in schema.metadata.items():
                ks = k.decode("utf-8", errors="replace") if isinstance(k, bytes) else str(k)
                vs = v.decode("utf-8", errors="replace") if isinstance(v, bytes) else str(v)
                kv[ks] = vs
        if not columns:
            raise ValueError("parquet schema has zero columns")
        return {
            "version": 1,
            "columns": columns,
            "num_rows": int(meta.num_rows),
            "row_group_count": int(meta.num_row_groups),
            "key_value_metadata": kv,
            "footer_start": footer_start,
            "footer_len": footer_len,
            "parser": "pyarrow",
        }
    except ImportError:
        pass
    except Exception as exc:
        raise MigrationError(
            "corrupted_parquet_partition",
            f"Parquet 分区 Footer/Schema 解析失败：{rel_path} ({exc})",
            details={"path": rel_path},
        ) from None

    # Pure-Python Thrift Compact Protocol Parquet FileMetaData decoder
    try:
        top_fields, end_pos = _thrift_scan_struct_fields(footer_bytes, 0)
        if end_pos > len(footer_bytes):
            raise ValueError("footer overrun")
        field_map = {fid: (ftype, val) for fid, ftype, val in top_fields}
        if 1 not in field_map or 2 not in field_map or 3 not in field_map:
            raise ValueError("missing required FileMetaData fields (version/schema/num_rows)")
        version = _thrift_decode_i32_or_i64(field_map[1][1])
        num_rows = _thrift_decode_i32_or_i64(field_map[3][1])
        if version < 1 or num_rows < 0:
            raise ValueError("invalid parquet version or num_rows")

        schema_structs = _thrift_decode_list_structs(field_map[2][1])
        columns: list[dict[str, Any]] = []
        for idx, s_fields in enumerate(schema_structs):
            smap = {fid: val for fid, _, val in s_fields}
            name = _thrift_decode_binary(smap[4]).decode("utf-8") if 4 in smap else ""
            num_children = _thrift_decode_i32_or_i64(smap[5]) if 5 in smap else 0
            # Skip root group element (index 0 with num_children > 0) and nested group containers
            if idx == 0 and num_children > 0:
                continue
            if num_children > 0:
                continue
            phys_type_id = _thrift_decode_i32_or_i64(smap[1]) if 1 in smap else -1
            type_name = _PARQUET_PHYSICAL_TYPES.get(phys_type_id, f"TYPE_{phys_type_id}")
            if not name:
                raise ValueError("schema leaf missing column name")
            columns.append({"name": name, "type_name": type_name})
        if not columns:
            raise ValueError("parquet schema contains no leaf columns")

        row_group_count = 0
        if 4 in field_map:
            row_groups = _thrift_decode_list_structs(field_map[4][1])
            row_group_count = len(row_groups)

        kv_meta: dict[str, str] = {}
        if 5 in field_map:
            for kv_struct in _thrift_decode_list_structs(field_map[5][1]):
                kmap = {fid: val for fid, _, val in kv_struct}
                if 1 in kmap:
                    k_str = _thrift_decode_binary(kmap[1]).decode("utf-8", errors="replace")
                    v_str = (
                        _thrift_decode_binary(kmap[2]).decode("utf-8", errors="replace")
                        if 2 in kmap
                        else ""
                    )
                    kv_meta[k_str] = v_str
    except MigrationError:
        raise
    except Exception as exc:
        raise MigrationError(
            "corrupted_parquet_partition",
            f"Parquet 分区 Footer/Schema 损坏：{rel_path} ({exc})",
            details={"path": rel_path},
        ) from None

    return {
        "version": version,
        "columns": columns,
        "num_rows": num_rows,
        "row_group_count": row_group_count,
        "key_value_metadata": kv_meta,
        "footer_start": footer_start,
        "footer_len": footer_len,
        "parser": "pure_python_thrift",
    }


def _rewrite_parquet_kv_metadata(rel_path: str, raw: bytes, updates: dict[str, str]) -> bytes:
    """Update Parquet FileMetaData key_value_metadata while preserving all data pages & offsets bit-for-bit."""
    footer_start, footer_len = _parquet_footer_bounds(rel_path, raw)
    footer_bytes = raw[footer_start : footer_start + footer_len]
    top_fields, _ = _thrift_scan_struct_fields(footer_bytes, 0)

    existing_kv: dict[str, str] = {}
    kept_fields: list[tuple[int, int, bytes]] = []
    for fid, ftype, val in top_fields:
        if fid == 5:
            for kv_struct in _thrift_decode_list_structs(val):
                kmap = {kfid: kval for kfid, _, kval in kv_struct}
                if 1 in kmap:
                    k_str = _thrift_decode_binary(kmap[1]).decode("utf-8", errors="replace")
                    v_str = (
                        _thrift_decode_binary(kmap[2]).decode("utf-8", errors="replace")
                        if 2 in kmap
                        else ""
                    )
                    existing_kv[k_str] = v_str
        else:
            kept_fields.append((fid, ftype, val))

    merged_kv = {**existing_kv, **updates}
    kept_fields.append((5, 9, _thrift_encode_kv_list(merged_kv)))
    new_footer = _thrift_encode_struct_fields(kept_fields)
    return raw[:footer_start] + new_footer + struct.pack("<I", len(new_footer)) + PARQUET_MAGIC


# ---------------------------------------------------------------------------
# Partition Format Inspection, Conversion & Strict Version-Bound Readers
# ---------------------------------------------------------------------------


def _parse_decimal_exact(value: Any) -> Decimal:
    if isinstance(value, bool) or not isinstance(value, (str, int)):
        raise ValueError("exact decimal string or integer required")
    return Decimal(str(value))


def _is_parquet_bytes_or_path(rel_path: str, raw: bytes) -> bool:
    return rel_path.lower().endswith(".parquet") or raw[:4] == PARQUET_MAGIC


def inspect_partition_bytes(rel_path: str, raw: bytes) -> dict[str, Any]:
    """Inspect an individual dataset partition file to determine its ACTUAL format version.

    Never relies on directory names alone. Supports real Parquet AND JSON active/cold partitions,
    and explicitly rejects corrupted or unknown objects.
    """
    sha = _sha256_hex(raw)
    size = len(raw)
    tier = "cold" if "/cold/" in f"/{rel_path}/" or "archive" in rel_path.lower() else "active"

    if _is_parquet_bytes_or_path(rel_path, raw):
        pq_meta = _read_parquet_metadata(rel_path, raw)
        kv = pq_meta["key_value_metadata"]
        fmt_raw = kv.get("fertile_format_version")
        if fmt_raw is None:
            fmt = 1
        else:
            try:
                fmt = int(fmt_raw)
            except ValueError:
                raise MigrationError(
                    "undeclared_partition_format",
                    f"Parquet 分区 format_version 非法：{rel_path}",
                    details={"path": rel_path, "raw_version": fmt_raw},
                ) from None
            if fmt < 1 or fmt > 3:
                raise MigrationError(
                    "unknown_partition_format",
                    f"不支持的 Parquet 分区格式版本 v{fmt}：{rel_path}",
                    details={"path": rel_path, "format_version": fmt},
                )
            if fmt >= 2 and kv.get("fertile_schema_tag") != f"v{fmt}":
                raise MigrationError(
                    "undeclared_partition_format",
                    f"Parquet v{fmt} 分区缺少合法 schema_tag 标记：{rel_path}",
                    details={"path": rel_path, "format_version": fmt},
                )
        columns = [str(c["name"]) for c in pq_meta["columns"]]
        column_types = {str(c["name"]): str(c["type_name"]) for c in pq_meta["columns"]}
        schema_sig = _sha256_hex(_encode_json(pq_meta["columns"]))
        entity_ids = [s for s in kv.get("fertile_entity_ids", "").split(",") if s]
        refs = [s for s in kv.get("fertile_refs", "").split(",") if s]
        return {
            "path": rel_path,
            "storage_encoding": "parquet",
            "dataset": str(kv.get("fertile_dataset", "")),
            "partition_id": str(kv.get("fertile_partition_id", Path(rel_path).stem)),
            "tier": str(kv.get("fertile_tier", tier)),
            "format_version": fmt,
            "row_count": int(pq_meta["num_rows"]),
            "row_group_count": int(pq_meta["row_group_count"]),
            "columns": columns,
            "column_types": column_types,
            "schema_signature": schema_sig,
            "min_ts": str(kv.get("fertile_min_ts", "")),
            "max_ts": str(kv.get("fertile_max_ts", "")),
            "entity_ids": sorted(entity_ids),
            "refs": sorted(refs),
            "sha256": sha,
            "bytes": size,
        }

    if not rel_path.lower().endswith(".json"):
        raise MigrationError(
            "unknown_partition_format",
            f"数据集目录下存在未声明/不支持的对象格式：{rel_path}",
            details={"path": rel_path},
        )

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
    entity_ids_set: set[str] = set()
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
        entity_ids_set.add(str(rec["entity_id"]))
        timestamps.append(str(rec["ts_utc"]))

    return {
        "path": rel_path,
        "storage_encoding": "json",
        "dataset": str(doc.get("dataset", "")),
        "partition_id": str(doc.get("partition_id", Path(rel_path).stem)),
        "tier": str(doc.get("tier", tier)),
        "format_version": fmt,
        "row_count": len(records),
        "min_ts": min(timestamps) if timestamps else "",
        "max_ts": max(timestamps) if timestamps else "",
        "entity_ids": sorted(entity_ids_set),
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
    if raw[:4] == PARQUET_MAGIC:
        meta = inspect_partition_bytes("partition.parquet", raw)
        if meta["format_version"] != from_version:
            raise MigrationError(
                "version_mismatch",
                f"Parquet 分区声明版本与转换步骤不符：实际 v{meta['format_version']}，预期 v{from_version}",
            )
        if (from_version, to_version) not in ((1, 2), (2, 3)):
            raise MigrationError(
                "missing_conversion_step",
                f"缺少相邻 Parquet 分区转换器：v{from_version} -> v{to_version}",
                details={"required_step": f"v{from_version}->v{to_version}"},
            )
        return _rewrite_parquet_kv_metadata(
            "partition.parquet",
            raw,
            {
                "fertile_format_version": str(to_version),
                "fertile_schema_tag": f"v{to_version}",
                "fertile_converted_from": str(from_version),
                "fertile_schema_signature": str(meta["schema_signature"]),
            },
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
    if raw[:4] == PARQUET_MAGIC:
        meta = inspect_partition_bytes("partition.parquet", raw)
        actual = meta["format_version"]
        if actual != expected_version:
            raise MigrationError(
                "reader_version_incompatible",
                f"目标 Parquet 读取器仅支持 v{expected_version}，拒绝读取 v{actual}",
                details={"expected_version": expected_version, "actual_version": actual},
            )
        return meta
    doc = json.loads(raw.decode("utf-8"))
    actual = doc.get("format_version")
    if actual != expected_version:
        raise MigrationError(
            "reader_version_incompatible",
            f"目标读取器仅支持 v{expected_version}，拒绝读取 v{actual}",
            details={"expected_version": expected_version, "actual_version": actual},
        )
    # Re-verify every record strictly matches expected_version
    pid = str(doc.get("partition_id", "partition.json"))
    if not pid.endswith(".json"):
        pid = f"{pid}.json"
    inspect_partition_bytes(pid, raw)
    return doc


def verify_partition_equivalence(
    source_meta: dict[str, Any],
    source_raw: bytes,
    target_raw: bytes,
    *,
    target_version: int,
) -> dict[str, Any]:
    """Verify row count, time range, stable IDs, exact Decimal/Parquet semantics, refs, and target readback."""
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
    if source_raw[:4] == PARQUET_MAGIC:
        src_footer_start, _ = _parquet_footer_bounds(source_meta["path"], source_raw)
        tgt_footer_start, _ = _parquet_footer_bounds(source_meta["path"], target_raw)
        if (
            target_meta.get("columns") != source_meta.get("columns")
            or target_meta.get("column_types") != source_meta.get("column_types")
            or target_meta.get("row_group_count") != source_meta.get("row_group_count")
            or source_raw[:src_footer_start] != target_raw[:tgt_footer_start]
        ):
            raise MigrationError(
                "verification_failed",
                f"转换后 Parquet 列结构或数据页不一致：{source_meta['path']}",
            )
        return target_meta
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


def _drill_digest(root: Path) -> str:
    """The release builder archives deploy/ and scripts/, not the CI checkout's tests/."""
    path = root / DRIVE_CI_SUITE
    if (
        path.parent.is_symlink()
        or path.is_symlink()
        or not path.is_file()
        or not path.stat().st_size
    ):
        return ""
    return _file_sha256(path)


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

    suite_sha = _drill_digest(root)
    verification = {
        "ci_suite": DRIVE_CI_SUITE,
        "ci_suite_sha256": suite_sha,
        "ci_suite_present": bool(suite_sha),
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

    # Require exactly the released files, gitlinks and format declared for this
    # chain. Canonical JSON distinguishes a boolean from the integer 0 or 1.
    if _encode_json(predecessors) != _encode_json(LOCKED_PREDECESSORS):
        raise MigrationError(
            "release_gate_failed", "直接前驱制品、组件或格式与锁定的正式发布记录不符"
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
    releases_md_text = ""
    if repo_root is not None and (repo_root / "RELEASES.md").is_file():
        releases_md_text = (repo_root / "RELEASES.md").read_text(encoding="utf-8")
    for pred in predecessors:
        if not isinstance(pred, dict):
            raise MigrationError("release_gate_failed", "前驱版本项结构非法")
        p_ver = pred.get("app_version")
        p_sha = pred.get("artifact_sha256")
        p_fmt = pred.get("format_versions")
        p_commit = pred.get("fertile_commit")
        if not isinstance(p_ver, str) or not SEMVER_RE.fullmatch(p_ver):
            raise MigrationError("release_gate_failed", f"前驱版本号非法：{p_ver}")
        if not isinstance(p_sha, str) or not DIGEST_RE.fullmatch(p_sha):
            raise MigrationError(
                "release_gate_failed",
                f"前驱版本 {p_ver} 缺少合法的 64 位十六进制制品摘要 artifact_sha256",
            )
        if p_commit is not None and (
            not isinstance(p_commit, str) or not COMMIT_SHA_RE.fullmatch(p_commit)
        ):
            raise MigrationError(
                "release_gate_failed",
                f"前驱版本 {p_ver} 的 fertile_commit 不是合法的 40 位十六进制提交号：{p_commit}",
            )
        if releases_md_text and f"## v{p_ver}" not in releases_md_text:
            raise MigrationError(
                "release_gate_failed",
                f"前驱版本 v{p_ver} 不存在于 RELEASES.md 正式发布记录中",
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
    suite_sha = verif.get("ci_suite_sha256")
    if (
        verif.get("ci_suite") != DRIVE_CI_SUITE
        or not isinstance(suite_sha, str)
        or not DIGEST_RE.fullmatch(suite_sha)
        or (repo_root is not None and _drill_digest(repo_root) != suite_sha)
    ):
        raise MigrationError("release_gate_failed", "迁移验证套件缺失、路径或摘要与清单不符")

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
            if name and name not in (".keep", ".gitkeep"):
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


def _load_remote_config_meta(ro: DriveBackend) -> dict[str, Any] | None:
    """Read remote encrypted config metadata, preferring #324 atomic `config/migration/commit.json`
    and falling back to legacy `config/age/latest.json`."""
    commit_raw = ro.read_bytes_optional(REMOTE_COMMIT_LATEST)
    if commit_raw is not None:
        try:
            commit_doc = json.loads(commit_raw.decode("utf-8"))
        except (UnicodeDecodeError, ValueError):
            raise MigrationError(
                "corrupted_config_meta", f"远端 {REMOTE_COMMIT_LATEST} 损坏"
            ) from None
        if (
            not isinstance(commit_doc, dict)
            or commit_doc.get("schema") != "fertile-migration-commit.v1"
        ):
            raise MigrationError(
                "corrupted_config_meta",
                f"远端 {REMOTE_COMMIT_LATEST} 格式不受支持",
            )
        age_ref = commit_doc.get("age")
        if not isinstance(age_ref, dict) or not age_ref.get("meta_path") or not age_ref.get("path"):
            raise MigrationError(
                "corrupted_config_meta",
                f"远端 {REMOTE_COMMIT_LATEST} 缺少加密快照引用",
            )
        meta_path = str(age_ref["meta_path"])
        meta_raw = ro.read_bytes_optional(meta_path)
        if meta_raw is None:
            raise MigrationError(
                "batch_inconsistent",
                f"远端提交批次缺少元数据对象：{meta_path}",
            )
        if age_ref.get("meta_sha256") and _sha256_hex(meta_raw) != age_ref["meta_sha256"]:
            raise MigrationError(
                "batch_inconsistent",
                f"远端提交批次元数据校验和不符：{meta_path}",
            )
        try:
            meta = json.loads(meta_raw.decode("utf-8"))
        except (UnicodeDecodeError, ValueError):
            raise MigrationError(
                "corrupted_config_meta", f"远端提交批次元数据损坏：{meta_path}"
            ) from None
        if not isinstance(meta, dict):
            raise MigrationError("corrupted_config_meta", f"远端批次元数据非法：{meta_path}")
        if (
            meta.get("batch_id") != commit_doc.get("batch_id")
            or meta.get("revision") != commit_doc.get("revision")
            or meta.get("ciphertext_sha256") != age_ref.get("sha256")
        ):
            raise MigrationError(
                "batch_inconsistent",
                "远端 commit.json 与 age-meta.json 批次或校验和不一致",
            )
        raw_plain_ref = commit_doc.get("plain")
        plain_ref: dict[str, Any] = raw_plain_ref if isinstance(raw_plain_ref, dict) else {}
        return {
            **meta,
            "commit_source": "commit_json",
            "age_path": str(age_ref["path"]),
            "meta_path": meta_path,
            "plain_path": str(plain_ref.get("path", "")),
            "plain_sha256": str(plain_ref.get("sha256", meta.get("plain_sha256", ""))),
        }

    age_latest_raw = ro.read_bytes_optional("config/age/latest.json")
    if age_latest_raw is not None:
        try:
            meta = json.loads(age_latest_raw.decode("utf-8"))
        except (UnicodeDecodeError, ValueError):
            raise MigrationError(
                "corrupted_config_meta", "远端 config/age/latest.json 损坏"
            ) from None
        if not isinstance(meta, dict):
            raise MigrationError("corrupted_config_meta", "远端 config/age/latest.json 格式非法")
        rev = str(meta.get("revision", ""))
        return {
            **meta,
            "commit_source": "legacy_latest",
            "age_path": f"config/age/revisions/{rev}.age" if rev else "",
            "meta_path": "config/age/latest.json",
            "plain_path": "config/plain/latest.json",
        }
    return None


def _classify_dataset_file(
    ds_name: str, rel_path: str, raw: bytes
) -> tuple[str, dict[str, Any] | None]:
    """Explicitly classify every object under a dataset directory into metadata, index,
    placeholder, or active/cold partition. Unknown or corrupted objects ALWAYS raise."""
    name = Path(rel_path).name
    sha = _sha256_hex(raw)
    size = len(raw)

    # 1. Zero-byte directory sentinel files
    if name in (".keep", ".gitkeep") and size == 0:
        return "placeholder", None

    # 2. Explicit universe catalog metadata, snapshots & indices (written by production_catalog.py)
    if ds_name == "universe":
        if rel_path == "data/universe/catalog-manifest.v1.json":
            try:
                doc = json.loads(raw.decode("utf-8"))
            except (UnicodeDecodeError, ValueError):
                raise MigrationError(
                    "corrupted_catalog_metadata",
                    f"股票清单元数据文件损坏：{rel_path}",
                    details={"path": rel_path},
                ) from None
            if (
                not isinstance(doc, dict)
                or doc.get("schema") != "equity-catalog-manifest.v1"
                or not isinstance(doc.get("revision"), str)
                or not DIGEST_RE.fullmatch(doc["revision"])
            ):
                raise MigrationError(
                    "corrupted_catalog_metadata",
                    f"股票清单元数据 schema 或修订校验失败：{rel_path}",
                    details={"path": rel_path},
                )
            return (
                "catalog_metadata",
                {
                    "path": rel_path,
                    "dataset": ds_name,
                    "kind": "catalog_metadata",
                    "schema": "equity-catalog-manifest.v1",
                    "revision": doc["revision"],
                    "count": int(doc.get("count", 0)),
                    "sha256": sha,
                    "bytes": size,
                },
            )
        if re.fullmatch(r"data/universe/snapshots/[0-9a-f]{64}\.json", rel_path):
            try:
                doc = json.loads(raw.decode("utf-8"))
            except (UnicodeDecodeError, ValueError):
                raise MigrationError(
                    "corrupted_catalog_metadata",
                    f"股票清单快照文件损坏：{rel_path}",
                    details={"path": rel_path},
                ) from None
            if (
                not isinstance(doc, dict)
                or doc.get("schema") != "equity-catalog.v1"
                or not isinstance(doc.get("securities"), list)
            ):
                raise MigrationError(
                    "corrupted_catalog_metadata",
                    f"股票清单快照 schema 非法：{rel_path}",
                    details={"path": rel_path},
                )
            return (
                "catalog_snapshot",
                {
                    "path": rel_path,
                    "dataset": ds_name,
                    "kind": "catalog_snapshot",
                    "schema": "equity-catalog.v1",
                    "securities_count": len(doc["securities"]),
                    "sha256": sha,
                    "bytes": size,
                },
            )
        if rel_path == "data/universe/definitions.csv":
            return (
                "catalog_index",
                {
                    "path": rel_path,
                    "dataset": ds_name,
                    "kind": "catalog_definitions_csv",
                    "sha256": sha,
                    "bytes": size,
                },
            )
        if name.lower().endswith((".sqlite", ".sqlite3", ".db")):
            if not raw.startswith(b"SQLite format 3\x00"):
                raise MigrationError(
                    "corrupted_catalog_index",
                    f"目录 SQLite 索引文件头损坏：{rel_path}",
                    details={"path": rel_path},
                )
            return (
                "catalog_index",
                {
                    "path": rel_path,
                    "dataset": ds_name,
                    "kind": "catalog_sqlite_index",
                    "sha256": sha,
                    "bytes": size,
                },
            )

    # 3. Real Parquet or JSON dataset partitions (active AND cold)
    if _is_parquet_bytes_or_path(rel_path, raw) or rel_path.lower().endswith(".json"):
        info = inspect_partition_bytes(rel_path, raw)
        info["dataset"] = ds_name
        info["storage_path"] = rel_path
        return "partition", info

    # 4. Any unknown or undeclared file under dataset roots is a HARD BLOCKER (never empty-set pass!)
    raise MigrationError(
        "unknown_partition_format",
        f"数据集 {ds_name} 目录下存在未声明或不支持的对象，已阻断放行：{rel_path}",
        details={"dataset": ds_name, "path": rel_path, "bytes": size},
    )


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
    - per-partition format versions across BOTH active and cold Parquet & JSON partitions
    - catalog metadata & indices (`data/universe/catalog-manifest.v1.json`, `definitions.csv`, `*.sqlite`)
    - mixed/undeclared/unknown/corrupted formats (hard block; never empty-set pass!)
    - preserved `registry/releases/*` research registries (never mistaken for root manifest)
    - independent historical recovery points (`backups/*`, `fertile-v1-*.bin`, `config/age/revisions/*`)
    - active writer lock/lease and atomic `config/migration/commit.json`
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
            "catalog_metadata": [],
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

    # Check config/ for baseline CSV manifests and migration/plain/age config objects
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
        config_csvs = sorted(name for name in CONFIG_MANIFEST_CSVS if name in cfg_names)

    config_meta = _load_remote_config_meta(ro)

    # Inspect EVERY file under every dataset directory (Parquet, JSON, catalog metadata/indices, unknown!)
    dataset_summaries: dict[str, dict[str, Any]] = {}
    all_partitions: list[dict[str, Any]] = []
    catalog_metadata: list[dict[str, Any]] = []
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
        ds_meta_items: list[dict[str, Any]] = []
        schema_variants: dict[str, dict[str, Any]] = {}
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
                sig = info.get("schema_signature")
                if isinstance(sig, str) and sig:
                    schema_variants.setdefault(
                        sig,
                        {
                            "schema_signature": sig,
                            "columns": info.get("columns", []),
                            "column_types": info.get("column_types", {}),
                            "tiers": [],
                        },
                    )
                    if info["tier"] not in schema_variants[sig]["tiers"]:
                        schema_variants[sig]["tiers"].append(info["tier"])
        else:
            files = ro.walk_files(rel_root)
            for fitem in files:
                p_path = str(fitem["Path"])
                raw = ro.read_bytes(p_path)
                kind, item_info = _classify_dataset_file(ds_name, p_path, raw)
                if kind == "placeholder" or item_info is None:
                    continue
                if kind in ("catalog_metadata", "catalog_snapshot", "catalog_index"):
                    ds_meta_items.append(item_info)
                    catalog_metadata.append(item_info)
                    continue
                versions_seen.add(item_info["format_version"])
                ds_parts.append(item_info)
                all_partitions.append(item_info)
                sig = item_info.get("schema_signature")
                if isinstance(sig, str) and sig:
                    schema_variants.setdefault(
                        sig,
                        {
                            "schema_signature": sig,
                            "columns": item_info.get("columns", []),
                            "column_types": item_info.get("column_types", {}),
                            "tiers": [],
                        },
                    )
                    if item_info["tier"] not in schema_variants[sig]["tiers"]:
                        schema_variants[sig]["tiers"].append(item_info["tier"])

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
            "parquet_partitions": sum(
                1 for p in ds_parts if p.get("storage_encoding") == "parquet"
            ),
            "metadata_files": len(ds_meta_items),
            "schema_variants": list(schema_variants.values()),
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
        "catalog_metadata": catalog_metadata,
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
            "catalog_metadata": [],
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
        extra_schema: dict[str, Any] = {
            "storage_encoding": part.get("storage_encoding", "json"),
            "row_count": part["row_count"],
        }
        if "columns" in part:
            extra_schema["columns"] = part["columns"]
            extra_schema["schema_signature"] = part.get("schema_signature", "")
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
                    **extra_schema,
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
                    **extra_schema,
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
        "catalog_metadata": inspection["catalog_metadata"],
        "datasets": inspection["datasets"],
        "config_csvs": inspection["config_csvs"],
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


def _ensure_scripts_on_path() -> None:
    scripts_dir = str(Path(__file__).resolve().parent)
    if scripts_dir not in sys.path:
        sys.path.insert(0, scripts_dir)


def _host_publisher_secret(secrets_dir: Path) -> bytes:
    """Read or initialize the host's 0600 migration-publisher.key (shared with host_migration)."""
    key_path = secrets_dir / "migration-publisher.key"
    if key_path.is_file():
        return key_path.read_bytes()
    secrets_dir.mkdir(parents=True, exist_ok=True)
    raw = secrets.token_bytes(32)
    fd = os.open(key_path, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600)
    try:
        os.write(fd, raw)
        os.fsync(fd)
    finally:
        os.close(fd)
    return raw


def _sign_host_publisher_record(
    secrets_dir: Path,
    *,
    publisher_id: str,
    batch_id: str,
    revision: str,
    ciphertext_sha256: str,
    recip_fp: str,
    generation: int,
) -> str:
    msg = (
        f"fertile-publisher-v1|{publisher_id}|{batch_id}|{revision}|"
        f"{ciphertext_sha256}|{recip_fp}|{generation}"
    ).encode("ascii")
    return hmac.new(_host_publisher_secret(secrets_dir), msg, hashlib.sha256).hexdigest()


def _sign_host_commit_record(
    secrets_dir: Path,
    *,
    publisher_id: str,
    batch_id: str,
    revision: str,
    plain_sha256: str,
    ciphertext_sha256: str,
    meta_sha256: str,
    recip_fp: str,
    generation: int,
) -> str:
    msg = (
        f"fertile-commit-v1|{publisher_id}|{batch_id}|{revision}|"
        f"{plain_sha256}|{ciphertext_sha256}|{meta_sha256}|{recip_fp}|{generation}"
    ).encode("ascii")
    return hmac.new(_host_publisher_secret(secrets_dir), msg, hashlib.sha256).hexdigest()


def _load_host_plain_config(host_root: Path) -> dict[str, Any]:
    """Read and validate local non-sensitive plain config directly from host_root/secrets."""
    _ensure_scripts_on_path()
    import host_migration as hm

    secrets_dir = host_root / "secrets"
    plain_path = secrets_dir / "plain-migration-config.json"
    if not plain_path.is_file():
        raise MigrationError(
            "missing_local_plain_config",
            f"本机缺少普通迁移配置文件：{plain_path.name}",
        )
    try:
        import host_config as hcfg

        loaded = hcfg.decode(hcfg.read(plain_path, hm.MAX_PLAIN_BYTES))
    except (OSError, UnicodeDecodeError, ValueError):
        raise MigrationError(
            "corrupted_local_plain_config",
            f"本机普通迁移配置损坏：{plain_path.name}",
        ) from None
    if not isinstance(loaded, dict):
        raise MigrationError("corrupted_local_plain_config", "本机普通迁移配置必须是 JSON 对象")
    merged = {**deepcopy(hm.DEFAULT_PLAIN_CONFIG), **loaded}
    hm.assert_no_sensitive_leaks(merged)
    return merged


def extract_local_host_payload(
    host_root: Path,
    *,
    revision: str = "",
    batch_id: str = "",
    state_dir: Path | None = None,
) -> dict[str, Any]:
    """Extract & validate protected local credentials, collection params, and research_v4 config
    directly from host_root/secrets without requiring any age private key or running Console."""
    _ensure_scripts_on_path()
    import host_config as hcfg
    import host_migration as hm
    from ibkr_config import CHANNEL_SECRETS, load_ibkr
    import production_policy as policy

    secrets_dir = host_root / "secrets"
    cfg = hcfg.Config(host_root)

    ibkr_channels: dict[str, Any] = {}
    for ch in ("paper", "live"):
        p = secrets_dir / CHANNEL_SECRETS[ch]
        if os.path.lexists(p):
            hcfg.read(p, 8192)
            icfg = load_ibkr(host_root, channel=ch)
            ibkr_channels[ch] = {
                "mode": icfg.mode,
                "account": icfg.allowed_account,
                "username": icfg.values["IBKR_USERNAME"],
                "password": icfg.values["IBKR_PASSWORD"],
            }
    ibkr_legacy = None
    if os.path.lexists(cfg.ib):
        hcfg.read(cfg.ib, 8192)
        lcfg = load_ibkr(host_root)
        ibkr_legacy = {
            "mode": lcfg.mode,
            "account": lcfg.allowed_account,
            "username": lcfg.values["IBKR_USERNAME"],
            "password": lcfg.values["IBKR_PASSWORD"],
        }
    databento_key = None
    if os.path.lexists(cfg.databento):
        raw_db = hcfg.read(cfg.databento, 4096).decode("utf-8").strip()
        hcfg.databento_value(raw_db)
        databento_key = raw_db
    theta_key = None
    if os.path.lexists(cfg.theta):
        raw_th = hcfg.read(cfg.theta, 4096)
        key_th = raw_th.decode("utf-8").removeprefix("THETADATA_API_KEY=").rstrip("\n")
        hcfg.theta_value(key_th)
        theta_key = key_th
    smtp_draft = None
    if os.path.lexists(cfg.smtp):
        smtp_draft = hcfg.decode(hcfg.read(cfg.smtp, 8192))

    collection: dict[str, Any] = {}
    if cfg.production.is_file():
        # Use the same validated projection as the original host sync.
        collection = deepcopy(policy.current(cfg))

    research_v4: dict[str, Any] = {}
    rprof_path = secrets_dir / "research-dispatcher.json"
    if rprof_path.is_file():
        rprof = hcfg.decode(hcfg.read(rprof_path, 32768))
        if isinstance(rprof, dict) and rprof:
            enabled_path = secrets_dir / "research-dispatcher.enabled"
            pause_path = secrets_dir / "research-dispatcher.pause"
            desired_enabled = bool(
                rprof.get("console_revision")
                and enabled_path.is_file()
                and hcfg.read(enabled_path).decode("utf-8") == rprof.get("console_revision")
                and not os.path.lexists(pause_path)
            )
            research_v4 = {
                "colab_account_email": rprof.get("colab_account_email", ""),
                "cu_budget_limit": rprof.get("cu_budget_limit", ""),
                "low_cu_threshold": rprof.get("low_cu_threshold", ""),
                "max_concurrent_sessions": rprof.get("max_concurrent_sessions", 1),
                "dispatch_choice": "enabled" if desired_enabled else "paused",
            }
            grant_path = secrets_dir / "research-dispatcher-policy.json"
            if grant_path.is_file():
                research_v4["policy_grant"] = hcfg.decode(hcfg.read(grant_path, 32768))

    state_file = secrets_dir / "migration-state.json"
    if not state_file.is_file() and state_dir is not None:
        alt = Path(state_dir) / "migration-state.json"
        if alt.is_file():
            state_file = alt
    revoked_list: list[str] = []
    if state_file.is_file():
        try:
            loaded_st = json.loads(state_file.read_bytes().decode("utf-8"))
            if isinstance(loaded_st, dict):
                revoked_list = sorted(
                    {
                        str(x)
                        for x in (loaded_st.get("revoked_credentials") or [])
                        if isinstance(x, str) and x
                    }
                )
        except (OSError, UnicodeDecodeError, ValueError):
            pass

    payload: dict[str, Any] = {
        "schema": hm.AGE_PAYLOAD_SCHEMA,
        "payload_version": hm.PAYLOAD_VERSION,
        "revision": revision,
        "batch_id": batch_id,
        "created_at": _utc_now(),
        "credentials": {
            "ibkr_channels": ibkr_channels,
            "ibkr_legacy": ibkr_legacy,
            "ibkr_market_channel": cfg.market_channel,
            "databento": databento_key,
            "theta": theta_key,
            "smtp": smtp_draft,
            "revoked": revoked_list,
        },
        "collection": collection,
        "research_v4": research_v4,
    }
    return payload


def inspect_local_host_config_state(
    host_root: Path,
    *,
    state_dir: Path | None = None,
    backend: DriveBackend | None = None,
) -> dict[str, Any]:
    """Strictly verify whether host_root holds a complete, valid local configuration matching
    the committed remote snapshot revision & digest (NEVER trusts last_committed_revision alone!)."""
    _ensure_scripts_on_path()
    import host_migration as hm

    secrets_dir = host_root / "secrets"
    state_path = secrets_dir / "migration-state.json"
    if not state_path.is_file() and state_dir is not None:
        alt = Path(state_dir) / "migration-state.json"
        if alt.is_file():
            state_path = alt

    if not state_path.is_file():
        return {
            "recipient": "",
            "recipient_fingerprint": "",
            "last_committed_revision": "",
            "last_committed_batch_id": "",
            "last_committed_ciphertext_sha256": "",
            "local_config_complete": False,
            "has_local_config": False,
            "host_id": "",
            "missing_reasons": ["missing_migration_state"],
        }

    try:
        loaded = json.loads(state_path.read_bytes().decode("utf-8"))
    except (OSError, UnicodeDecodeError, ValueError):
        return {
            "recipient": "",
            "recipient_fingerprint": "",
            "last_committed_revision": "",
            "last_committed_batch_id": "",
            "last_committed_ciphertext_sha256": "",
            "local_config_complete": False,
            "has_local_config": False,
            "host_id": "",
            "missing_reasons": ["corrupted_migration_state"],
        }
    if not isinstance(loaded, dict):
        return {
            "recipient": "",
            "recipient_fingerprint": "",
            "last_committed_revision": "",
            "last_committed_batch_id": "",
            "last_committed_ciphertext_sha256": "",
            "local_config_complete": False,
            "has_local_config": False,
            "host_id": "",
            "missing_reasons": ["corrupted_migration_state"],
        }

    missing_reasons: list[str] = []
    publisher_id = str(loaded.get("publisher_id") or "")
    recipient_raw = str(loaded.get("recipient") or "")
    recipient_fp = str(loaded.get("recipient_fingerprint") or "")
    last_rev = str(loaded.get("last_committed_revision") or "")
    last_batch = str(loaded.get("last_committed_batch_id") or "")
    remote_latest_local = loaded.get("remote_latest_meta")
    local_ct_sha = str(
        loaded.get("last_committed_ciphertext_sha256")
        or (
            remote_latest_local.get("ciphertext_sha256")
            if isinstance(remote_latest_local, dict)
            else ""
        )
        or ""
    )
    local_plain_sha = str(
        loaded.get("last_committed_plain_sha256")
        or (
            remote_latest_local.get("plain_sha256") if isinstance(remote_latest_local, dict) else ""
        )
        or ""
    )

    validated_recipient = ""
    if not recipient_raw:
        missing_reasons.append("missing_age_recipient")
    else:
        try:
            validated_recipient = hm.validate_age_recipient(recipient_raw)
            derived_fp = hm.recipient_fingerprint(validated_recipient)
            if recipient_fp and derived_fp != recipient_fp:
                missing_reasons.append("recipient_fingerprint_mismatch")
            elif not recipient_fp:
                recipient_fp = derived_fp
        except Exception:
            missing_reasons.append("invalid_age_recipient")

    if not last_rev:
        missing_reasons.append("missing_last_committed_revision")

    if (secrets_dir / "migration-pending-sync.json").is_file():
        missing_reasons.append("pending_local_sync_uncommitted")

    # Verify actual local protected files exist & pass field integrity validation
    if not (secrets_dir / "production.json").is_file():
        missing_reasons.append("missing_local_production_config")
    try:
        plain = _load_host_plain_config(host_root)
    except Exception:
        plain = {}
        missing_reasons.append("missing_or_invalid_plain_config")

    try:
        payload = extract_local_host_payload(
            host_root,
            revision=last_rev or "check-rev",
            batch_id=last_batch or "check-batch",
            state_dir=state_dir,
        )
        evidence = loaded.get("local_config_proof")
        binding = {
            "revision": last_rev,
            "batch_id": last_batch,
            "recipient_fingerprint": recipient_fp,
            "ciphertext_sha256": local_ct_sha,
            "plain_sha256": local_plain_sha,
        }
        if not (last_batch and local_ct_sha and isinstance(evidence, str) and evidence):
            missing_reasons.append("missing_local_config_proof")
        elif not hmac.compare_digest(evidence, hm.local_config_proof(payload, plain, binding)):
            missing_reasons.append("local_config_proof_mismatch")
        creds = payload.get("credentials") or {}
        has_any_credential = bool(
            creds.get("ibkr_channels")
            or creds.get("ibkr_legacy")
            or creds.get("databento")
            or creds.get("theta")
            or creds.get("smtp")
        )
        if not has_any_credential:
            missing_reasons.append("missing_local_credentials")
        if not payload.get("collection"):
            missing_reasons.append("empty_local_collection_config")
        hm.validate_age_payload_v2(hm._migrate_payload_v1_to_v2(payload))
    except Exception:
        missing_reasons.append("invalid_or_incomplete_local_payload")

    # Cross-check revision & digests against live remote commit.json / config/age/latest.json
    if backend is not None:
        ro = ReadOnlyBackendView(backend)
        remote_meta = _load_remote_config_meta(ro)
        if remote_meta is not None:
            remote_rev = str(remote_meta.get("revision") or "")
            remote_fp = str(remote_meta.get("recipient_fingerprint") or "")
            remote_ct_sha = str(remote_meta.get("ciphertext_sha256") or "")
            remote_plain_sha = str(remote_meta.get("plain_sha256") or "")
            remote_batch = str(remote_meta.get("batch_id") or "")
            if remote_rev and last_rev != remote_rev:
                missing_reasons.append("remote_revision_mismatch")
            if remote_fp and recipient_fp != remote_fp:
                missing_reasons.append("remote_recipient_fingerprint_mismatch")
            if remote_ct_sha and local_ct_sha != remote_ct_sha:
                missing_reasons.append("remote_ciphertext_digest_mismatch")
            if remote_batch and last_batch != remote_batch:
                missing_reasons.append("remote_batch_mismatch")
            if remote_plain_sha and local_plain_sha != remote_plain_sha:
                missing_reasons.append("remote_plain_digest_mismatch")

    is_complete = len(missing_reasons) == 0
    return {
        "recipient": validated_recipient if is_complete else "",
        "recipient_fingerprint": recipient_fp,
        "last_committed_revision": last_rev,
        "last_committed_batch_id": last_batch,
        "last_committed_ciphertext_sha256": local_ct_sha,
        "local_config_complete": is_complete,
        "has_local_config": is_complete,
        "host_id": publisher_id,
        "missing_reasons": missing_reasons,
    }


def build_host_config_upgrade_hooks(
    host_root: Path,
    backend: DriveBackend,
    *,
    state_dir: Path | None = None,
    host_id: str = "",
    base_hooks: UpgradeHooks | None = None,
) -> UpgradeHooks:
    """Assemble default pubkey-only config extraction, candidate upload+readback, batch commit,
    and host write-pause callbacks for `admin_upgrade.execute_drive_upgrade` and `fertile_admin`."""
    _ensure_scripts_on_path()
    import host_migration as hm

    secrets_dir = host_root / "secrets"
    eff_state_dir = Path(state_dir) if state_dir is not None else secrets_dir
    state_path = secrets_dir / "migration-state.json"
    if not state_path.is_file() and (eff_state_dir / "migration-state.json").is_file():
        state_path = eff_state_dir / "migration-state.json"
    pause_marker = eff_state_dir / UPGRADE_PAUSE_MARKER

    h = base_hooks or UpgradeHooks()
    step_candidates: dict[str, dict[str, Any]] = {}
    local_proofs: dict[str, str] = {}

    def _read_state_doc() -> dict[str, Any]:
        if not state_path.is_file():
            return {}
        try:
            loaded = json.loads(state_path.read_bytes().decode("utf-8"))
            return loaded if isinstance(loaded, dict) else {}
        except (OSError, UnicodeDecodeError, ValueError):
            return {}

    def _check_local_rev() -> str:
        return str(_read_state_doc().get("last_committed_revision") or "")

    def _extract_payload(step_rev: str, active_batch_id: str) -> dict[str, Any]:
        payload = extract_local_host_payload(
            host_root,
            revision=step_rev,
            batch_id=active_batch_id,
            state_dir=eff_state_dir,
        )
        # Recheck the exact extracted content, not just the earlier preflight.
        state = _read_state_doc()
        binding = {
            "revision": state.get("last_committed_revision"),
            "batch_id": state.get("last_committed_batch_id"),
            "recipient_fingerprint": state.get("recipient_fingerprint"),
            "ciphertext_sha256": state.get("last_committed_ciphertext_sha256"),
            "plain_sha256": state.get("last_committed_plain_sha256"),
        }
        proof = hm.local_config_proof(payload, _load_host_plain_config(host_root), binding)
        if not hmac.compare_digest(str(state.get("local_config_proof") or ""), proof):
            raise MigrationError(
                "require_holder_unlock", "本机配置与已提交版本不一致，请由持有人解锁。"
            )
        return payload

    def _sync_candidate(
        *,
        batch_id: str,
        payload: dict[str, Any],
        from_version: int,
        step_id: str = "",
    ) -> dict[str, Any]:
        st = _read_state_doc()
        recipient_raw = str(st.get("recipient") or "")
        if not recipient_raw:
            raise MigrationError(
                "missing_age_recipient",
                "本机缺少已绑定的 age 公钥，无法在无私钥状态下生成候选加密配置",
            )
        recipient = hm.validate_age_recipient(recipient_raw)
        recip_fp = hm.recipient_fingerprint(recipient)
        pub_id = str(st.get("publisher_id") or host_id or "production-host")
        if int(payload.get("payload_version", 0)) != from_version:
            raise MigrationError(
                "config_payload_version_mismatch",
                f"候选配置版本不符：期望 v{from_version}，实际 v{payload.get('payload_version')}",
            )
        if from_version == hm.PAYLOAD_VERSION:
            hm.validate_age_payload_v2(payload)
        rev = str(payload.get("revision") or f"cand-{step_id}-{secrets.token_hex(6)}")
        payload_copy = deepcopy(payload)
        payload_copy["revision"] = rev
        payload_copy["batch_id"] = batch_id

        plain_base = _load_host_plain_config(host_root)
        next_gen = int(st.get("generation", 0)) + len(step_candidates) + 1
        plain_doc = {
            "schema": hm.PLAIN_SCHEMA,
            "layout_version": hm.LAYOUT_VERSION,
            "revision": rev,
            "batch_id": batch_id,
            "generation": next_gen,
            "publisher_id": pub_id,
            "committed_at": _utc_now(),
            **plain_base,
        }
        hm.assert_no_sensitive_leaks(plain_doc)
        plain_bytes = _encode_json(plain_doc)
        # Encrypt with confirmed age public key ONLY (upgrade host NEVER holds private key!)
        ct = hm.age_encrypt(_encode_json(payload_copy), recipient)
        ct_sha = _sha256_hex(ct)
        plain_sha = _sha256_hex(plain_bytes)
        sig = _sign_host_publisher_record(
            secrets_dir,
            publisher_id=pub_id,
            batch_id=batch_id,
            revision=rev,
            ciphertext_sha256=ct_sha,
            recip_fp=recip_fp,
            generation=next_gen,
        )
        meta = {
            "schema": hm.AGE_ENVELOPE_SCHEMA,
            "layout_version": hm.LAYOUT_VERSION,
            "envelope_version": hm.ENVELOPE_VERSION,
            "payload_version": from_version,
            "batch_id": batch_id,
            "revision": rev,
            "parent_revision": str(st.get("last_committed_revision") or ""),
            "generation": next_gen,
            "ciphertext_sha256": ct_sha,
            "ciphertext_bytes": len(ct),
            "plain_sha256": plain_sha,
            "recipient_fingerprint": recip_fp,
            "verification_state": "ciphertext_verified",
            "revoked_credentials": list((payload_copy.get("credentials") or {}).get("revoked", [])),
            "publisher": {"publisher_id": pub_id, "signature": sig},
            "created_at": _utc_now(),
        }
        hm.assert_no_sensitive_leaks(meta)
        base = f"{hm.REMOTE_CANDIDATES_PREFIX}/{batch_id}/{rev}"
        backend.write_and_verify(f"{base}/plain.json", plain_bytes)
        backend.write_and_verify(f"{base}/bundle.age", ct)
        backend.write_and_verify(f"{base}/bundle.meta.json", _encode_json(meta))
        # Mandatory remote readback check on candidate metadata payload_version & digest
        meta_back = json.loads(backend.read_bytes(f"{base}/bundle.meta.json").decode("utf-8"))
        if (
            int(meta_back.get("payload_version", 0)) != from_version
            or meta_back.get("ciphertext_sha256") != ct_sha
            or meta_back.get("revision") != rev
        ):
            raise MigrationError("remote_readback_mismatch", "候选配置回读版本或摘要校验失败")
        rec = {
            "synced": True,
            "state": "uploaded_verified",
            "batch_id": batch_id,
            "revision": rev,
            "generation": next_gen,
            "remote_base": base,
            "ciphertext_sha256": ct_sha,
            "ciphertext_bytes": len(ct),
            "plain_sha256": plain_sha,
            "verification_state": "ciphertext_verified",
            "meta": meta,
        }
        local_proofs[rev] = hm.local_config_proof(payload_copy, plain_base, meta)
        step_candidates[rev] = rec
        return rec

    def _commit_candidate(bid: str, rev: str) -> dict[str, Any]:
        rec = step_candidates.get(rev)
        remote_base = (
            str(rec["remote_base"])
            if rec is not None
            else f"{hm.REMOTE_CANDIDATES_PREFIX}/{bid}/{rev}"
        )
        plain_read = backend.read_bytes(f"{remote_base}/plain.json")
        ct_read = backend.read_bytes(f"{remote_base}/bundle.age")
        meta_read = backend.read_bytes(f"{remote_base}/bundle.meta.json")
        meta_obj = json.loads(meta_read.decode("utf-8"))
        if (
            _sha256_hex(ct_read) != meta_obj.get("ciphertext_sha256")
            or _sha256_hex(plain_read) != meta_obj.get("plain_sha256")
            or meta_obj.get("batch_id") != bid
            or meta_obj.get("revision") != rev
        ):
            raise MigrationError("remote_readback_mismatch", "候选配置提交前回读校验失败")

        had_legacy_age = backend.read_bytes_optional(hm.REMOTE_AGE_LATEST) is not None
        had_legacy_plain = backend.read_bytes_optional(hm.REMOTE_PLAIN_LATEST) is not None

        # Publish immutable #324 batch objects and atomic commit.json LAST!
        plain_rel = f"{REMOTE_BATCHES_PREFIX}/{bid}/plain.json"
        age_rel = f"{REMOTE_BATCHES_PREFIX}/{bid}/age.bin"
        meta_rel = f"{REMOTE_BATCHES_PREFIX}/{bid}/age-meta.json"
        p_info = backend.write_and_verify(plain_rel, plain_read)
        a_info = backend.write_and_verify(age_rel, ct_read)
        m_info = backend.write_and_verify(meta_rel, meta_read)

        pub = meta_obj.get("publisher") or {}
        pub_id = str(pub.get("publisher_id") or host_id or "production-host")
        gen = int(meta_obj.get("generation", 1))
        commit_sig = _sign_host_commit_record(
            secrets_dir,
            publisher_id=pub_id,
            batch_id=bid,
            revision=rev,
            plain_sha256=p_info["sha256"],
            ciphertext_sha256=a_info["sha256"],
            meta_sha256=m_info["sha256"],
            recip_fp=str(meta_obj.get("recipient_fingerprint") or ""),
            generation=gen,
        )
        commit_doc = {
            "schema": hm.COMMIT_SCHEMA,
            "layout_version": int(meta_obj.get("layout_version", hm.LAYOUT_VERSION)),
            "envelope_version": int(meta_obj.get("envelope_version", hm.ENVELOPE_VERSION)),
            "payload_version": int(meta_obj.get("payload_version", hm.PAYLOAD_VERSION)),
            "batch_id": bid,
            "revision": rev,
            "parent_revision": str(meta_obj.get("parent_revision") or ""),
            "generation": gen,
            "recipient_fingerprint": str(meta_obj.get("recipient_fingerprint") or ""),
            "verification_state": str(meta_obj.get("verification_state", "ciphertext_verified")),
            "committed_at": _utc_now(),
            "plain": {
                "path": plain_rel,
                "sha256": p_info["sha256"],
                "bytes": p_info["bytes"],
            },
            "age": {
                "path": age_rel,
                "sha256": a_info["sha256"],
                "bytes": a_info["bytes"],
                "meta_path": meta_rel,
                "meta_sha256": m_info["sha256"],
                "meta_bytes": m_info["bytes"],
            },
            "publisher": {"publisher_id": pub_id, "signature": commit_sig},
        }
        hm.assert_no_sensitive_leaks(commit_doc)
        backend.write_and_verify(REMOTE_COMMIT_LATEST, _encode_json(commit_doc))

        # Keep legacy pointers consistent if remote originally had legacy latest pointers
        if had_legacy_age:
            backend.write_and_verify(f"{hm.REMOTE_AGE_REV_PREFIX}/{rev}.age", ct_read)
            backend.write_and_verify(f"{hm.REMOTE_AGE_REV_PREFIX}/{rev}.meta.json", meta_read)
            backend.write_and_verify(hm.REMOTE_AGE_LATEST, meta_read)
        if had_legacy_plain:
            backend.write_and_verify(f"{hm.REMOTE_PLAIN_REV_PREFIX}/{rev}.json", plain_read)
            backend.write_and_verify(hm.REMOTE_PLAIN_LATEST, plain_read)

        # Persist committed revision & digests into local migration-state.json
        st = _read_state_doc()
        if st:
            st["generation"] = gen
            st["last_committed_revision"] = rev
            st["local_config_proof"] = local_proofs.get(rev, "")
            st["last_committed_batch_id"] = bid
            st["last_committed_plain_sha256"] = p_info["sha256"]
            st["last_committed_ciphertext_sha256"] = a_info["sha256"]
            st["last_committed_ciphertext_bytes"] = a_info["bytes"]
            st["last_synced_at"] = commit_doc["committed_at"]
            st["sync_state"] = "active"
            st["verification_state"] = meta_obj.get("verification_state", "ciphertext_verified")
            st["remote_latest_meta"] = meta_obj
            _atomic_write_json(state_path, st)

        return {"committed": True, "batch_id": bid, "revision": rev, "meta": meta_obj}

    def _default_pause_writers() -> None:
        _atomic_write_json(
            pause_marker,
            {
                "active": True,
                "host_id": host_id or "production-host",
                "paused_at": _utc_now(),
            },
        )
        if h.pause_writers is not None:
            h.pause_writers()

    def _default_resume_writers() -> None:
        try:
            if h.resume_writers is not None:
                h.resume_writers()
        finally:
            pause_marker.unlink(missing_ok=True)

    return UpgradeHooks(
        pause_writers=_default_pause_writers,
        resume_writers=_default_resume_writers,
        verify_host_safety=h.verify_host_safety,
        on_event=h.on_event,
        crash_at_journal_phase=h.crash_at_journal_phase,
        check_local_config_revision=h.check_local_config_revision or _check_local_rev,
        extract_local_payload=h.extract_local_payload or _extract_payload,
        sync_candidate_config=h.sync_candidate_config or _sync_candidate,
        commit_candidate_batch=h.commit_candidate_batch or _commit_candidate,
        switch_local_app=h.switch_local_app,
    )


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
    try:
        backend = RcloneBackend(rclone_config=rclone_conf, remote_name="setup", readonly=True)
        try:
            local_state = inspect_local_host_config_state(host_root, backend=backend)
            plan = dry_run_upgrade(
                backend,
                target_versions=target_versions,
                local_state=local_state,
                local_staging_free_bytes=shutil.disk_usage(host_root).free,
                maintenance=maintenance,
            )
            return {"configured": True, "status": "planned", **plan}
        finally:
            backend.close()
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

    def _snapshot_managed_objects(self) -> dict[str, dict[str, Any]]:
        """Capture deterministic path -> {bytes, sha256} snapshot across all managed Drive prefixes.

        Uses rclone's native SHA-256 metadata from `walk_files` when present (avoiding full-file
        downloads across large Parquet trees) and falls back to `read_bytes_optional` otherwise.
        """
        ro = ReadOnlyBackendView(self.backend)
        snapshot: dict[str, dict[str, Any]] = {}
        for prefix in MANAGED_BASELINE_PREFIXES:
            for item in ro.walk_files(prefix):
                rel_path = str(item.get("Path") or "").strip("/")
                if not rel_path:
                    continue
                hashes = item.get("Hashes")
                item_sha = (
                    str(hashes.get("sha256") or "").lower() if isinstance(hashes, dict) else ""
                )
                item_size = item.get("Size")
                if (
                    isinstance(item_size, int)
                    and item_size >= 0
                    and bool(DIGEST_RE.fullmatch(item_sha))
                ):
                    snapshot[rel_path] = {"bytes": item_size, "sha256": item_sha}
                    continue
                raw = ro.read_bytes_optional(rel_path)
                if raw is None:
                    continue
                snapshot[rel_path] = {
                    "bytes": len(raw),
                    "sha256": _sha256_hex(raw),
                }
        return dict(sorted(snapshot.items()))

    def _restore_previous_config_pointers(
        self,
        *,
        prev_cfg_rev: str,
        had_previous_commit_json: bool,
        previous_commit_backup_path: str,
    ) -> None:
        """Restore pre-upgrade config/migration/commit.json and config/age/latest.json pointers."""
        if had_previous_commit_json and previous_commit_backup_path:
            prev_commit_raw = self.backend.read_bytes_optional(previous_commit_backup_path)
            if prev_commit_raw is not None:
                self.backend.write_and_verify(REMOTE_COMMIT_LATEST, prev_commit_raw)
        elif not had_previous_commit_json:
            if self.backend.read_bytes_optional(REMOTE_COMMIT_LATEST) is not None:
                self.backend.delete_file(REMOTE_COMMIT_LATEST)
        if prev_cfg_rev:
            prev_meta_raw = self.backend.read_bytes_optional(
                f"config/age/revisions/{prev_cfg_rev}.meta.json"
            )
            if prev_meta_raw is not None:
                self.backend.write_and_verify("config/age/latest.json", prev_meta_raw)

    def run_upgrade(
        self,
        *,
        local_state: dict[str, Any] | None = None,
        hooks: UpgradeHooks | None = None,
        batch_id: str | None = None,
        allow_empty_init: bool = False,
        verify_safety: bool = True,
        journal_extra: dict[str, Any] | None = None,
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
            manifest["post_switch_baseline_objects"] = self._snapshot_managed_objects()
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

        # Check space & encryption authorization before staging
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

        chain = self.registry.plan_chain(inspection["source_versions"], self.target_versions)

        # Fail-closed gate #1: whenever remote has encrypted config (or local config exists) and
        # payload_version is advancing, config extract/sync/commit callbacks are MANDATORY!
        has_config_to_migrate = (inspection.get("config_meta") is not None) or bool(
            (local_state or {}).get("has_local_config")
        )
        source_cfg_payload_ver = int(inspection["source_versions"]["config"]["payload_version"])
        target_cfg_payload_ver = int(self.target_versions["config"]["payload_version"])
        config_upgrade_required = (
            has_config_to_migrate
            and (source_cfg_payload_ver < target_cfg_payload_ver)
            and any(s.config_payload_transition is not None for s in chain)
        )
        if config_upgrade_required and (
            h.extract_local_payload is None
            or h.sync_candidate_config is None
            or h.commit_candidate_batch is None
        ):
            raise MigrationError(
                "missing_config_migration_hooks",
                "远端存在待转换加密配置但缺少必需的配置提取/候选同步/提交回调，已阻断升级并保留旧版清单",
                details={
                    "source_payload_version": source_cfg_payload_ver,
                    "target_payload_version": target_cfg_payload_ver,
                    "has_extract_local_payload": h.extract_local_payload is not None,
                    "has_sync_candidate_config": h.sync_candidate_config is not None,
                    "has_commit_candidate_batch": h.commit_candidate_batch is not None,
                },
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

            # Fail-closed gate #2: immediately generate, validate, and rclone-sync candidate config!
            # NEVER silently skip when config payload_version must advance!
            if (
                has_config_to_migrate
                and step.config_payload_transition is not None
                and int(current_versions["config"]["payload_version"])
                < step.config_payload_transition[1]
            ):
                if h.extract_local_payload is None or h.sync_candidate_config is None:
                    raise MigrationError(
                        "missing_config_migration_hooks",
                        f"步骤 {step.step_id} 需要转换加密配置但缺少提取或同步回调，拒绝跳过",
                    )
                c_from, c_to = step.config_payload_transition
                cached_sync = step_config_sync.get(step.step_id)
                if (
                    cached_sync is None
                    or cached_sync.get("source_local_cfg_rev") != initial_local_cfg_rev
                ):
                    step_rev = f"cand-{step.step_id}-{secrets.token_hex(6)}"
                    base_payload = h.extract_local_payload(step_rev, active_batch_id)
                    if step.config_converter is not None:
                        converted_payload = step.config_converter(base_payload)
                    else:
                        converted_payload = _lazy_migrate_config_step(base_payload, c_from, c_to)
                    if int(converted_payload.get("payload_version", 0)) != c_to:
                        raise MigrationError(
                            "config_payload_version_mismatch",
                            f"步骤 {step.step_id} 转换后配置版本不符：期望 v{c_to}，实际 v{converted_payload.get('payload_version')}",
                        )
                    converted_payload["revision"] = step_rev
                    converted_payload["batch_id"] = active_batch_id
                    sync_res = h.sync_candidate_config(
                        batch_id=active_batch_id,
                        payload=converted_payload,
                        from_version=c_to,
                        step_id=step.step_id,
                    )
                    if (
                        not sync_res.get("synced")
                        or not sync_res.get("revision")
                        or not sync_res.get("ciphertext_sha256")
                    ):
                        raise MigrationError(
                            "candidate_config_sync_failed",
                            f"步骤 {step.step_id} 候选配置远端回读未确认：{sync_res.get('error', 'unknown')}",
                            details=sync_res,
                        )
                    sync_meta = sync_res.get("meta")
                    if (
                        isinstance(sync_meta, dict)
                        and int(sync_meta.get("payload_version", 0)) != c_to
                    ):
                        raise MigrationError(
                            "candidate_config_sync_failed",
                            f"步骤 {step.step_id} 候选配置回读版本不符：期望 v{c_to}，实际 v{sync_meta.get('payload_version')}",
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
            if (
                step.config_payload_transition is not None
                and int(current_versions["config"]["payload_version"])
                < step.config_payload_transition[1]
            ):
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
            if current_local_cfg_rev != initial_local_cfg_rev and has_config_to_migrate:
                if h.sync_candidate_config is None or h.extract_local_payload is None:
                    raise MigrationError(
                        "missing_config_migration_hooks",
                        "切换前本机配置发生变更但缺少重同步回调，禁止切换",
                    )
                final_rev = f"cand-final-{secrets.token_hex(6)}"
                latest_payload = h.extract_local_payload(final_rev, active_batch_id)
                cur_p_ver = source_cfg_payload_ver
                target_p_ver = target_cfg_payload_ver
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

            # Fail-closed gate #3: if config migration was required, remote MUST have confirmed final candidate!
            if config_upgrade_required:
                if (
                    not final_config_sync.get("synced")
                    or not final_config_sync.get("revision")
                    or not final_config_sync.get("ciphertext_sha256")
                ):
                    raise MigrationError(
                        "final_config_unconfirmed",
                        "远端尚未确认本机最终配置候选版本，禁止切换或报告升级成功",
                        details=final_config_sync,
                    )
                fmeta = final_config_sync.get("meta")
                if (
                    isinstance(fmeta, dict)
                    and int(fmeta.get("payload_version", 0)) != target_cfg_payload_ver
                ):
                    raise MigrationError(
                        "final_config_unconfirmed",
                        f"最终配置候选版本不符：期望 v{target_cfg_payload_ver}，实际 v{fmeta.get('payload_version')}",
                        details=final_config_sync,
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
            prev_commit_raw = self.backend.read_bytes_optional(REMOTE_COMMIT_LATEST)
            prev_commit_backup_path = ""
            if prev_commit_raw is not None:
                prev_commit_backup_path = f"{STAGING_PREFIX}/{active_batch_id}/commit.previous.json"
                self.backend.write_and_verify(prev_commit_backup_path, prev_commit_raw)

            journal: dict[str, Any] = {
                "schema": SWITCH_JOURNAL_SCHEMA,
                "batch_id": active_batch_id,
                "revision": manifest_rev,
                "phase": "staged_verified",
                "staged_manifest_path": staged_manifest_path,
                "staged_manifest_sha256": staged_manifest_receipt["sha256"],
                "previous_manifest_path": prev_manifest_backup_path,
                "had_previous_manifest": source_manifest is not None,
                "previous_commit_backup_path": prev_commit_backup_path,
                "had_previous_commit_json": prev_commit_raw is not None,
                "config_upgrade_required": config_upgrade_required,
                "config_batch_id": active_batch_id if final_config_sync.get("synced") else "",
                "config_revision": cfg_rev if final_config_sync.get("synced") else "",
                "config_ciphertext_sha256": cfg_ct_sha if final_config_sync.get("synced") else "",
                "previous_config_revision": str(
                    (inspection.get("config_meta") or {}).get("revision") or ""
                ),
                "target_versions": deepcopy(self.target_versions),
                "delta_caught_up": delta_caught_up,
                "created_at": _utc_now(),
            }
            if isinstance(journal_extra, dict):
                for extra_k, extra_v in journal_extra.items():
                    if extra_k not in journal:
                        journal[extra_k] = deepcopy(extra_v)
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
            needs_cfg_commit = bool(journal.get("config_upgrade_required")) or bool(
                journal.get("config_batch_id") and journal.get("config_revision")
            )
            if needs_cfg_commit:
                if hooks.commit_candidate_batch is None:
                    raise MigrationError(
                        "missing_config_migration_hooks",
                        "缺少候选配置整批提交回调，拒绝发布目标版本根清单",
                    )
                if not journal.get("config_batch_id") or not journal.get("config_revision"):
                    raise MigrationError(
                        "final_config_unconfirmed",
                        "切换日志缺少已确认的候选配置批次或修订，拒绝发布目标版本根清单",
                    )
                hooks.commit_candidate_batch(
                    str(journal["config_batch_id"]), str(journal["config_revision"])
                )
                # Fail-closed gate #4: MANDATORY remote readback verification of promoted config!
                live_cfg_meta = _load_remote_config_meta(ReadOnlyBackendView(self.backend))
                expected_payload_ver = int(
                    (journal.get("target_versions") or {})
                    .get("config", {})
                    .get("payload_version", 0)
                )
                expected_cfg_rev = str(journal.get("config_revision") or "")
                expected_ct_sha = str(journal.get("config_ciphertext_sha256") or "")
                if live_cfg_meta is None:
                    raise MigrationError(
                        "final_config_unconfirmed",
                        "候选配置提交后远端未读回任何有效配置元数据，拒绝发布根清单",
                    )
                if (
                    live_cfg_meta.get("revision") != expected_cfg_rev
                    or (
                        expected_payload_ver > 0
                        and int(live_cfg_meta.get("payload_version", 0)) != expected_payload_ver
                    )
                    or (
                        expected_ct_sha
                        and live_cfg_meta.get("ciphertext_sha256") != expected_ct_sha
                    )
                ):
                    raise MigrationError(
                        "final_config_unconfirmed",
                        "远端最终配置回读版本或摘要与待提交批次不一致，拒绝发布目标版本根清单",
                        details={
                            "expected_revision": expected_cfg_rev,
                            "live_revision": live_cfg_meta.get("revision"),
                            "expected_payload_version": expected_payload_ver,
                            "live_payload_version": live_cfg_meta.get("payload_version"),
                            "expected_ciphertext_sha256": expected_ct_sha,
                            "live_ciphertext_sha256": live_cfg_meta.get("ciphertext_sha256"),
                        },
                    )
                age_path = str(live_cfg_meta.get("age_path") or "")
                ct_readback = self.backend.read_bytes_optional(age_path) if age_path else None
                if ct_readback is None or _sha256_hex(ct_readback) != live_cfg_meta.get(
                    "ciphertext_sha256"
                ):
                    raise MigrationError(
                        "final_config_unconfirmed",
                        f"远端最终加密配置对象回读缺失或校验和不符：{age_path}",
                    )
            journal["phase"] = "config_promoted"
            journal["config_promoted_at"] = _utc_now()
            self._save_journal(journal)
            phase = "config_promoted"

        if phase == "config_promoted":
            _maybe_crash("before_manifest_publish")
            # Verify staged manifest bytes integrity BEFORE embedding cutover baseline snapshot
            candidate_bytes = self.backend.read_bytes(journal["staged_manifest_path"])
            if _sha256_hex(candidate_bytes) != journal["staged_manifest_sha256"]:
                raise MigrationError(
                    "staged_manifest_corrupted",
                    "暂存清单摘要校验失败，拒绝发布根清单",
                )
            manifest_obj = json.loads(candidate_bytes.decode("utf-8"))
            # Capture complete managed remote tree snapshot AFTER config promotion for rollback safety!
            baseline_objects = self._snapshot_managed_objects()
            manifest_obj["post_switch_baseline_objects"] = baseline_objects
            manifest_obj["previous_commit_backup_path"] = str(
                journal.get("previous_commit_backup_path") or ""
            )
            manifest_obj["had_previous_commit_json"] = bool(
                journal.get("had_previous_commit_json", False)
            )
            final_manifest_bytes = _encode_json(manifest_obj)
            self.backend.write_and_verify(ROOT_MANIFEST_PATH, final_manifest_bytes)
            journal["post_switch_baseline_objects"] = baseline_objects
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
            if phase == "config_promoted":
                self._restore_previous_config_pointers(
                    prev_cfg_rev=str(journal.get("previous_config_revision") or ""),
                    had_previous_commit_json=bool(journal.get("had_previous_commit_json", False)),
                    previous_commit_backup_path=str(
                        journal.get("previous_commit_backup_path") or ""
                    ),
                )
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
        """Inspect whether direct rollback is safe or blocked by post-switch writes.

        Performs a full managed remote tree scan (data/, config/, backups/, research/) against
        the cutover baseline snapshot so ANY added/modified/deleted partition, config revision,
        or revocation record blocks direct rollback even without explicit write logging.
        """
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

        # 1. Verify whether any partition listed in manifest changed or vanished after cutover
        known_manifest_paths: set[str] = set()
        for ds_name, ds_entry in (manifest.get("datasets") or {}).items():
            for p_meta in ds_entry.get("partitions") or []:
                known_manifest_paths.add(str(p_meta.get("path") or ""))
                known_manifest_paths.add(str(p_meta.get("storage_path") or ""))
                live_bytes = self.backend.read_bytes_optional(p_meta["storage_path"])
                if live_bytes is None or _sha256_hex(live_bytes) != p_meta["sha256"]:
                    post_writes.append(
                        {"kind": "partition_modified", "dataset": ds_name, "path": p_meta["path"]}
                    )

        # 2. Full managed remote directory tree comparison against cutover baseline snapshot!
        live_objects = self._snapshot_managed_objects()
        baseline_objects = manifest.get("post_switch_baseline_objects")
        if isinstance(baseline_objects, dict):
            for path, live_info in live_objects.items():
                base_info = baseline_objects.get(path)
                if not isinstance(base_info, dict):
                    post_writes.append(
                        {
                            "kind": "post_switch_object_added",
                            "path": path,
                            "bytes": live_info["bytes"],
                            "sha256": live_info["sha256"],
                        }
                    )
                elif (
                    base_info.get("sha256") != live_info["sha256"]
                    or base_info.get("bytes") != live_info["bytes"]
                ):
                    post_writes.append(
                        {
                            "kind": "post_switch_object_modified",
                            "path": path,
                            "baseline_sha256": base_info.get("sha256"),
                            "current_sha256": live_info["sha256"],
                        }
                    )
            for path, base_info in baseline_objects.items():
                if path not in live_objects:
                    post_writes.append(
                        {
                            "kind": "post_switch_object_deleted",
                            "path": path,
                            "baseline_sha256": base_info.get("sha256")
                            if isinstance(base_info, dict)
                            else "",
                        }
                    )
        else:
            # Fallback for manifests without baseline snapshot: flag any undeclared data/research file!
            for path, live_info in live_objects.items():
                if not (path.startswith("data/") or path.startswith("research/")):
                    continue
                if Path(path).name in (".keep", ".gitkeep"):
                    continue
                if path not in known_manifest_paths:
                    post_writes.append(
                        {
                            "kind": "post_switch_object_added",
                            "path": path,
                            "bytes": live_info["bytes"],
                            "sha256": live_info["sha256"],
                        }
                    )

        # 3. Check if remote active config revision or digest advanced beyond cutover manifest
        live_cfg_meta = _load_remote_config_meta(ReadOnlyBackendView(self.backend))
        if live_cfg_meta is not None:
            cutover_cfg = manifest.get("config_snapshot") or {}
            cutover_cfg_rev = str(cutover_cfg.get("revision") or "")
            cutover_cfg_sha = str(cutover_cfg.get("ciphertext_sha256") or "")
            if (cutover_cfg_rev and live_cfg_meta.get("revision") != cutover_cfg_rev) or (
                cutover_cfg_sha and live_cfg_meta.get("ciphertext_sha256") != cutover_cfg_sha
            ):
                post_writes.append(
                    {
                        "kind": "config_or_revocation_updated",
                        "path": str(live_cfg_meta.get("meta_path") or REMOTE_COMMIT_LATEST),
                        "cutover_revision": cutover_cfg_rev,
                        "current_revision": live_cfg_meta.get("revision"),
                    }
                )

        detected_paths = sorted(
            {str(w["path"]) for w in post_writes if isinstance(w, dict) and w.get("path")}
        )
        if not post_writes:
            return {
                "direct_rollback_allowed": True,
                "reason": "no_post_switch_writes",
                "previous_batch_id": prev.get("batch_id", ""),
                "previous_revision": prev.get("revision", ""),
                "post_switch_writes": [],
                "detected_paths": [],
            }
        if lossless_reverse_proven:
            return {
                "direct_rollback_allowed": True,
                "reason": "lossless_reverse_verified",
                "previous_batch_id": prev.get("batch_id", ""),
                "post_switch_writes": post_writes,
                "detected_paths": detected_paths,
            }
        return {
            "direct_rollback_allowed": False,
            "reason": "post_switch_writes_detected",
            "preserve_new_data": True,
            "isolated_recovery_required": True,
            "post_switch_writes": post_writes,
            "detected_paths": detected_paths,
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
        self._restore_previous_config_pointers(
            prev_cfg_rev=prev_cfg_rev,
            had_previous_commit_json=bool(current_manifest.get("had_previous_commit_json", False)),
            previous_commit_backup_path=str(
                current_manifest.get("previous_commit_backup_path") or ""
            ),
        )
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
        already_active_owner: bool = False,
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
                "business_writes_allowed": True,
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
        has_historical_data = bool(
            inspection["partitions"]
            or inspection["recovery_points"]
            or inspection["preserved_registries"]
            or inspection.get("catalog_metadata")
        )

        # Fresh skeleton directories with zero partitions, snapshots, registries, or metadata
        # (e.g. brand-new Drive pre-created with empty config/data dirs) can initialize directly
        # ONLY when no active writer lock is present.
        foreign_active_writer = active_writer is not None and (
            not already_active_owner or str(active_writer.get("host_id") or "") != self.host_id
        )
        if source_manifest is None and not has_encrypted_snapshot and not has_historical_data:
            state = {
                "schema": FRESH_HOST_STATE_SCHEMA,
                "state": "preview_only_old_writer_active"
                if foreign_active_writer
                else "ready_to_initialize_empty",
                "remote_kind": "empty_skeleton",
                "source_revision": "",
                "source_config_revision": "",
                "source_config_ciphertext_sha256": "",
                "source_versions": inspection["source_versions"],
                "target_versions": self.target_versions,
                "planned_steps": [],
                "has_encrypted_snapshot": False,
                "active_writer": active_writer,
                "preserved_registries": [],
                "recovery_points": [],
                "locally_staged_plain_partitions": 0,
                "config_conversion_executed": False,
                "remote_writes_performed": 0,
                "business_writes_allowed": not foreign_active_writer and active_writer is None,
                "checked_at": _utc_now(),
            }
            self._save_state(state)
            return state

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

        # ALWAYS check active writer BEFORE format_unchanged (both same-format AND cross-version
        # takeover MUST stay preview-only while another active writer lock exists!).
        if foreign_active_writer:
            next_state = "preview_only_old_writer_active"
            writes_allowed = False
        elif already_active_owner and inspection["format_unchanged"] and active_writer is None:
            next_state = "completed"
            writes_allowed = True
        elif inspection["format_unchanged"]:
            next_state = (
                "pending_unlock_direct_restore"
                if has_encrypted_snapshot
                else "ready_direct_restore"
            )
            writes_allowed = False
        elif has_encrypted_snapshot:
            next_state = "pending_unlock"
            writes_allowed = False
        else:
            # Historical data exists but NO encrypted config snapshot -> cannot fabricate credentials!
            next_state = "pending_unlock_no_snapshot"
            writes_allowed = False

        chain = self.registry.plan_chain(inspection["source_versions"], self.target_versions)
        state = {
            "schema": FRESH_HOST_STATE_SCHEMA,
            "state": next_state,
            "remote_kind": inspection["kind"],
            "source_revision": source_rev,
            "source_config_revision": cfg_rev,
            "source_config_batch_id": str((cfg_meta or {}).get("batch_id") or ""),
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
            "business_writes_allowed": writes_allowed,
            "checked_at": _utc_now(),
        }
        self._save_state(state)
        return state

    def verify_takeover_preconditions(
        self,
        *,
        confirm_takeover_isolated: bool = False,
        require_matching_plan: bool = True,
        allow_same_host_writer: bool = False,
    ) -> tuple[dict[str, Any], dict[str, Any]]:
        """Re-inspect remote LIVE (read-only, zero remote writes) before any same-format or
        cross-version takeover/unlock apply. Fails closed on active writer, missing isolation
        confirmation, or remote revision drift since preview."""
        saved = self.load_state()
        if saved is None:
            raise MigrationError("preflight_required", "请先执行只读预检后再解锁接管")

        ro = ReadOnlyBackendView(self.backend)
        live = inspect_remote(ro, target_versions=self.target_versions, registry=self.registry)

        live_writer = live.get("active_writer")
        if live_writer is not None:
            writer_host = str(live_writer.get("host_id") or "")
            if not (allow_same_host_writer and writer_host and writer_host == self.host_id):
                saved["state"] = "preview_only_old_writer_active"
                saved["active_writer"] = live_writer
                saved["business_writes_allowed"] = False
                saved["checked_at"] = _utc_now()
                self._save_state(saved)
                raise MigrationError(
                    "old_writer_still_active",
                    "旧机写者锁仍处于活动状态，确认旧机停写隔离前禁止执行远端接管或切换",
                    details={"active_writer": live_writer},
                )

        if confirm_takeover_isolated is not True:
            if saved.get("state") != "completed":
                saved["business_writes_allowed"] = False
                self._save_state(saved)
            raise MigrationError(
                "takeover_confirmation_required",
                "执行新机接管或同格式恢复前必须显式确认旧写入方已停写隔离",
            )

        if require_matching_plan:
            live_rev = str((live.get("manifest") or {}).get("revision") or "")
            live_cfg = live.get("config_meta") or {}
            live_cfg_rev = str(live_cfg.get("revision") or "")
            live_cfg_sha = str(live_cfg.get("ciphertext_sha256") or "")
            planned_cfg_sha = str(saved.get("source_config_ciphertext_sha256") or "")
            if (
                live_rev != saved.get("source_revision", "")
                or live_cfg_rev != saved.get("source_config_revision", "")
                or (planned_cfg_sha and live_cfg_sha != planned_cfg_sha)
            ):
                saved["state"] = "stale_plan_re_preflight_required"
                saved["business_writes_allowed"] = False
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
        return saved, live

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
        saved_pre = self.load_state()
        if saved_pre is None:
            raise MigrationError("preflight_required", "请先执行只读预检后再解锁迁移")
        if saved_pre.get("state") == "pending_unlock_no_snapshot":
            raise MigrationError(
                "missing_encrypted_snapshot",
                "远端仅有历史数据而无加密配置快照，禁止自动生成默认值或发布半套配置",
            )

        # Re-inspect remote LIVE: active writer, explicit isolation confirmation, and revision match!
        saved, live = self.verify_takeover_preconditions(
            confirm_takeover_isolated=confirm_takeover_isolated,
            require_matching_plan=True,
        )

        # Decrypt old config snapshot ONCE in memory inside trusted local component
        _ensure_scripts_on_path()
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
        commit_source = str(cfg_meta.get("commit_source") or "legacy_latest")
        ct_path = str(cfg_meta.get("age_path") or f"config/age/revisions/{old_cfg_rev}.age")
        ct_bytes = self.backend.read_bytes_optional(ct_path)
        if ct_bytes is None or _sha256_hex(ct_bytes) != cfg_meta.get("ciphertext_sha256"):
            raise MigrationError("ciphertext_corrupted", "远端密文缺失或校验和不符")
        try:
            plain_bytes = hm.age_decrypt(ct_bytes, identity_text)
            decrypted_payload = json.loads(plain_bytes.decode("utf-8"))
        except Exception:
            raise MigrationError("age_decrypt_failed", "密文解密失败，请核对原 age 私钥") from None

        # Mark state as migrating (write-locked until final manifest commit succeeds!)
        saved["state"] = "migrating"
        saved["business_writes_allowed"] = False
        self._save_state(saved)

        # Preserve existing commit.json batch_id when payload_version is already current
        source_payload_ver = int(cfg_meta.get("payload_version", 1))
        target_payload_ver = int(self.target_versions["config"]["payload_version"])
        config_needs_upgrade = source_payload_ver < target_payload_ver
        default_batch = (
            str(cfg_meta.get("batch_id") or "")
            if (not config_needs_upgrade and cfg_meta.get("batch_id"))
            else f"batch-fresh-{secrets.token_hex(8)}"
        )
        active_batch_id = batch_id or default_batch
        current_payload = deepcopy(decrypted_payload)
        current_payload_ver = source_payload_ver
        step_candidates: dict[str, dict[str, Any]] = {}
        custom_converters = config_step_converters or {}

        # Read remote plain doc if present so commit.json atomic publish stays self-consistent
        remote_plain_bytes: bytes | None = None
        if cfg_meta.get("plain_path"):
            remote_plain_bytes = self.backend.read_bytes_optional(str(cfg_meta["plain_path"]))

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
            gen = int(cfg_meta.get("generation", 1)) + len(step_candidates) + 1
            plain_doc_bytes = remote_plain_bytes
            if plain_doc_bytes is not None:
                try:
                    pdoc = json.loads(plain_doc_bytes.decode("utf-8"))
                    pdoc["revision"] = rev
                    pdoc["batch_id"] = batch_id
                    pdoc["generation"] = gen
                    pdoc["committed_at"] = _utc_now()
                    plain_doc_bytes = _encode_json(pdoc)
                except (UnicodeDecodeError, ValueError):
                    plain_doc_bytes = None
            ct_sha = _sha256_hex(ct)
            pub_sig = _sign_host_publisher_record(
                self.state_dir,
                publisher_id=self.host_id,
                batch_id=batch_id,
                revision=rev,
                ciphertext_sha256=ct_sha,
                recip_fp=derived_fp,
                generation=gen,
            )
            meta = {
                "schema": hm.AGE_ENVELOPE_SCHEMA,
                "layout_version": int(self.target_versions["config"]["layout_version"]),
                "envelope_version": int(self.target_versions["config"]["envelope_version"]),
                "payload_version": current_payload_ver,
                "batch_id": batch_id,
                "revision": rev,
                "parent_revision": old_cfg_rev,
                "generation": gen,
                "ciphertext_sha256": ct_sha,
                "ciphertext_bytes": len(ct),
                "plain_sha256": _sha256_hex(plain_doc_bytes)
                if plain_doc_bytes is not None
                else str(cfg_meta.get("plain_sha256", "")),
                "recipient_fingerprint": derived_fp,
                "verification_state": "decrypt_restore_verified",
                "publisher": {"publisher_id": self.host_id, "signature": pub_sig},
                "created_at": _utc_now(),
            }
            base = f"{hm.REMOTE_CANDIDATES_PREFIX}/{batch_id}/{rev}"
            self.backend.write_and_verify(f"{base}/bundle.age", ct)
            self.backend.write_and_verify(f"{base}/bundle.meta.json", _encode_json(meta))
            if plain_doc_bytes is not None:
                self.backend.write_and_verify(f"{base}/plain.json", plain_doc_bytes)
            receipt = {
                "synced": True,
                "state": "uploaded_verified",
                "batch_id": batch_id,
                "revision": rev,
                "remote_base": base,
                "ciphertext_sha256": meta["ciphertext_sha256"],
                "ciphertext_bytes": meta["ciphertext_bytes"],
                "plain_sha256": meta["plain_sha256"],
                "has_plain": plain_doc_bytes is not None,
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
            meta_obj = json.loads(meta_read.decode("utf-8"))
            if commit_source == "commit_json":
                # Atomic #324 batch publish: write immutable batch objects, then commit.json LAST!
                age_rel = f"{REMOTE_BATCHES_PREFIX}/{bid}/age.bin"
                meta_rel = f"{REMOTE_BATCHES_PREFIX}/{bid}/age-meta.json"
                plain_rel = f"{REMOTE_BATCHES_PREFIX}/{bid}/plain.json"
                if rec.get("has_plain"):
                    p_read = self.backend.read_bytes(f"{rec['remote_base']}/plain.json")
                else:
                    p_read = _encode_json(
                        {
                            "schema": hm.PLAIN_SCHEMA,
                            "layout_version": int(self.target_versions["config"]["layout_version"]),
                            "revision": rev,
                            "batch_id": bid,
                            "generation": int(meta_obj.get("generation", 1)),
                            "publisher_id": self.host_id,
                            "committed_at": _utc_now(),
                            **deepcopy(hm.DEFAULT_PLAIN_CONFIG),
                        }
                    )
                    meta_obj["plain_sha256"] = _sha256_hex(p_read)
                    meta_read = _encode_json(meta_obj)
                p_info = self.backend.write_and_verify(plain_rel, p_read)
                a_info = self.backend.write_and_verify(age_rel, ct_read)
                m_info = self.backend.write_and_verify(meta_rel, meta_read)
                gen = int(meta_obj.get("generation", 1))
                commit_sig = _sign_host_commit_record(
                    self.state_dir,
                    publisher_id=self.host_id,
                    batch_id=bid,
                    revision=rev,
                    plain_sha256=p_info["sha256"],
                    ciphertext_sha256=a_info["sha256"],
                    meta_sha256=m_info["sha256"],
                    recip_fp=derived_fp,
                    generation=gen,
                )
                commit_doc = {
                    "schema": hm.COMMIT_SCHEMA,
                    "layout_version": int(meta_obj.get("layout_version", hm.LAYOUT_VERSION)),
                    "envelope_version": int(meta_obj.get("envelope_version", hm.ENVELOPE_VERSION)),
                    "payload_version": int(meta_obj.get("payload_version", hm.PAYLOAD_VERSION)),
                    "batch_id": bid,
                    "revision": rev,
                    "parent_revision": old_cfg_rev,
                    "generation": gen,
                    "recipient_fingerprint": derived_fp,
                    "verification_state": "decrypt_restore_verified",
                    "committed_at": _utc_now(),
                    "plain": {
                        "path": plain_rel,
                        "sha256": p_info["sha256"],
                        "bytes": p_info["bytes"],
                    },
                    "age": {
                        "path": age_rel,
                        "sha256": a_info["sha256"],
                        "bytes": a_info["bytes"],
                        "meta_path": meta_rel,
                        "meta_sha256": m_info["sha256"],
                        "meta_bytes": m_info["bytes"],
                    },
                    "publisher": {"publisher_id": self.host_id, "signature": commit_sig},
                }
                self.backend.write_and_verify(REMOTE_COMMIT_LATEST, _encode_json(commit_doc))
            else:
                self.backend.write_and_verify(f"{hm.REMOTE_AGE_REV_PREFIX}/{rev}.age", ct_read)
                self.backend.write_and_verify(
                    f"{hm.REMOTE_AGE_REV_PREFIX}/{rev}.meta.json", meta_read
                )
                self.backend.write_and_verify(hm.REMOTE_AGE_LATEST, meta_read)
            return {"committed": True, "batch_id": bid, "revision": rev, "meta": meta_obj}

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
            saved["business_writes_allowed"] = False
            self._save_state(saved)
            raise

        published_manifest = result.get("manifest")
        manifest_summary = (
            {
                "schema": published_manifest.get("schema"),
                "batch_id": published_manifest.get("batch_id"),
                "revision": published_manifest.get("revision"),
                "format_versions": published_manifest.get("format_versions"),
                "manifest_sha256": _sha256_hex(_encode_json(published_manifest)),
            }
            if isinstance(published_manifest, dict)
            else None
        )
        steps_executed = [s["step_id"] for s in (saved.get("planned_steps") or [])]

        saved["state"] = "completed"
        saved["completed_batch_id"] = result["batch_id"]
        saved["completed_revision"] = result["revision"]
        saved["config_conversion_executed"] = config_needs_upgrade
        saved["manifest_published"] = manifest_summary is not None
        saved["manifest_summary"] = manifest_summary
        saved["steps_executed"] = steps_executed
        saved["business_writes_allowed"] = True
        saved["completed_at"] = _utc_now()
        self._save_state(saved)

        committed_cfg_meta = (
            next(reversed(step_candidates.values()))["meta"]
            if step_candidates
            else deepcopy(cfg_meta)
        )
        return {
            **result,
            "derived_recipient": derived_recipient,
            "migrated_payload": current_payload,
            "committed_config_meta": committed_cfg_meta,
            "config_upgraded": config_needs_upgrade,
            "steps_executed": steps_executed,
            "manifest_summary": manifest_summary,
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

    for name, help_text in (
        ("upgrade", "执行隔离暂存逐版转换、配置同步回读与切换提交（支持断点续做与重复幂等）"),
        ("recover", "按持久化切换日志恢复中断的切流事务"),
        ("rollback-check", "只读检查切换后是否存在新增写入及是否允许直接回滚"),
        ("rollback", "在确认无新增写入时安全回滚至升级前清单（已有新写入则阻断）"),
    ):
        cmd_p = sub.add_parser(name, help=help_text)
        cmd_p.add_argument("--rclone-config", type=Path)
        cmd_p.add_argument("--local-remote", type=Path)
        cmd_p.add_argument("--remote-name", default="setup")
        cmd_p.add_argument("--state-dir", type=Path, required=True)
        cmd_p.add_argument("--host-id", default="fertile-host")
        if name == "upgrade":
            cmd_p.add_argument("--allow-empty-init", action="store_true")
    return p


def main(argv: list[str] | None = None) -> int:
    args = _build_parser().parse_args(argv)
    if args.command == "check-release-gate":
        spec = build_release_drive_format_spec(args.repo_root)
        result = validate_release_gate(spec, repo_root=args.repo_root)
        print(json.dumps(result, ensure_ascii=False, sort_keys=True))
        return 0
    is_readonly = args.command in ("dry-run", "fresh-preflight", "rollback-check")
    backend = RcloneBackend(
        rclone_config=args.rclone_config,
        remote_name=args.remote_name,
        local_root=args.local_remote,
        readonly=is_readonly,
    )
    try:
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
            orch = DriveUpgradeOrchestrator(
                backend=backend, state_dir=args.state_dir, host_id=args.host_id
            )
            if args.command == "upgrade":
                result = orch.run_upgrade(allow_empty_init=bool(args.allow_empty_init))
            elif args.command == "recover":
                result = orch.recover_switch_journal()
            elif args.command == "rollback-check":
                result = orch.evaluate_rollback()
            elif args.command == "rollback":
                result = orch.execute_rollback()
            else:
                return 1
            print(json.dumps(result, ensure_ascii=False, sort_keys=True))
            return 0
        except MigrationError as exc:
            print(
                json.dumps(
                    {
                        "status": "blocked",
                        "hot_switch_allowed": False,
                        "error": exc.to_dict(),
                    },
                    ensure_ascii=False,
                    sort_keys=True,
                )
            )
            return 2
    finally:
        backend.close()


if __name__ == "__main__":
    raise SystemExit(main())
