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

from host_config import Refused, check, decode, fields, read, write

NAME = re.compile(r"fertile-v1-[0-9]{8}T[0-9]{6}Z-[a-f0-9]{24}\.bin")
SNAPSHOT_PATH = re.compile(
    r"(?:(?:config|data)/)?(fertile-v1-[0-9]{8}T[0-9]{6}Z-[a-f0-9]{24}\.bin)"
)
LIMIT = 128 * 1024
LIST_LIMIT = 1024 * 1024
HEADER = b"fertile-setup-v1\0"


def profile(raw, name):
    """Reconstruct a minimal file. Never hand an uploaded rclone config to rclone."""
    check(name in ("setup", "strategies") and 0 < len(raw) <= 32768, "drive_config")
    lines = [line for line in raw.splitlines() if line.strip() and not line.startswith(("#", ";"))]
    check(lines and re.fullmatch(r"\[[A-Za-z0-9_-]{1,64}\]", lines.pop(0)), "drive_config")
    values = {}
    for line in lines:
        key, eq, value = line.partition("=")
        key = key.rstrip()
        value = value.strip()
        check(
            eq
            and key
            in {
                "type",
                "root_folder_id",
                "scope",
                "token",
                "client_id",
                "client_secret",
                "team_drive",
            }
            and key not in values
            and (value == "" if key == "team_drive" else bool(value))
            and value.isascii()
            and value.isprintable(),
            "drive_config",
        )
        values[key] = value
    # rclone config can record an empty Shared Drive choice for a private Drive.
    values.pop("team_drive", None)
    check(
        values.get("type") == "drive"
        and re.fullmatch(r"[\w-]{10,160}", values.get("root_folder_id", ""))
        and values.get("scope", "drive") in ("drive", "drive.file", "drive.readonly"),
        "drive_config",
    )
    check(("client_id" in values) == ("client_secret" in values), "drive_config")
    token = decode(values.get("token", "{}"))
    check(
        token.keys() <= {"access_token", "refresh_token", "expiry", "expires_in", "token_type"}
        and token.get("token_type", "Bearer") == "Bearer"
        and all(
            isinstance(token.get(k), str) and re.fullmatch(r"[A-Za-z0-9._~+/=-]{1,8192}", token[k])
            for k in ("access_token", "refresh_token")
        ),
        "drive_config",
    )
    values["token"] = json.dumps(token, separators=(",", ":"))
    return (f"[{name}]\n" + "".join(f"{k} = {v}\n" for k, v in values.items())).encode()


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
                    stderr=subprocess.DEVNULL,
                    env={"PATH": "/usr/bin:/bin", "HOME": temp, "LANG": "C.UTF-8"},
                    timeout=35,
                    check=True,
                )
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
