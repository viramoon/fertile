"""Encrypted, immutable host configuration snapshots on one private Drive folder."""

from datetime import datetime, timezone
import hashlib
import json
import os
from pathlib import Path
import re
import secrets
import subprocess
import tempfile
from typing import Any

from host_config import Refused, check, decode, fields, read, write

NAME = re.compile(r"fertile-v1-[0-9]{8}T[0-9]{6}Z-[a-f0-9]{24}\.bin")
SNAPSHOT_PATH = re.compile(
    r"(?:(?:config|data)/)?(fertile-v1-[0-9]{8}T[0-9]{6}Z-[a-f0-9]{24}\.bin)"
)
LIMIT = 128 * 1024
LIST_LIMIT = 1024 * 1024
HEADER = b"fertile-setup-v1\0"

MIGRATION_RCLONE_SCHEMA = "fertile-rclone-migration.v1"
MIGRATION_RCLONE_VERSION = 1
ALLOWED_PURPOSES = ("setup", "strategies", "research-dev", "research-in", "research-out")
PURPOSE_SCOPES: dict[str, frozenset[str]] = {
    "setup": frozenset({"drive", "drive.file", "drive.readonly"}),
    "strategies": frozenset({"drive", "drive.file", "drive.readonly"}),
    "research-dev": frozenset({"drive.readonly"}),
    "research-in": frozenset({"drive.readonly"}),
    "research-out": frozenset({"drive.file"}),
}
RCLONE_WHITELIST_KEYS = frozenset(
    {
        "type",
        "root_folder_id",
        "scope",
        "token",
        "client_id",
        "client_secret",
        "team_drive",
    }
)
MIGRATION_JSON_TOP_KEYS = frozenset({"schema", "version", "exported_at", "warning", "remotes"})
MIGRATION_REMOTE_KEYS = frozenset(
    {"purpose", "type", "root_folder_id", "scope", "token", "client_id", "client_secret"}
)
TOKEN_KEYS = frozenset({"access_token", "refresh_token", "expiry", "expires_in", "token_type"})
TOKEN_VALUE_RE = re.compile(r"[A-Za-z0-9._~+/=-]{1,8192}")
FOLDER_ID_RE = re.compile(r"[\w-]{10,160}")


def _validate_token_obj(token: Any) -> dict[str, Any]:
    check(type(token) is dict, "drive_config")
    tok: dict[str, Any] = token
    check(
        tok.keys() <= TOKEN_KEYS and tok.get("token_type", "Bearer") == "Bearer",
        "drive_config",
    )
    for k in ("access_token", "refresh_token"):
        val = tok.get(k)
        check(isinstance(val, str) and bool(TOKEN_VALUE_RE.fullmatch(val)), "drive_config")
    if "expiry" in tok:
        expiry = tok["expiry"]
        check(
            isinstance(expiry, str)
            and 0 < len(expiry) <= 64
            and expiry.isascii()
            and expiry.isprintable(),
            "drive_config",
        )
    if "expires_in" in tok:
        expires_in = tok["expires_in"]
        check(type(expires_in) is int and expires_in >= 0, "drive_config")
    return dict(tok)


def _format_rclone_section(section: str, values: dict[str, str]) -> bytes:
    return (f"[{section}]\n" + "".join(f"{k} = {v}\n" for k, v in values.items())).encode()


def _parse_single_section(raw: str, name: str) -> dict[str, str]:
    check(name in ALLOWED_PURPOSES and 0 < len(raw) <= 32768, "drive_config")
    lines = [line for line in raw.splitlines() if line.strip() and not line.startswith(("#", ";"))]
    check(lines and re.fullmatch(r"\[[A-Za-z0-9_-]{1,64}\]", lines.pop(0)), "drive_config")
    values: dict[str, str] = {}
    for line in lines:
        key, eq, value = line.partition("=")
        key = key.rstrip()
        value = value.strip()
        check(
            eq
            and key in RCLONE_WHITELIST_KEYS
            and key not in values
            and (value == "" if key == "team_drive" else bool(value))
            and value.isascii()
            and value.isprintable(),
            "drive_config",
        )
        values[key] = value
    # rclone config can record an empty Shared Drive choice for a private Drive.
    values.pop("team_drive", None)
    scope = values.get("scope", "drive")
    check(
        values.get("type") == "drive"
        and FOLDER_ID_RE.fullmatch(values.get("root_folder_id", ""))
        and scope in PURPOSE_SCOPES[name],
        "drive_config",
    )
    check(("client_id" in values) == ("client_secret" in values), "drive_config")
    token = _validate_token_obj(decode(values.get("token", "{}")))
    values["token"] = json.dumps(token, separators=(",", ":"))
    return values


def profile(raw, name):
    """Reconstruct a minimal file. Never hand an uploaded rclone config to rclone."""
    check(name in ("setup", "strategies") and 0 < len(raw) <= 32768, "drive_config")
    values = _parse_single_section(raw, name)
    return _format_rclone_section(name, values)


def is_google_oauth_client_json(raw: str) -> bool:
    """Detect a Google Cloud OAuth client JSON (installed/web) lacking user OAuth token & root folder."""
    try:
        obj = json.loads(raw)
    except (ValueError, TypeError):
        return False
    if not isinstance(obj, dict):
        return False
    for key in ("installed", "web"):
        nested = obj.get(key)
        if isinstance(nested, dict) and (
            "client_id" in nested and ("auth_uri" in nested or "token_uri" in nested)
        ):
            return True
    return False


def parse_rclone_section_dict(raw: str, purpose: str) -> dict[str, Any]:
    """Parse a validated single rclone section into a clean JSON-serializable remote record."""
    values = _parse_single_section(raw, purpose)
    record: dict[str, Any] = {
        "purpose": purpose,
        "type": "drive",
        "root_folder_id": values["root_folder_id"],
        "scope": values.get("scope", "drive"),
        "token": _validate_token_obj(decode(values["token"])),
    }
    if "client_id" in values:
        record["client_id"] = values["client_id"]
        record["client_secret"] = values["client_secret"]
    return record


def parse_rclone_multi_sections(raw: str, allowed: tuple[str, ...]) -> dict[str, dict[str, Any]]:
    """Parse an existing multi-section private rclone config (e.g. research-dispatcher-rclone.conf)."""
    check(isinstance(raw, str) and 0 < len(raw) <= 65536, "drive_config")
    sections = re.split(r"(?m)^\[([A-Za-z0-9_-]{1,64})\]\s*$", raw)
    check(not sections[0].strip() and len(sections) >= 3, "drive_config")
    parsed: dict[str, dict[str, Any]] = {}
    for name, body in zip(sections[1::2], sections[2::2], strict=True):
        if name not in allowed or name in parsed:
            raise Refused("drive_config")
        parsed[name] = parse_rclone_section_dict(f"[{name}]\n{body}", name)
    return parsed


def _remote_record_to_ini(purpose: str, record: Any) -> bytes:
    check(purpose in ALLOWED_PURPOSES and type(record) is dict, "drive_config")
    rec: dict[str, Any] = record
    check(rec.keys() <= MIGRATION_REMOTE_KEYS, "drive_config")
    if "purpose" in rec:
        check(rec["purpose"] == purpose, "drive_config")
    check(rec.get("type") == "drive", "drive_config")
    root_id = rec.get("root_folder_id")
    check(isinstance(root_id, str) and bool(FOLDER_ID_RE.fullmatch(root_id)), "drive_config")
    assert isinstance(root_id, str)
    scope = rec.get("scope", "drive")
    check(isinstance(scope, str) and scope in PURPOSE_SCOPES[purpose], "drive_config")
    assert isinstance(scope, str)
    has_cid = "client_id" in rec and rec["client_id"] is not None
    has_csec = "client_secret" in rec and rec["client_secret"] is not None
    check(has_cid == has_csec, "drive_config")
    token = _validate_token_obj(rec.get("token"))
    values: dict[str, str] = {
        "type": "drive",
        "root_folder_id": root_id,
        "scope": scope,
        "token": json.dumps(token, separators=(",", ":")),
    }
    if has_cid:
        cid = rec["client_id"]
        csec = rec["client_secret"]
        check(
            isinstance(cid, str)
            and isinstance(csec, str)
            and 0 < len(cid) <= 512
            and 0 < len(csec) <= 512
            and cid.isascii()
            and cid.isprintable()
            and csec.isascii()
            and csec.isprintable(),
            "drive_config",
        )
        assert isinstance(cid, str) and isinstance(csec, str)
        values["client_id"] = cid
        values["client_secret"] = csec
    return _format_rclone_section(purpose, values)


def parse_migration_rclone_json(raw: str) -> dict[str, bytes]:
    """Strictly validate a fertile-rclone-migration.v1 JSON document and return normalized INI bytes per purpose."""
    check(isinstance(raw, str) and 0 < len(raw) <= 65536, "drive_config")
    try:
        doc = decode(raw)
    except (ValueError, TypeError, Refused):
        raise Refused("drive_config") from None
    check(doc.keys() <= MIGRATION_JSON_TOP_KEYS, "drive_config")
    check(
        doc.get("schema") == MIGRATION_RCLONE_SCHEMA
        and type(doc.get("version")) is int
        and doc.get("version") == MIGRATION_RCLONE_VERSION,
        "drive_config",
    )
    remotes_raw = doc.get("remotes")
    check(
        type(remotes_raw) is dict and bool(remotes_raw) and "setup" in remotes_raw, "drive_config"
    )
    assert isinstance(remotes_raw, dict)
    remotes: dict[str, Any] = remotes_raw
    check(set(remotes).issubset(set(ALLOWED_PURPOSES)), "drive_config")
    normalized: dict[str, bytes] = {}
    seen_folders: dict[str, str] = {}
    for purpose, record in remotes.items():
        check(isinstance(purpose, str) and isinstance(record, dict), "drive_config")
        ini = _remote_record_to_ini(purpose, record)
        fid = str(record["root_folder_id"])
        check(fid not in seen_folders, "drive_folder")
        seen_folders[fid] = purpose
        normalized[purpose] = ini
    # Research dispatcher requires either all 3 restricted roles or none.
    research_roles = {"research-dev", "research-in", "research-out"}
    present_research = set(normalized) & research_roles
    check(not present_research or present_research == research_roles, "drive_config")
    return normalized


def import_rclone_payload(raw: str) -> dict[str, Any]:
    """Accept either versioned fertile-rclone-migration.v1 JSON or native single-section rclone.conf."""
    check(isinstance(raw, str) and 0 < len(raw) <= 65536, "drive_config")
    stripped = raw.lstrip()
    if stripped.startswith("{"):
        if is_google_oauth_client_json(raw):
            raise Refused(
                "google_oauth_client_json",
                details=[
                    {
                        "field": "profile",
                        "label": "Google Drive 连接文件",
                        "reason": "检测到 Google Cloud OAuth 客户端凭据（installed/web JSON），它缺少用户 OAuth 授权令牌（refresh_token）与根目录 ID（root_folder_id）。",
                        "suggestion": "请从老机「下载当前 rclone 配置」导出 Fertile 连接 JSON，或上传已通过 rclone authorize 完成授权的单段 rclone.conf。",
                    }
                ],
            )
        remotes = parse_migration_rclone_json(raw)
        return {
            "format": "fertile_json_v1",
            "remotes": remotes,
            "purposes": sorted(remotes),
        }
    setup_ini = profile(raw, "setup")
    return {
        "format": "rclone_conf",
        "remotes": {"setup": setup_ini},
        "purposes": ["setup"],
    }


def export_migration_rclone_json(config: Any) -> dict[str, Any]:
    """Export active whitelisted Drive connections only. Never includes business keys, IBKR/SMTP secrets, or age keys."""
    setup_path = config.directory / "setup-rclone.conf"
    check(os.path.lexists(setup_path), "drive")
    remotes: dict[str, dict[str, Any]] = {
        "setup": parse_rclone_section_dict(read(setup_path, 32768).decode(), "setup")
    }
    strategies_path = config.directory / "paper-strategies.conf"
    if os.path.lexists(strategies_path):
        try:
            remotes["strategies"] = parse_rclone_section_dict(
                read(strategies_path, 32768).decode(), "strategies"
            )
        except (OSError, ValueError, Refused):
            pass
    research_path = config.directory / "research-dispatcher-rclone.conf"
    if os.path.lexists(research_path):
        try:
            research_remotes = parse_rclone_multi_sections(
                read(research_path, 49152).decode(),
                ("research-dev", "research-in", "research-out"),
            )
            if set(research_remotes) == {"research-dev", "research-in", "research-out"}:
                remotes.update(research_remotes)
        except (OSError, ValueError, Refused):
            pass
    return {
        "schema": MIGRATION_RCLONE_SCHEMA,
        "version": MIGRATION_RCLONE_VERSION,
        "exported_at": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
        "warning": "此文件包含可访问 Google Drive 的 OAuth 刷新令牌，请单独安全保管，勿放入 age 备份、普通配置或公共位置。",
        "remotes": remotes,
    }


def folder_id(raw):
    normalized = profile(raw.decode(), "setup")
    return next(line for line in normalized.splitlines() if line.startswith(b"root_folder_id = "))


def cipher(password, salt):
    from cryptography.hazmat.primitives.ciphers.aead import AESGCM

    check(type(password) is str and 16 <= len(password.strip()) <= 512, "password")
    key = hashlib.scrypt(
        password.encode(), salt=salt, n=2**17, r=8, p=1, maxmem=256 * 1024**2, dklen=32
    )
    return AESGCM(key)


def snapshot_payload(values):
    """Measure the exact UTF-8 envelope plus the salt, nonce and authentication tag."""
    payload = json.dumps({"version": 1, "values": values}, ensure_ascii=False).encode()
    check(len(HEADER) + 16 + 12 + 16 + len(payload) <= LIMIT, "snapshot_size")
    return payload


def seal(name, values, password):
    payload = snapshot_payload(values)
    salt, nonce = os.urandom(16), os.urandom(12)
    return (
        HEADER
        + salt
        + nonce
        + cipher(password, salt).encrypt(nonce, payload, HEADER + name.encode())
    )


def unseal(name, blob, password):
    from cryptography.exceptions import InvalidTag

    check(blob.startswith(HEADER) and 44 + len(HEADER) <= len(blob) <= LIMIT, "snapshot")
    raw = blob[len(HEADER) :]
    try:
        data = decode(
            cipher(password, raw[:16]).decrypt(raw[16:28], raw[28:], HEADER + name.encode())
        )
    except InvalidTag:
        raise Refused("snapshot") from None
    fields(data, "version", "values")
    check(type(data["version"]) is int and data["version"] == 1, "snapshot")
    return data["values"]


class Drive:
    def __init__(self, config):
        self.config = config
        self.path = config.directory / "setup-rclone.conf"
        self._paths: dict[str, str] = {}

    def run(self, *args, body=b"", candidate=None):
        original = read(self.path) if candidate is None else candidate
        normalized = profile(original.decode(), "setup")
        with tempfile.TemporaryDirectory(dir=self.config.directory) as temp:
            path = Path(temp) / "rclone.conf"
            write(path, normalized)
            try:
                result = subprocess.run(
                    [
                        "/usr/bin/rclone",
                        "--config",
                        path,
                        "--retries",
                        "1",
                        "--low-level-retries",
                        "1",
                        "--timeout",
                        "15s",
                        "--contimeout",
                        "8s",
                        *args,
                    ],
                    input=body,
                    stdout=subprocess.PIPE,
                    stderr=subprocess.PIPE,
                    env={"PATH": "/usr/bin:/bin", "HOME": temp, "LANG": "C.UTF-8"},
                    timeout=35,
                    check=True,
                )
            except subprocess.CalledProcessError as exc:
                err_text = (exc.stderr or b"")[:4096].decode("utf-8", errors="ignore").lower()
                if any(
                    tok in err_text
                    for tok in (
                        "invalid_grant",
                        "token has been expired or revoked",
                        "oauth2: cannot fetch token",
                        "unauthorized",
                        "401",
                    )
                ):
                    raise Refused("oauth_revoked") from None
                if any(
                    tok in err_text
                    for tok in (
                        "insufficient permissions",
                        "insufficientpermissions",
                        "permission_denied",
                        "permission denied",
                        "forbidden",
                        "403",
                    )
                ):
                    raise Refused("drive_permission_denied") from None
                raise Refused("drive") from None
            except (OSError, subprocess.SubprocessError):
                raise Refused("drive") from None
            refreshed = profile(read(path).decode(), "setup")
            if candidate is not None or refreshed != normalized:
                write(self.path, refreshed)
            return result.stdout

    def listing(self, candidate=None):
        raw = self.run(
            "lsf",
            "setup:",
            "--files-only",
            "--max-depth",
            "2",
            "--include",
            "/fertile-v1-*.bin",
            "--include",
            "/config/fertile-v1-*.bin",
            "--include",
            "/data/fertile-v1-*.bin",
            candidate=candidate,
        )
        check(len(raw) <= LIST_LIMIT, "drive")
        rows = raw.decode().splitlines()
        locations: dict[str, str] = {}
        for item in rows:
            match = SNAPSHOT_PATH.fullmatch(item)
            check(match is not None and match[1] not in locations, "drive")
            assert match is not None
            locations[match[1]] = item
        self._paths = locations
        return sorted(locations, reverse=True)

    def get(self, name):
        check(isinstance(name, str) and NAME.fullmatch(name), "snapshot")
        target = self._paths.get(name, name)
        raw = self.run("cat", "setup:" + target, "--count", str(LIMIT + 1))
        check(len(raw) <= LIMIT, "snapshot")
        return raw

    def backup(self, password):
        stamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
        name = f"fertile-v1-{stamp}-{secrets.token_hex(12)}.bin"
        blob = seal(name, self.config.export(), password)
        check(len(blob) <= LIMIT, "snapshot")
        self.run("rcat", "setup:" + name, "--immutable", body=blob)
        self._paths[name] = name
        check(self.get(name) == blob, "drive")
        return name

    def preview(self, name, password):
        check(isinstance(name, str) and NAME.fullmatch(name) and name in self.listing(), "snapshot")
        blob = self.get(name)
        values = unseal(name, blob, password)
        if type(values) is dict and "production" in values:
            from production_policy import persisted

            values["production"] = persisted(values["production"])
        self.config.validate(values)
        if values.get("production", {}).get("drive_colab_enabled"):
            # A snapshot transfers bindings, never authority to run code or spend
            # a research account's quota. The new host must opt in explicitly.
            values["production"].update(drive_colab_enabled=False, approved_research_data=False)
        production = values.get("production", {})
        for key in ("data_only_enabled", "data_only_feedback", "data_only_new_history"):
            if key in production:
                production[key] = False
        for key in (
            "market_requests_enabled",
            "market_requests_feedback",
            "market_requests_new_history",
        ):
            if key in production:
                production[key] = False
        return values, hashlib.sha256(blob).hexdigest()
