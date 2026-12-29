"""Snapshot and restore the cloud-box database, published catalog and application state."""

import argparse
from contextlib import ExitStack, closing, contextmanager
from datetime import date, datetime, timezone
import errno
import fcntl
import hashlib
import json
import os
from pathlib import Path
import re
import shutil
import sqlite3
import stat
import subprocess
import sys
import tempfile
import time
from typing import TypedDict
import uuid

from backup_postgres import external_settings
from backup_wal import WAL_ROOT, check_local_wal, copy_local_wal
from runtime_root import market_data, read_settings as runtime_settings, research_root, resolve_root

STAMP = "%Y%m%dT%H%M%S.%fZ"
BASE_TREES = {"finance-state", "config", "catalog"}
ALLOWED_TREES = {*BASE_TREES, "research"}
SIDECARS = ("-wal", "-shm", "-journal")
BACKUP_SETTINGS = {
    "FERTILE_BACKUP_CATALOG",
    "FERTILE_BACKUP_HISTORICAL_SOURCES",
    "FERTILE_BACKUP_DAYS",
    "FERTILE_BACKUP_WEEKS",
    "FERTILE_BACKUP_REMOTE",
    "FERTILE_BACKUP_RCLONE",
    "FERTILE_BACKUP_AGE",
    "FERTILE_BACKUP_WAL_BIN",
    "FERTILE_BACKUP_WAL_PRODUCTS",
    "FERTILE_BACKUP_JOURNAL_COPY",
}
F3_TREES = {"finance-state": {"market-wal", "market-projection"}, "catalog": {"market-events"}}
HISTORICAL_GENERATION = re.compile(r"generation-[0-9a-f]{32}")
HISTORICAL_POINTER = "current.json"
TRADE_ARCHIVE = "binance-spot-trades"
BAR_ARCHIVES = {"ibkr-minute", "binance", "hyperliquid"}
RESEARCH_METADATA = {"dataset.json"}
# Detection only. These names must never grant capture or activation permission.
RETIRED_HISTORY = {"yahoo", "yahoo-daily"}
IB_GATEWAY_STATE_DIRS = ("data/ibgateway", "data/ibgateway-live")
RESEARCH_CONTROLS = {"research-v2", "drive-colab"}
PRIVATE_RUNTIME_DIRS = {
    *RESEARCH_CONTROLS,
    "private-accounts",
    "private-subaccounts",
    "private-diagnostics",
    "market-radar",
    "private-strategies",
    "admission-v1",
}


def check_backup_path(path):
    # A former data root can be nested in the current one. Never include
    # its private files or replace them during an in-place restore.
    require(
        PRIVATE_RUNTIME_DIRS.isdisjoint(path.parts),
        "backup path overlaps a private account or diagnostic directory, market radar, strategy cache, research inbox or Drive coordinator",
    )


def utc_stamp():
    return datetime.now(timezone.utc).strftime(STAMP)


def require(condition, message):
    if not condition:
        raise ValueError(message)


def valid_database(name):
    return (
        isinstance(name, str)
        and re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]{0,62}", name)
        and name not in {"postgres", "template0", "template1"}
    )


def sync_dir(path):
    fd = os.open(path, os.O_RDONLY | os.O_DIRECTORY)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


def raise_walk_error(error: OSError):
    raise error


def sync_tree(root):
    for parent, _, names in os.walk(root, topdown=False, onerror=raise_walk_error):
        for name in names:
            with (Path(parent) / name).open("rb") as handle:
                os.fsync(handle.fileno())
        sync_dir(parent)


def atomic_json(path, content):
    with tempfile.NamedTemporaryFile(mode="w", dir=path.parent, delete=False) as f:
        temp = Path(f.name)
        json.dump(content, f, sort_keys=True)
        f.write("\n")
        f.flush()
        os.fsync(f.fileno())
    temp.replace(path)
    sync_dir(path.parent)


def backup_settings(root):
    settings = runtime_settings(root / "config/backup.conf")
    require(settings.keys() <= BACKUP_SETTINGS, "unknown config/backup.conf key")
    return {**settings, **{key: os.environ[key] for key in BACKUP_SETTINGS if key in os.environ}}


def backup_runtime_settings(root, overrides):
    return {**runtime_settings(root / "config/runtime.env"), **overrides, **os.environ}


def backup_locations(root, settings, *, restoring=False):
    source, data = market_data(root, settings)
    require(restoring or data.is_dir(), "active data root is missing")
    research = research_root(root, data, settings)
    data = data.resolve()
    catalog = Path(settings.get("FERTILE_BACKUP_CATALOG", data / "catalog"))
    for tree in (catalog, research, data / "finance-state", root / "config"):
        check_backup_path(tree.resolve())
    gateway_state = [(root / name).resolve() for name in IB_GATEWAY_STATE_DIRS]
    require(
        all(
            not overlaps(tree.resolve(), state)
            for tree in (catalog, research, data / "finance-state")
            for state in gateway_state
        ),
        "backup source overlaps private IB Gateway state",
    )
    return source, data, catalog, research


class Box:
    def __init__(self, interrupted=None, *, restoring=False, quiet=False, monitor_root=None):
        self.root = (monitor_root or resolve_root()).resolve(strict=True)
        self.config = self.root / "config"
        overrides = backup_settings(self.root)
        settings = backup_runtime_settings(self.root, overrides)
        if interrupted:
            settings.update(interrupted["location"])
        self.fds = []
        self.quiet = quiet
        self.source, self.data, self.catalog, self.research = backup_locations(
            self.root, settings, restoring=restoring or monitor_root is not None
        )
        self.backups = self.root / "backups"
        self.run = self.root / "run"
        self.trees = {
            "finance-state": self.data / "finance-state",
            "catalog": self.catalog,
            "config": self.config,
            "research": self.research,
        }
        roots = [self.backups, self.root / "secrets", self.run, *self.trees.values()]
        for path in roots:
            require(path.is_absolute() and path == path.resolve(), f"unsafe directory: {path}")
            require(
                all(not q.is_relative_to(path) for q in roots if q != path)
                and roots.count(path) == 1,
                "overlapping application and backup directories",
            )
        external = {}
        if not restoring and (web_file := os.environ.get("FERTILE_BACKUP_WEB_ENV")):
            external = external_settings(
                self.root,
                web_file,
                os.environ.get("FERTILE_BACKUP_DATABASE_ID"),
                settings.get("FERTILE_POSTGRES_PORT", "5432"),
            )
            settings.update(external)
        self.db = settings.get("PGDATABASE", settings.get("FERTILE_WEB_DATABASE", "web"))
        if not restoring or interrupted is not None:
            require(valid_database(self.db), "invalid application database")
        self.pg = dict(
            {
                key: value
                for key, value in os.environ.items()
                if not external or not key.startswith("PG")
            },
            LC_ALL="C",
            PGHOST=settings.get("PGHOST", str(self.run / "postgres")),
            PGPORT=settings.get("PGPORT", settings.get("FERTILE_POSTGRES_PORT", "5432")),
            PGCONNECT_TIMEOUT=settings.get("PGCONNECT_TIMEOUT", "5"),
        )
        self.pg.update(external)
        self.days = int(settings.get("FERTILE_BACKUP_DAYS", 7))
        self.weeks = int(settings.get("FERTILE_BACKUP_WEEKS", 4))
        require(self.days >= 1 and self.weeks >= 0, "retention requires days>=1 and weeks>=0")
        self.wal_bin = overrides.get("FERTILE_BACKUP_WAL_BIN")
        require(
            not self.wal_bin or Path(self.wal_bin).is_absolute(),
            "FERTILE_BACKUP_WAL_BIN must be absolute",
        )
        self.wal_products = overrides.get("FERTILE_BACKUP_WAL_PRODUCTS")
        self.historical_sources = {
            name.strip()
            for name in overrides.get("FERTILE_BACKUP_HISTORICAL_SOURCES", "").split(",")
            if name.strip()
        }
        require(
            self.historical_sources <= BAR_ARCHIVES | {TRADE_ARCHIVE},
            "unknown FERTILE_BACKUP_HISTORICAL_SOURCES entry",
        )

    def snapshot_id(self):
        identity = [
            self.source,
            str(self.data),
            str(self.catalog),
            str(self.research),
            self.pg["PGHOST"],
            self.pg["PGPORT"],
            self.db,
        ]
        return hashlib.sha256(json.dumps(identity).encode()).hexdigest()

    def command(self, *args, input_data=None, text=True):
        output = subprocess.run(
            args,
            input=input_data,
            env=self.pg,
            check=True,
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL if self.quiet else None,
            text=text,
            pass_fds=self.fds,
        ).stdout
        return output.strip() if text else output

    def sql(self, sql, database="postgres"):
        return self.command(
            "psql", "-XqAt", "--set", "ON_ERROR_STOP=1", "--dbname", database, input_data=sql
        )

    def exists(self, db):
        return self.sql(f"SELECT EXISTS(SELECT FROM pg_database WHERE datname='{db}')") == "t"

    def select_targets(self, data, database, research):
        require(valid_database(database), "invalid --target-database")
        require(
            data.is_absolute()
            and data == data.resolve()
            and data.parent.is_dir()
            and (not data.exists() or data.is_dir()),
            "--target-data-root must be an absolute concrete directory with an existing parent",
        )
        check_backup_path(data)
        if research is not None:
            check_backup_path(research)
        require(not self.root.is_relative_to(data), "restore target overlaps FERTILE_ROOT")
        protected = [
            (self.root / name).resolve()
            for name in (
                "config",
                "secrets",
                "run",
                "backups",
                "releases",
                "current",
                "tools",
                "logs",
                "data/postgres",
                *IB_GATEWAY_STATE_DIRS,
            )
        ]
        require(
            all(not data.is_relative_to(path) for path in protected),
            "restore target is a protected directory",
        )
        active = (self.data, self.catalog, self.research)
        if data != self.data:
            require(
                all(not overlaps(data, path) for path in [*protected, *active]),
                "restore target overlaps an active or protected directory",
            )
        if research is not None:
            require(
                research.is_relative_to(self.root / "data/research") and research.parent.is_dir(),
                "--target-research-root must be within fertile data/research with an existing parent",
            )
            require(
                not overlaps(research, self.research)
                or data == self.data
                and research == self.research,
                "restore research target overlaps the active research catalog",
            )
            if data != self.data:
                require(
                    all(not overlaps(research, path) for path in active),
                    "restore research target overlaps an active directory",
                )
        self.data = data
        self.catalog = data / "catalog"
        self.research = research if research is not None else data / "research"
        self.db = database
        self.trees = {
            "finance-state": data / "finance-state",
            "catalog": self.catalog,
            "research": self.research,
        }
        for key, path in self.trees.items():
            require(
                path == path.resolve()
                and (not path.exists() or path.is_dir())
                and all(not overlaps(path, other) for other in protected)
                and all(
                    not overlaps(path, other) for name, other in self.trees.items() if name != key
                ),
                f"unsafe restore destination: {path}",
            )


def overlaps(path, other):
    return path.is_relative_to(other) or other.is_relative_to(path)


@contextmanager
def locked(path, mode=fcntl.LOCK_EX):
    path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    with path.open("a") as handle:
        fcntl.flock(handle, mode)
        yield handle.fileno()


def digest(path):
    with path.open("rb") as f:
        return hashlib.file_digest(f, "sha256").hexdigest()


def secret_name(name):
    lower = name.lower()
    return (
        lower.startswith((".env", ".pgpass"))
        or lower in {"secrets", ".cloudflared"}
        or any(
            word in lower
            for word in ("credential", "private_key", "private-key", "password", "secret")
        )
        or lower.endswith((".env", ".pem", ".key", ".p12", ".pfx"))
        and lower != "runtime.env"
    )


def retired_dataset(path):
    if (path / "yahoo-lineage.json").exists():
        return True
    manifest = path / "dataset.json"
    if not manifest.exists():
        return False
    require(not manifest.is_symlink() and manifest.is_file(), "unsafe research manifest")
    return b"yahoo" in manifest.read_bytes().lower()


def has_retired_payload(tree, kind):
    if kind in {"catalog", "finance-state"}:
        return any(os.path.lexists(tree / "historical" / name) for name in RETIRED_HISTORY)
    if kind == "research" and tree.exists():
        return any(
            retired_dataset(path)
            for path in tree.iterdir()
            if path.name not in RESEARCH_CONTROLS and not path.is_symlink() and path.is_dir()
        )
    return False


def payload_files(tree, kind, *, remote=False):
    check_backup_path(tree)
    require(stat.S_ISDIR(tree.lstat().st_mode), f"invalid {kind} root: {tree}")
    for folder, dirs, names in os.walk(tree, onerror=raise_walk_error):
        base = Path(folder)
        dirs.sort()
        for name in dirs.copy():
            path = base / name
            # Never walk the private ledgers or their staged plaintext partitions.
            # Restore still protects the whole directory.
            if kind == "research" and base == tree and name in RESEARCH_CONTROLS:
                require(not path.is_symlink(), "symlink found in research")
                dirs.remove(name)
                continue
            check_backup_path(path)
            if kind == "finance-state" and base == tree / "historical" and name in RETIRED_HISTORY:
                require(not path.is_symlink(), "unsafe retired scan state")
                dirs.remove(name)
            elif (
                kind == "research"
                and base == tree
                and not name.startswith(".")
                and not path.is_symlink()
                and retired_dataset(path)
            ):
                dirs.remove(name)
            elif kind == "catalog" and path == tree / "historical":
                # Capture versioned series separately, under their publication locks.
                dirs.remove(name)
            elif (
                base == tree
                and name in F3_TREES.get(kind, ())
                or secret_name(name)
                or name.startswith(("run-", "."))
                and kind == "finance-state"
                or path == tree / ".finance-collector/active"
                and kind == "catalog"
                or kind == "research"
                and name.startswith(".")
            ):
                dirs.remove(name)
            else:
                require(not path.is_symlink(), f"symlink found in {kind}")
        for name in sorted(names):
            path = base / name
            rel = path.relative_to(tree)
            if (
                base == tree
                and name in F3_TREES.get(kind, ())
                or name.endswith(".lock")
                or secret_name(name)
                or name.startswith(".")
                and kind == "finance-state"
            ):
                continue
            if (
                kind == "catalog"
                and path.suffix != ".parquet"
                and rel.as_posix() != ".finance-collector/source.json"
            ):
                continue
            if (
                kind == "research"
                and path.suffix != ".parquet"
                and not (len(rel.parts) == 2 and name in RESEARCH_METADATA)
            ):
                continue
            if kind == "finance-state" and name.endswith(SIDECARS):
                continue
            require(path.is_file() and not path.is_symlink(), f"unexpected file in {kind}: {rel}")
            yield rel


def copy_sqlite(src, dst):
    with (
        closing(sqlite3.connect(src.as_uri() + "?mode=ro", uri=True)) as db,
        closing(sqlite3.connect(dst)) as copy,
    ):
        deadline = time.monotonic() + 300
        least_pages = float("inf")

        def progress(_status, remaining, _total):
            nonlocal least_pages, deadline
            if remaining < least_pages:
                least_pages = remaining
                deadline = time.monotonic() + 300
            require(time.monotonic() < deadline, "SQLite backup has stalled for five minutes")

        db.backup(copy, pages=1024, progress=progress, sleep=0.1)
        require(copy.execute("PRAGMA quick_check").fetchall() == [("ok",)], "SQLite check failed")
        copy.execute("PRAGMA journal_mode=DELETE").fetchone()


class ParquetReuse:
    """Remember only links whose bytes matched a published source in this capture."""

    def __init__(self, previous: Path):
        self.previous = previous
        self.linked: dict[Path, tuple[os.stat_result, str]] = {}

    def link(self, source: Path, target: Path, relative: Path) -> bool:
        old = self.previous / relative
        try:
            prior = old.lstat()
        except FileNotFoundError:
            return False
        if not stat.S_ISREG(prior.st_mode) or prior.st_size != source.stat().st_size:
            return False
        try:
            os.link(old, target, follow_symlinks=False)
        except OSError as error:
            # Sharing an inode is optional. Never write through an existing link.
            if error.errno in (errno.EXDEV, errno.EMLINK):
                return False
            raise

        # Hash the staged inode itself. Neither names nor a previous manifest
        # establish equality, even when file sizes and timestamps match.
        linked = target.lstat()
        require(os.path.samestat(prior, linked), "previous Parquet changed during capture")
        checksum = digest(source)
        if digest(target) != checksum:
            target.unlink()
            return False
        self.linked[target] = linked, checksum
        return True

    def checksum(self, path: Path) -> str:
        match = self.linked.pop(path, None)
        if match is None:
            return digest(path)
        before, expected = match
        after = path.lstat()
        if not (
            os.path.samestat(before, after)
            and before.st_size == after.st_size
            and before.st_mtime_ns == after.st_mtime_ns
            and before.st_ctime_ns == after.st_ctime_ns
        ):
            require(digest(path) == expected, "linked Parquet changed during capture")
        return expected


def copy_payload_file(src, dst, kind, reuse, rel):
    source, target = src / rel, dst / rel
    # A second name in a permitted tree could expose a private object.
    # Parquet reuse links two snapshots, never the live source checked here.
    info = source.lstat()
    require(
        stat.S_ISREG(info.st_mode) and info.st_nlink == 1,
        "unexpected file or hard link in backup source",
    )
    target.parent.mkdir(parents=True, exist_ok=True)
    if kind == "finance-state" and source.suffix in (".db", ".sqlite", ".sqlite3"):
        copy_sqlite(source, target)
        return
    if (
        kind in {"catalog", "research"}
        and reuse
        and rel.suffix == ".parquet"
        and reuse.link(source, target, Path(kind) / rel)
    ):
        return
    shutil.copyfile(source, target)


def historical_generation(series, name):
    require(
        isinstance(name, str) and HISTORICAL_GENERATION.fullmatch(name),
        "invalid historical generation pointer",
    )
    generation = series / name
    require(
        generation.is_dir() and not generation.is_symlink(),
        "missing concrete historical generation",
    )
    manifest = generation / "dataset.json"
    require(manifest.is_file() and not manifest.is_symlink(), "missing historical dataset.json")
    metadata = json.loads(manifest.read_bytes())
    require(
        isinstance(metadata, dict)
        and (metadata.get("schema"), metadata.get("source"), metadata.get("series_id"))
        == (1, series.parent.name, series.name),
        "historical catalog provenance does not match its path",
    )
    return generation


def history_lock(series):
    source = series.parent.name
    if source == TRADE_ARCHIVE:
        return series / ".writer.lock"
    if source in BAR_ARCHIVES:
        private = series / ".finance-collector"
        require(not private.is_symlink(), "unsafe historical bar directory")
        return private / "writer.lock"
    return series / ".lock"


def copy_trade_days(src, dst, reuse, series):
    for item in sorted(series.iterdir()):
        if item.name in {".writer.lock", ".staging"}:
            continue
        require(
            item.suffix == ".parquet"
            and date.fromisoformat(item.stem).isoformat() == item.stem
            and stat.S_ISREG(item.lstat().st_mode),
            "invalid historical trade archive member",
        )
        copy_payload_file(src, dst, "catalog", reuse, item.relative_to(src))


def copy_historical_catalog(src, dst, reuse, *, remote=False, historical_sources=()):
    historical = src / "historical"
    require(not historical.is_symlink(), "symlink found in catalog historical root")
    if not historical.exists():
        return
    require(historical.is_dir(), "invalid catalog historical root")
    for source in sorted(historical.iterdir()):
        require(source.is_dir() and not source.is_symlink(), "invalid historical source directory")
        if source.name in RETIRED_HISTORY:
            continue
        for series in sorted(source.iterdir()):
            require(
                series.is_dir() and not series.is_symlink(), "invalid historical series directory"
            )
            lock_path = history_lock(series)
            try:
                fd = os.open(lock_path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
            except FileNotFoundError:
                # An empty, not yet published directory is the only safe exception.
                require(
                    not any(series.iterdir()),
                    "unrecognized historical layout or missing writer lock",
                )
                continue
            with os.fdopen(fd, "rb") as lock:
                require(
                    stat.S_ISREG(os.fstat(lock.fileno()).st_mode), "invalid historical series lock"
                )
                fcntl.flock(lock, fcntl.LOCK_SH)
                if source.name in BAR_ARCHIVES or source.name == TRADE_ARCHIVE:
                    require(
                        not remote or source.name in historical_sources,
                        "historical archive needs explicit FERTILE_BACKUP_HISTORICAL_SOURCES permission",
                    )
                    if source.name == TRADE_ARCHIVE:
                        copy_trade_days(src, dst, reuse, series)
                    else:
                        for rel in payload_files(series, "catalog"):
                            copy_payload_file(
                                src, dst, "catalog", reuse, series.relative_to(src) / rel
                            )
                    continue
                try:
                    name = str((series / "current").readlink())
                except FileNotFoundError:
                    require(
                        all(
                            p.name in {".lock", ".staging", ".pending-current"}
                            or HISTORICAL_GENERATION.fullmatch(p.name)
                            for p in series.iterdir()
                        ),
                        "unrecognized historical series without current",
                    )
                    continue
                generation = historical_generation(series, name)
                cut = generation.relative_to(src)
                copy_payload_file(src, dst, "catalog", reuse, cut / "dataset.json")
                for rel in payload_files(generation, "catalog"):
                    copy_payload_file(src, dst, "catalog", reuse, cut / rel)
                atomic_json(
                    dst / series.relative_to(src) / HISTORICAL_POINTER, {"generation": name}
                )


def archived_historical_generations(catalog):
    # Older snapshots have no pointer records. New ones store a checksummed
    # record per published series and contain only regular files.
    generations = []
    for pointer in sorted((catalog / "historical").glob(f"*/*/{HISTORICAL_POINTER}")):
        series = pointer.parent
        require(
            pointer.is_file() and not pointer.is_symlink(), "invalid archived historical pointer"
        )
        metadata = json.loads(pointer.read_bytes())
        require(
            isinstance(metadata, dict) and metadata.keys() == {"generation"},
            "invalid archived historical pointer",
        )
        require(
            not any(os.path.lexists(series / entry) for entry in ("current", ".lock")),
            "unexpected runtime files in archived historical series",
        )
        generations.append((pointer, historical_generation(series, metadata["generation"])))
    return generations


def activate_historical_catalog(catalog):
    for source in BAR_ARCHIVES | {TRADE_ARCHIVE}:
        directory = catalog / "historical" / source
        if directory.is_dir():
            for series in directory.iterdir():
                history_lock(series).touch(mode=0o600, exist_ok=False)
    for pointer, generation in archived_historical_generations(catalog):
        series = pointer.parent
        if series.parent.name in RETIRED_HISTORY:
            continue
        (series / ".lock").touch(mode=0o600, exist_ok=False)
        (series / "current").symlink_to(generation.name)
        pointer.unlink()


def copy_tree_payload(src, dst, kind, reuse, *, remote=False, historical_sources=()):
    dst.mkdir()
    if src is None:
        return False
    try:
        src.lstat()
    except FileNotFoundError:
        return False
    for rel in payload_files(src, kind, remote=remote):
        copy_payload_file(src, dst, kind, reuse, rel)
    if kind == "finance-state" and not remote:
        copy_local_wal(src / WAL_ROOT.name, dst / WAL_ROOT.name)
    if kind == "catalog":
        copy_historical_catalog(
            src, dst, reuse, remote=remote, historical_sources=historical_sources
        )
    return True


def check_provenance(snapshot):
    # Old archived pairs still need their original provenance check.
    for source in BAR_ARCHIVES | {"yahoo-daily"}:
        catalog = snapshot / "catalog/historical" / source
        state = snapshot / "finance-state/historical" / source
        series = {
            path.name
            for directory in (catalog, state)
            if directory.is_dir()
            for path in directory.iterdir()
        }
        for spec in series:
            marker = catalog / spec / ".finance-collector/source.json"
            binding = state / spec / "catalog.json"
            require(
                marker.is_file() and binding.is_file(),
                "missing historical bar catalog or scan state",
            )
            metadata = json.loads(marker.read_bytes())
            require(
                isinstance(metadata, dict)
                and metadata == json.loads(binding.read_bytes())
                and (metadata.get("source"), metadata.get("spec")) == (source, spec),
                "historical bar catalog and scan state differ",
            )
    collector = snapshot / "finance-state/collector"
    binding = collector / "catalog.json"
    marker = snapshot / "catalog/.finance-collector/source.json"
    if marker.exists() or binding.exists() or (collector / "watermarks.json").exists():
        require(
            marker.is_file()
            and binding.is_file()
            and json.loads(marker.read_bytes()) == json.loads(binding.read_bytes()),
            "collector and catalog have different provenance",
        )
        require(
            isinstance(json.loads((collector / "watermarks.json").read_bytes()), dict),
            "collector checkpoint is missing or invalid",
        )


def member_label(path):
    name = str(path)
    return name if name.isprintable() else repr(name)


def members(snapshot):
    for parent, dirs, names in os.walk(snapshot, onerror=raise_walk_error):
        base = Path(parent)
        for name in dirs + names:
            check_backup_path((base / name).relative_to(snapshot))
            require(not (base / name).is_symlink(), "snapshot contains symlink")
        for name in names:
            path = base / name
            rel = path.relative_to(snapshot)
            require(
                path.is_file() and not any(ord(c) < 32 or c == "\\" for c in str(rel)),
                "unsupported snapshot member",
            )
            if rel.as_posix() != "SHA256SUMS":
                if rel.parts[0] not in ALLOWED_TREES | {"wal"} and str(rel) not in {
                    "postgres.dump",
                    "snapshot.json",
                }:
                    raise ValueError(f"unexpected snapshot member: {member_label(rel)}")
                yield rel


def verify_checksums(snapshot):
    manifest = snapshot / "SHA256SUMS"
    require(manifest.is_file() and not manifest.is_symlink(), "missing regular SHA256SUMS")
    expected = {}
    with manifest.open() as lines:
        for line in lines:
            hash_, sep, name = line.removesuffix("\n").partition("  ")
            require(
                sep and re.fullmatch("[0-9a-f]{64}", hash_) and name not in expected,
                "invalid SHA256SUMS",
            )
            expected[name] = hash_
    require(expected, "invalid SHA256SUMS")
    actual = {str(path) for path in members(snapshot)}
    if actual != expected.keys():
        missing = expected.keys() - actual
        if missing:
            raise ValueError(f"SHA256SUMS mismatch: missing {member_label(min(missing))}")
        extra = min(actual - expected.keys())
        raise ValueError(f"SHA256SUMS mismatch: unexpected {member_label(extra)}")

    verified_segments = {}
    for name in sorted(expected):
        checksum = digest(snapshot / name)
        if checksum != expected[name]:
            raise ValueError(f"SHA256SUMS mismatch: checksum differs for {member_label(name)}")
        if name.startswith("finance-state/market-wal/"):
            verified_segments[Path(name)] = checksum
        if name.startswith("wal/segments/"):
            verified_segments[Path(name).relative_to("wal/segments")] = checksum
    return verified_segments


def verify(snapshot, *, wal_binary=None):
    require(snapshot.is_dir() and not snapshot.is_symlink(), "snapshot directory required")
    verified_segments = verify_checksums(snapshot)
    meta = json.loads((snapshot / "snapshot.json").read_bytes())
    declared = set(meta["trees"])
    require(
        meta["format"] == 1
        and declared in (BASE_TREES, ALLOWED_TREES)
        and all(type(present) is bool for present in meta["trees"].values()),
        "unknown snapshot format",
    )
    require(
        all((snapshot / key).is_dir() for key in declared)
        and (not (snapshot / "research").exists() or "research" in declared),
        "snapshot tree mismatch",
    )
    for key, present in meta["trees"].items():
        if not present and any((snapshot / key).iterdir()):
            raise ValueError(f"snapshot tree marked absent contains entries: {key}")
    require(
        type(meta["has_database"]) is bool
        and meta["has_database"] == (snapshot / "postgres.dump").is_file(),
        "snapshot database dump does not match manifest",
    )
    wal = snapshot / "wal"
    require(("wal" in meta) == wal.is_dir(), "snapshot WAL tree mismatch")
    if "wal" in meta:
        from backup_wal import validate_wal

        require(
            validate_wal(wal, verified_segments=verified_segments) == meta["wal"],
            "snapshot WAL watermarks do not match manifest",
        )
        require(
            not any(
                (snapshot / key / name).exists()
                for key, names in F3_TREES.items()
                for name in names
            ),
            "snapshot mixes sealed WAL and raw F3 trees",
        )
    check_local_wal(snapshot, verified_segments, wal_binary)
    check_provenance(snapshot)
    archived_historical_generations(snapshot / "catalog")
    return meta


def snapshot_records(root):
    """Enumerate completed local snapshots once for both retention and monitoring."""
    for path in sorted(root.iterdir(), reverse=True):
        if (
            not re.fullmatch(r"[0-9]{8}T[0-9]{6}\.[0-9]{6}Z", path.name)
            or path.is_symlink()
            or not path.is_dir()
            or not all(
                (path / name).is_file() and not (path / name).is_symlink()
                for name in ("snapshot.json", "SHA256SUMS")
            )
        ):
            continue
        try:
            instant = datetime.strptime(path.name, STAMP).replace(tzinfo=timezone.utc)
            meta = json.loads((path / "snapshot.json").read_bytes())
        except ValueError:
            continue
        if not isinstance(meta, dict) or meta.get("stamp", path.name) != path.name:
            continue
        purpose = meta.get("purpose", "scheduled-or-manual")
        if purpose not in ("scheduled-or-manual", "before-restore"):
            continue
        if purpose != "before-restore" and meta.get("has_database", True) is not True:
            continue
        scope = (meta.get("instance_id"), meta.get("source"), meta.get("database"))
        if all(field is None or isinstance(field, str) for field in scope):
            yield path, instant, purpose, scope


def snapshots(root):
    for path, _, purpose, _ in snapshot_records(root):
        if purpose == "scheduled-or-manual":
            yield path


def latest_snapshot(root, box, now):
    if not root.is_dir():
        return None
    expected = (box.snapshot_id(), box.source, box.db)
    for _, instant, purpose, scope in snapshot_records(root):
        if purpose != "scheduled-or-manual" or instant > now:
            continue
        # Legacy snapshots did not identify the data root. Keep them in their own
        # retention group and refresh once for this instance when monitoring starts.
        if scope == expected:
            return instant
    return None


def prune(box, protected):
    buckets = {}
    now = datetime.now(timezone.utc)
    for path, instant, purpose, scope in snapshot_records(box.backups):
        if instant > now:
            continue
        days, weeks = buckets.setdefault((purpose, scope), (set(), set()))
        day = instant.date()
        week = day.isocalendar()[:2]
        daily = day not in days and len(days) < box.days
        weekly = week not in weeks and len(weeks) < box.weeks
        days.add(day)
        weeks.add(week)
        if not (daily or weekly or path in protected):
            shutil.rmtree(path)
    sync_dir(box.backups)


def deployed_revision(root):
    current = root / "current"
    release = current.resolve()
    if not current.exists():
        return None
    path = release / "manifest.json"
    require(
        release.parent == root / "releases" and path.is_file() and not path.is_symlink(),
        "invalid installed release manifest",
    )
    manifest = json.loads(path.read_bytes())
    names = ("finance", "web", "frontend")
    components = {name: manifest["components"][name] for name in names}
    require(
        manifest["format"] in (1, 2)
        and manifest["fertile"] == release.name
        and all(re.fullmatch("[0-9a-f]{40}", sha) for sha in (release.name, *components.values())),
        "invalid installed release revisions",
    )
    return {"fertile": release.name, "components": components}


def local_wal_binary(box):
    if binary := getattr(box, "wal_bin", None):
        return binary
    if hasattr(box, "root"):
        bundled = box.root / "current/bin/finance-market-wal"
        if bundled.is_file():
            return bundled
    return None


def capture_snapshot(box, stage, previous=None, *, recovery=False, remote=False, seal_wal=False):
    meta = {}
    if remote:
        for kind, names in F3_TREES.items():
            if any((box.trees[kind] / name).exists() for name in names):
                require(box.wal_bin, "configure FERTILE_BACKUP_WAL_BIN for F3 data")
        require(
            not (seal_wal or box.wal_products is not None) or box.wal_bin,
            "configure FERTILE_BACKUP_WAL_BIN for WAL options",
        )
        meta["stamp"] = utc_stamp()
        meta["captured_at"] = {}
        if release := deployed_revision(box.root):
            meta["release"] = release
        if box.wal_bin:
            from backup_wal import capture_wal, parse_products_setting

            meta["wal"] = capture_wal(
                box.wal_bin,
                box.data,
                stage / "wal",
                seal=seal_wal,
                products=parse_products_setting(box.wal_products),
            )
    has_db = box.exists(box.db)
    require(has_db or recovery, "application DB missing")
    if has_db:
        box.command(
            "pg_dump",
            "--format=custom",
            "--create",
            "--dbname",
            box.db,
            "--file",
            stage / "postgres.dump",
        )
    if remote:
        meta["captured_at"]["postgres"] = utc_stamp()
    trees = {}
    reuse = ParquetReuse(previous) if previous is not None else None
    # Copy the atomic checkpoint first. Immutable catalog files enumerated
    # later can only be newer; the collector recomputes its watermark at open.
    for name in ("finance-state", "catalog", "config", "research"):
        trees[name] = copy_tree_payload(
            box.trees.get(name),
            stage / name,
            name,
            reuse,
            remote=remote,
            historical_sources=getattr(box, "historical_sources", ()),
        )
        if remote and trees[name]:
            meta["captured_at"][name] = utc_stamp()
    check_provenance(stage)
    meta.update(
        format=1,
        stamp=meta.get("stamp") or utc_stamp(),
        source=box.source,
        database=box.db,
        has_database=has_db,
        trees=trees,
        purpose="before-restore" if recovery else "scheduled-or-manual",
    )
    if not remote:
        meta["instance_id"] = box.snapshot_id()
    atomic_json(stage / "snapshot.json", meta)
    digests = {}
    with (stage / "SHA256SUMS").open("x") as f:
        for rel in sorted(members(stage)):
            checksum = reuse.checksum(stage / rel) if reuse else digest(stage / rel)
            if rel.is_relative_to(WAL_ROOT):
                digests[rel] = checksum
            f.write(f"{checksum}  {rel}\n")
    require(not reuse or not reuse.linked, "linked Parquet disappeared during capture")
    check_local_wal(stage, digests, local_wal_binary(box))
    return meta


def backup(box, recovery=False):
    box.backups.mkdir(mode=0o700, exist_ok=True)
    previous = next(snapshots(box.backups), None)
    stage = Path(tempfile.mkdtemp(prefix=".incomplete-", dir=box.backups))
    try:
        meta = capture_snapshot(box, stage, previous, recovery=recovery)
        sync_tree(stage)
        result = box.backups / meta["stamp"]
        stage.rename(result)
        sync_dir(box.backups)
        if not recovery:
            prune(box, {result})
        return result
    finally:
        if stage.exists():
            shutil.rmtree(stage)


def check_restore_tree(path):
    # The snapshot walk skips transient and unlicensed data. Directory
    # replacement does not, so inspect all target directories independently.
    check_backup_path(path)
    try:
        mode = path.lstat().st_mode
    except FileNotFoundError:
        return
    require(stat.S_ISDIR(mode), "unexpected path during restore")
    for _, directories, _ in os.walk(path, onerror=raise_walk_error, followlinks=False):
        require(
            PRIVATE_RUNTIME_DIRS.isdisjoint(directories),
            "restore would overwrite a private account or diagnostic directory, market radar, strategy cache, research inbox or Drive coordinator",
        )


def check_restore_trees(box, meta):
    for key, path in box.trees.items():
        if key in meta["trees"]:
            check_restore_tree(path)
            require(not has_retired_payload(path, key), "restore would overwrite retired data")


def remove_tree(path):
    if path.exists():
        check_restore_tree(path)
        shutil.rmtree(path)
        sync_dir(path.parent)


def existing_entries(root):
    """A missing tree is normal for a new target. An unreadable one is not empty."""
    try:
        mode = root.lstat().st_mode
    except FileNotFoundError:
        return
    require(stat.S_ISDIR(mode), "invalid writer state directory")
    with os.scandir(root) as entries:
        for entry in entries:
            yield root / entry.name


def writer_locks(box):
    state = box.data / "finance-state"
    yield box.catalog / ".finance-collector/writer.lock", fcntl.LOCK_EX
    yield state / "collector/writer.lock", fcntl.LOCK_EX
    yield state / "backtests/worker.lock", fcntl.LOCK_EX
    # The same inode is renamed before COMMIT. A child can retain its
    # inherited descriptor under either name after the worker exits.
    for entry in existing_entries(state / "backtests"):
        if entry.match("lease-*.lock") or entry.match("publishing-*.lock"):
            yield entry, fcntl.LOCK_EX
    # Execution holds flock on the SQLite ledger itself, not on a sidecar.
    for entry in existing_entries(state / "decisions"):
        if entry.suffix == ".sqlite3":
            yield entry, fcntl.LOCK_EX
    yield state / "historical/ibkr-pacing.lock", fcntl.LOCK_EX
    for name in ("market-wal", "market-projection", "historical"):
        for source in existing_entries(state / name):
            # The history pacer stores its state beside the source directories.
            if name == "historical" and stat.S_ISREG(source.lstat().st_mode):
                continue
            for series in existing_entries(source):
                yield series / "writer.lock", fcntl.LOCK_EX
    for source in existing_entries(box.catalog / "historical"):
        for series in existing_entries(source):
            # Exclude publishers but allow the pre-restore snapshot to acquire
            # its own shared lock on the same historical series.
            yield history_lock(series), fcntl.LOCK_SH


def quiescent(box, guards: ExitStack):
    pid = box.run / "supervisord.pid"
    if pid.is_file():
        try:
            os.kill(int(pid.read_text().strip()), 0)
        except ProcessLookupError:
            pass
        else:
            raise ValueError("run fertile down, then start PostgreSQL alone for restore")
    active = box.sql(
        f"SELECT count(*) FROM pg_stat_activity WHERE datname='{box.db}' AND backend_type='client backend'"
    )
    require(active == "0", "stop database clients before restore")
    # Keep each existing guard until the directory swap or reconciliation ends.
    # Never create a state tree or a new lock file during admission.
    for path, mode in writer_locks(box):
        require(path.parent == path.parent.resolve(), "unsafe writer state directory")
        try:
            fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
        except FileNotFoundError:
            continue
        guards.callback(os.close, fd)
        require(stat.S_ISREG(os.fstat(fd).st_mode), "invalid writer lock")
        try:
            fcntl.flock(fd, mode | fcntl.LOCK_NB)
        except BlockingIOError as error:
            raise ValueError("stop active finance writers before restore") from error


@contextmanager
def restore_locks(box):
    with locked(box.run / "control.lock") as control_fd, ExitStack() as guards:
        box.fds.append(control_fd)
        guards.callback(box.fds.pop)
        quiescent(box, guards)
        yield


def rollback_or_finish(box, journal):
    info = json.loads(journal.read_bytes())
    require(info["db"] == box.db, "resume restore using its original PGDATABASE")
    committed = info["phase"] == "committed"
    old_db = info["old_db"]
    require(re.fullmatch("fertile_old_[0-9a-f]{32}", old_db), "invalid recovery marker")
    if info["restore_db"]:
        if committed:
            if box.exists(old_db):
                box.command("dropdb", "--maintenance-db=postgres", old_db)
        elif box.exists(old_db):
            if box.exists(box.db):
                box.command("dropdb", "--maintenance-db=postgres", box.db)
            box.sql(f'ALTER DATABASE "{old_db}" RENAME TO "{box.db}"')
        elif not info["had_db"] and box.exists(box.db):
            box.command("dropdb", "--maintenance-db=postgres", box.db)
    for row in info["trees"]:
        path = Path(row["path"])
        # Use the original local paths even if an old config/runtime.env was
        # temporarily swapped in before the interruption.
        expected = ".fertile-restore-" + old_db.removeprefix("fertile_old_") + "-" + path.name
        stage = path.parent / (expected + ".new")
        retired = path.parent / (expected + ".old")
        if committed:
            remove_tree(retired)
        elif retired.exists():
            remove_tree(path)
            retired.rename(path)
            sync_dir(path.parent)
        elif not row["had"] and row["install"] and not stage.exists():
            remove_tree(path)
        remove_tree(stage)
    if not committed and info.get("created_data"):
        data = Path(info["created_data"])
        if data.is_dir():
            data.rmdir()
            sync_dir(data.parent)
    journal.unlink()
    sync_dir(journal.parent)


def verify_restore(box, snapshot, targets):
    meta = verify(snapshot, wal_binary=local_wal_binary(box))
    require(valid_database(meta["database"]), "invalid database in snapshot manifest")
    require(meta["source"] == box.source, "snapshot source differs from selected target")
    if meta["has_database"]:
        toc = box.command("pg_restore", "--list", snapshot / "postgres.dump")
        archive_db = re.search(r"^;[ \t]+dbname:[ \t]+(\S+)[ \t]*$", toc, re.MULTILINE)
        require(
            re.search(r"^;[ \t]+Format: CUSTOM[ \t]*$", toc, re.MULTILINE),
            "expected a custom PostgreSQL archive",
        )
        require(
            archive_db and archive_db[1] == meta["database"],
            "archive database differs from snapshot manifest",
        )
    if targets is not None:
        if any(has_retired_payload(snapshot / key, key) for key in meta["trees"]):
            data, database, research = targets
            require(
                valid_database(database)
                and database != box.db
                and research is None
                and data != box.data
                and data.is_absolute()
                and data == data.resolve()
                and (not data.exists() or data.is_dir() and not any(data.iterdir()))
                and not box.exists(database),
                "retired history requires an empty isolated root and separate new database",
            )
        box.select_targets(*targets)
        require(
            all(not overlaps(snapshot.resolve(), path) for path in (box.data, *box.trees.values())),
            "snapshot overlaps the restore destination",
        )
    check_restore_trees(box, meta)
    target = (
        f", target_database={box.db}, target_data_root={box.data}" if targets is not None else ""
    )
    print(
        f"SHA256 verified: {snapshot.name}, database={meta['database']}, source={box.source}{target}, "
        f"has_database={meta['has_database']}",
        flush=True,
    )
    return meta


def database_empty(box):
    # Use pg_dump's object selection to distinguish application objects from the
    # built-in schemas, including empty application schemas and database extensions.
    if box.sql("SELECT EXISTS (SELECT FROM pg_largeobject_metadata)", box.db) != "f":
        return False
    # Pass the schema archive in memory so dry-run creates no temporary files.
    archive = box.command(
        "pg_dump",
        "--schema-only",
        "--no-comments",
        "--no-privileges",
        "--format=custom",
        "--dbname",
        box.db,
        text=False,
    )
    toc = box.command("pg_restore", "--list", input_data=archive, text=False)
    standard = re.compile(
        rb"\d+; (?:2615 2200 SCHEMA - public \S+|0 0 (?:ENCODING|STDSTRINGS|SEARCHPATH) - .*)"
    )
    return not any(
        re.match(rb"^\d+;", line) and not standard.fullmatch(line) for line in toc.splitlines()
    )


def check_occupancy(box, meta, overwrite, *, dry_run=False):
    if overwrite and not dry_run:
        return box.exists(box.db)

    def occupied(target, effect):
        if not overwrite:
            raise ValueError(f"non-empty {target}; use --overwrite")
        print(f"Warning: non-empty {target}; {effect}", file=sys.stderr)

    for key, path in ((None, box.data), *box.trees.items()):
        if not path.exists() or not any(path.iterdir()):
            continue
        if key is None:
            effect = (
                "restore will replace or remove snapshot-managed directories and keep other entries"
            )
        elif key not in meta["trees"]:
            effect = "restore will keep this directory"
        elif meta["trees"][key]:
            effect = "restore will replace this directory"
        else:
            effect = "restore will remove this directory"
        occupied(f"restore directory: {path}", effect)

    try:
        had_db = box.exists(box.db)
        nonempty_db = had_db and not database_empty(box)
    except (OSError, subprocess.CalledProcessError) as error:
        raise ValueError(
            f"cannot check occupancy of target database {box.db}; "
            f"PostgreSQL must be reachable and the database readable: {error}"
        ) from error
    if nonempty_db:
        effect = (
            "restore will replace this database"
            if meta["has_database"]
            else "restore will keep this database"
        )
        occupied(f"target database: {box.db}", effect)
    return had_db


class RestoreTree(TypedDict):
    key: str
    path: str
    had: bool
    install: bool


def restore(box, snapshot, meta, overwrite, targets):
    if meta.get("wal"):
        require(
            box.wal_bin and meta["trees"].get("finance-state"),
            "configure FERTILE_BACKUP_WAL_BIN to restore the sealed WAL",
        )
    with restore_locks(box):
        check_restore_trees(box, meta)
        had_db = check_occupancy(box, meta, overwrite)
        journal = box.run / "restore-journal.json"
        before = backup(box, recovery=True)
        print(f"Before-restore snapshot: {before}", flush=True)
        token = uuid.uuid4().hex
        old_db = "fertile_old_" + token
        trees: list[RestoreTree] = []
        plan = dict(
            phase="preparing",
            db=box.db,
            old_db=old_db,
            had_db=had_db,
            restore_db=meta["has_database"],
            trees=trees,
            targets=[str(value) if value is not None else None for value in targets],
            created_data=str(box.data) if not box.data.exists() else None,
            location=dict(
                PGHOST=box.pg["PGHOST"],
                PGPORT=box.pg["PGPORT"],
                PGDATABASE=box.db,
                FERTILE_DATA_ROOT=str(box.data),
                FERTILE_MARKET_SOURCE=box.source,
                FERTILE_BACKUP_CATALOG=str(box.catalog),
                FERTILE_RESEARCH_ROOT=str(box.research),
            ),
        )
        for key, path in box.trees.items():
            if (
                key not in meta["trees"]
            ):  # Snapshots taken before research must leave its catalog intact.
                continue
            trees.append(
                {
                    "key": key,
                    "path": str(path),
                    "had": path.is_dir(),
                    "install": meta["trees"][key],
                }
            )
        atomic_json(journal, plan)
        try:
            if plan["created_data"]:
                box.data.mkdir()
                sync_dir(box.data.parent)
            for row in trees:
                if row["install"]:
                    path = Path(row["path"])
                    stage = path.parent / (".fertile-restore-" + token + "-" + path.name + ".new")
                    shutil.copytree(snapshot / row["key"], stage)
                    if row["key"] == "catalog":
                        activate_historical_catalog(stage)
                    if row["key"] == "finance-state" and meta.get("wal"):
                        from backup_wal import activate_wal

                        with tempfile.TemporaryDirectory(dir=stage) as temporary:
                            data_root = Path(temporary)
                            activate_wal(box.wal_bin, data_root, snapshot / "wal")
                            (data_root / "finance-state/market-wal").rename(stage / "market-wal")
                    sync_tree(stage)
            if meta["has_database"]:
                if plan["had_db"]:
                    box.sql(f'ALTER DATABASE "{box.db}" RENAME TO "{old_db}"')
                if meta["database"] == box.db:
                    # Keep database-level metadata when the archive name is usable.
                    box.command(
                        "pg_restore",
                        "--create",
                        "--exit-on-error",
                        "--dbname=postgres",
                        snapshot / "postgres.dump",
                    )
                    require(box.exists(box.db), "archive did not recreate the expected database")
                else:
                    box.command(
                        "createdb", "--maintenance-db=postgres", "--template=template0", box.db
                    )
                    box.command(
                        "pg_restore",
                        "--exit-on-error",
                        "--dbname",
                        box.db,
                        snapshot / "postgres.dump",
                    )
            for row in trees:
                path = Path(row["path"])
                stem = ".fertile-restore-" + token + "-" + path.name
                if row["had"]:
                    path.rename(path.parent / (stem + ".old"))
                if row["install"]:
                    (path.parent / (stem + ".new")).rename(path)
                sync_dir(path.parent)
            plan["phase"] = "committed"
            atomic_json(journal, plan)
        finally:
            rollback_or_finish(box, journal)
        print(f"Restored: {snapshot.name}. Pre-restore state: {before}")


@contextmanager
def restore_session(root, targets=None, *, quiet=False):
    journal = root / "run/restore-journal.json"
    with locked(root / "run/backup.lock") as backup_fd:
        if journal.exists():
            if targets is None:
                raise ValueError("interrupted restore must be reconciled first")
            saved = json.loads(journal.read_bytes())
            expected = saved.get(
                "targets", [saved["location"]["FERTILE_DATA_ROOT"], saved["db"], None]
            )
            require(
                [str(path) if path is not None else None for path in targets] == expected,
                "interrupted restore must be reconciled using its original explicit targets",
            )
            interrupted = Box(saved, restoring=True, quiet=quiet)
            interrupted.fds = [backup_fd]
            with restore_locks(interrupted):
                rollback_or_finish(interrupted, journal)
                print("Interrupted restore reconciled.", flush=True)
        yield backup_fd


def main():
    parser = argparse.ArgumentParser()
    actions = parser.add_subparsers(dest="action", required=True)
    actions.add_parser("backup")
    sub = actions.add_parser("restore", prog="scripts/restore.sh")
    sub.add_argument("snapshot", type=Path)
    sub.add_argument(
        "--target-data-root",
        type=Path,
        help="absolute destination for finance-state, catalog and research",
    )
    sub.add_argument(
        "--target-database", help="destination PostgreSQL database name on the configured server"
    )
    sub.add_argument(
        "--target-research-root",
        type=Path,
        help="explicit research destination under FERTILE_ROOT/data/research",
    )
    sub.add_argument(
        "--overwrite",
        action="store_true",
        help="allow replacing payload in non-empty destinations; dry-run warns about occupied targets",
    )
    sub.add_argument(
        "--dry-run",
        action="store_true",
        help="verify the snapshot and check explicit target occupancy without writes; "
        "explicit targets require PostgreSQL, and occupied targets fail unless --overwrite is set",
    )
    args = parser.parse_args()
    targets = None
    if args.action == "restore":
        if args.target_data_root is not None and args.target_database is not None:
            targets = (args.target_data_root, args.target_database, args.target_research_root)
        elif not args.dry_run or any(
            value is not None
            for value in (args.target_data_root, args.target_database, args.target_research_root)
        ):
            sub.error("specify both --target-data-root and --target-database")
    os.umask(0o077)
    root = resolve_root().resolve(strict=True)
    if args.action == "restore" and args.dry_run:
        box = Box(restoring=True)
        meta = verify_restore(box, args.snapshot, targets)
        if targets is not None:
            check_occupancy(box, meta, args.overwrite, dry_run=True)
        return
    with restore_session(root, targets) as backup_fd:
        box = Box(restoring=args.action == "restore")
        box.fds = [backup_fd]
        if args.action == "backup":
            print(backup(box))
        else:
            meta = verify_restore(box, args.snapshot, targets)
            restore(box, args.snapshot, meta, args.overwrite, targets)


if __name__ == "__main__":
    from backup_job import guard_if_scheduled

    guard_if_scheduled()
    try:
        sys.exit(main())
    except (OSError, ValueError, KeyError, sqlite3.Error, subprocess.CalledProcessError) as error:
        sys.exit(f"Backup/restore: {error}")
