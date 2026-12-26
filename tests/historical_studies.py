"""Private, synthetic pre-Drive histories for disposable tests only.

Seed the pinned schema once, outside the application. All decoding, journal
replay and report checks use the installed Finance reader.
"""

from contextlib import closing
from hashlib import sha256
import json
import os
from pathlib import Path
import sqlite3
import stat
import subprocess
import tempfile
import time


class HistoricalStudies:
    def __init__(self, release, root):
        self.release = release
        self.root = root
        folder = root / "research-v2"
        folder.mkdir(mode=0o700, exist_ok=True)
        info = folder.lstat()
        if (
            folder.resolve(strict=True) != folder
            or info.st_uid != os.getuid()
            or stat.S_IMODE(info.st_mode) != 0o700
            or any(folder.iterdir())
        ):
            raise ValueError("expected an empty private test inbox")
        self.path = folder / "requests.sqlite"
        self.path.touch(mode=0o600, exist_ok=False)
        schema = release / "finance/sql/research-requests.sql"
        with closing(sqlite3.connect(self.path)) as db:
            db.executescript(schema.read_text(encoding="utf-8"))

    @classmethod
    def inspect(cls, release, root, document):
        # A separate, throwaway history lets Rust compile each template without
        # introducing any entries in the inbox under test.
        with tempfile.TemporaryDirectory(dir=root.parent) as tmp:
            return cls(release, Path(tmp)).seed(document)["plan"]

    def reader(self, op="list", payload=None):
        return subprocess.run(
            [self.release / "bin/finance-api", "research", op, self.root],
            input=b"" if payload is None else json.dumps(payload).encode(),
            capture_output=True,
            env={"PATH": os.defpath, "LANG": "C.UTF-8"},
            timeout=15,
        )

    def read(self):
        result = self.reader()
        result.check_returncode()
        return json.loads(result.stdout)

    def verify_closed(self, document, key):
        before = self.read()
        change = dict(digest=key, expected_revision=0, action="pause", value=0)
        for op, payload in (
            ("register", document),
            ("preview", document),
            ("control", change),
        ):
            result = self.reader(op, payload)
            if (
                result.returncode == 0
                or result.stdout
                or b"usage:" not in result.stderr
            ):
                raise AssertionError("obsolete Finance CLI operation was accepted")
        if self.read() != before:
            raise AssertionError("read-only probe changed a historical record")

    def record(self, key):
        (entry,) = (
            item for item in self.read()["items"] if item["plan"]["digest"] == key
        )
        return entry

    def seed(self, document):
        spec = json.loads(document["content"])
        canonical = json.dumps(
            spec, separators=(",", ":"), sort_keys=True, allow_nan=False
        )
        key = sha256(canonical.encode()).hexdigest()
        with closing(sqlite3.connect(self.path)) as db, db:
            db.execute(
                "INSERT INTO requests(digest,research_id,version,canonical,created) VALUES(?,?,?,?,?)",
                (
                    key,
                    spec["research_id"],
                    spec["version"],
                    canonical,
                    int(time.time()),
                ),
            )
        return self.record(key)

    def append(self, change, *, invalid=False):
        revision = change["expected_revision"] + 1
        key = change["digest"]
        with closing(sqlite3.connect(self.path)) as db, db:
            db.execute("PRAGMA foreign_keys=ON")
            db.execute(
                "INSERT INTO controls(digest,revision,action,value,created) VALUES(?,?,?,?,?)",
                (
                    key,
                    revision,
                    change["action"],
                    change.get("value", 0),
                    int(time.time()),
                ),
            )
        if invalid:
            # Exercise the actual reader on a corrupted suffix and then restore
            # the fixture. The mirror under production control is never opened.
            try:
                result = self.reader()
                if (
                    not result.returncode
                    or result.stdout
                    or b"study_" not in result.stderr
                ):
                    raise AssertionError("invalid historical control accepted")
            finally:
                with closing(sqlite3.connect(self.path)) as db, db:
                    db.execute(
                        "DELETE FROM controls WHERE digest=? AND revision=?",
                        (key, revision),
                    )
            return self.record(key)
        entry = self.record(key)
        if entry["revision"] != revision:
            raise AssertionError("historical control revision was lost")
        return entry
