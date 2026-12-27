"""One independently authorized Drive folder. Only immutable summary objects are sent."""

from datetime import datetime, timezone
import hashlib
import json
import os
from pathlib import Path
import re
import subprocess
import tempfile

from diagnostic_events import encoded, require, secure_dir
from host_config import read, write
from host_drive import profile

LIMIT = 512 * 1024
KEY = re.compile(
    r"system-observations/(hourly|daily|incidents|manifests)/[0-9]{8}/[a-f0-9]{32}-[0-9]{1,15}-[a-f0-9]{64}\.json"
)


def sha(data):
    return hashlib.sha256(data).hexdigest()


def object_key(kind, sender, at, digest):
    day = datetime.fromtimestamp(at // 1000, timezone.utc).strftime("%Y%m%d")
    key = f"system-observations/{kind}/{day}/{sender}-{at}-{digest}.json"
    require(KEY.fullmatch(key))
    return key


def credentials(directory):
    secure_dir(directory)
    raw = read(directory / "observations-rclone.conf", 32768)
    require(raw.splitlines()[0] == b"[observations]", "invalid_profile")
    normalized = profile(raw.decode(), "setup").replace(b"[setup]", b"[observations]", 1)
    settings = dict(line.split(" = ", 1) for line in normalized.decode().splitlines()[1:])
    require(settings.get("scope") == "drive.file", "invalid_scope")
    folder = settings["root_folder_id"]
    refresh = json.loads(settings["token"])["refresh_token"]
    # Reject known collisions locally. Never give these other files to rclone.
    for name in (
        "setup-rclone.conf",
        "paper-strategies.conf",
        "diagnostics-rclone.conf",
        "backup-rclone.conf",
        "production.json",
        "production/history.conf",
        "research-in.conf",
        "research-out.conf",
        "dev.conf",
        "holdout.conf",
    ):
        path = directory / name
        if os.path.lexists(path):
            other = read(path, 1024 * 1024)
            require(
                folder.encode() not in other and refresh.encode() not in other, "overlapping_grants"
            )
    return normalized, sha(folder.encode())


class Drive:
    def __init__(self, root):
        self.directory = root / "secrets"
        _, self.scope = credentials(self.directory)

    def run(self, *args, body=None, allow_missing=False):
        original, scope = credentials(self.directory)
        require(scope == self.scope, "destination_changed")
        with tempfile.TemporaryDirectory(dir=self.directory) as temp:
            config = Path(temp) / "observations-rclone.conf"
            write(config, original)
            result = subprocess.run(
                [
                    "/usr/bin/rclone",
                    "--config",
                    config,
                    "--drive-skip-shortcuts",
                    "--retries",
                    "1",
                    "--low-level-retries",
                    "1",
                    "--timeout",
                    "10s",
                    "--contimeout",
                    "5s",
                    "--bwlimit",
                    "256k",
                    *args,
                ],
                input=body or b"",
                env={"PATH": "/usr/bin:/bin", "HOME": temp, "LANG": "C.UTF-8"},
                stdout=subprocess.PIPE,
                stderr=subprocess.DEVNULL,
                timeout=25,
            )
            refreshed, updated = credentials(Path(temp))
            require(updated == scope, "destination_changed")
            if refreshed != original:
                require(credentials(self.directory)[0] == original, "changed_profile")
                write(self.directory / "observations-rclone.conf", refreshed)
            if allow_missing and result.returncode in (3, 4):
                return None
            require(result.returncode == 0, "drive_unavailable")
            return result.stdout

    def get(self, key):
        require(KEY.fullmatch(key))
        parent, name = key.rsplit("/", 1)
        listing = self.run(
            "lsf",
            "observations:" + parent,
            "--max-depth",
            "1",
            "--files-only",
            "--include",
            "/" + name,
            allow_missing=True,
        )
        if not listing:
            return None
        require(listing.splitlines() == [name.encode()], "ambiguous_object")
        return self.run("cat", "observations:" + key, "--count", str(LIMIT + 1))

    def put(self, key, data):
        require(KEY.fullmatch(key) and 0 < len(data) <= LIMIT and key.endswith(sha(data) + ".json"))
        self.run("rcat", "--immutable", "observations:" + key, body=data)


def verified(remote, key, data):
    prior = remote.get(key)
    if prior is None:
        remote.put(key, data)
        prior = remote.get(key)
    require(prior == data, "integrity")


def deliver(remote, sender, kind, at, digest, data):
    require(
        kind in ("hourly", "daily", "incidents") and sha(data) == digest and len(data) <= LIMIT,
        "integrity",
    )
    key = object_key(kind, sender, at, digest)
    verified(remote, key, data)
    manifest = encoded(
        dict(
            schema="fertile.observation-manifest.v1",
            key=key,
            size=len(data),
            sha256=digest,
            at_ms=at,
        )
    )
    verified(remote, object_key("manifests", sender, at, sha(manifest)), manifest)
    return key
