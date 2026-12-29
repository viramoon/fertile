"""Verified full and incremental recovery points encrypted with age."""

import argparse
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
import fcntl
import hashlib
import json
import os
from pathlib import Path, PurePosixPath
import re
import shutil
import sqlite3
import stat
import subprocess
import sys
import tempfile

from backup import (
    ALLOWED_TREES,
    BAR_ARCHIVES,
    F3_TREES,
    STAMP,
    TRADE_ARCHIVE,
    Box,
    atomic_json,
    backup_locations,
    backup_runtime_settings,
    backup_settings,
    capture_snapshot,
    check_backup_path,
    digest,
    locked,
    overlaps,
    resolve_root,
    restore,
    restore_session,
    snapshots,
    sync_dir,
    sync_tree,
    utc_stamp,
    verify,
    verify_restore,
)
from backup_crypt import (
    AgeCipher,
    BackupRemote,
    CryptError,
    backup_credentials,
    private_file,
    private_identity,
)
from backup_wal import (
    POLICY_FLAGS,
    WAL_ROOT,
    identifier,
    local_file,
    parse_products_setting,
    product_key,
)

UTC = timezone.utc
# A format-2 publisher ignores the target when rotating old points. Rejecting
# this version makes its inventory incomplete and stops deletion on rollback.
FORMAT = 3
REMOTE_NAMESPACE = "age-v1"
COMMITS = f"{REMOTE_NAMESPACE}/index"
OBJECTS = f"{REMOTE_NAMESPACE}/data"
RECIPIENT_BINDING = f"{REMOTE_NAMESPACE}/recipient"
REQUIRED = {"postgres.dump", "snapshot.json", "SHA256SUMS"}
MANAGED = ALLOWED_TREES | {"wal"}
SHA256 = re.compile(r"[a-f0-9]{64}")
RESTORE_MAX_AGE = timedelta(days=7)
RPO = timedelta(hours=1)
POINT_READ_ERRORS = {"remote_integrity", "remote_missing"}


class RecoveryError(ValueError):
    pass


class UnavailablePoint(RecoveryError):
    def __init__(self, point_id, message):
        super().__init__(message)
        self.point_id = point_id


def require(condition, message):
    if not condition:
        raise RecoveryError(message)


def point_time(point):
    dt = datetime.strptime(point, STAMP).replace(tzinfo=UTC)
    require(dt.strftime(STAMP) == point, "invalid recovery point identifier")
    return dt


def iso_point(point):
    return point_time(point).isoformat().replace("+00:00", "Z") if point else None


def point_key(point_id):
    return hashlib.sha256(b"fertile-age-point-v1\0" + point_id.encode()).hexdigest()


def commit_path(point_id):
    return f"{COMMITS}/{point_key(point_id)}.age"


def payload_path(point_id):
    return f"{OBJECTS}/{point_key(point_id)}"


def object_names(files):
    objects = {}
    for entry in files.values():
        sha, size = entry["sha256"], entry["bytes"]
        require(objects.get(sha, size) == size, "inconsistent recovery object length")
        objects[sha] = size
    return objects


def file_info(path):
    return {"sha256": digest(path), "bytes": path.stat().st_size}


def valid_file_info(info):
    return (
        isinstance(info, dict)
        and info.keys() == {"sha256", "bytes"}
        and isinstance(info["sha256"], str)
        and SHA256.fullmatch(info["sha256"])
        and type(info["bytes"]) is int
        and info["bytes"] >= 0
    )


def safe_member(name):
    path = PurePosixPath(name)
    return (
        path.as_posix() == name
        and ".." not in path.parts
        and not any(ord(c) < 32 or ord(c) == 127 or c == "\\" for c in name)
        and (name in REQUIRED or len(path.parts) > 1 and path.parts[0] in MANAGED)
    )


@dataclass(frozen=True)
class Point:
    id: str
    sha256: str
    kind: str
    parent: dict | None
    files: dict
    deleted: list
    snapshot: dict
    payload: dict
    instance_id: str | None = None

    @classmethod
    def read(cls, data, point_id=None):
        doc = json.loads(data)
        require(
            doc["format"] in (2, FORMAT) and (point_id is None or doc["id"] == point_id),
            "unknown recovery manifest format",
        )
        point_id = doc["id"]
        point_time(point_id)
        kind, parent, files, deleted, snapshot, payload = (
            doc[key] for key in ("kind", "parent", "files", "deleted", "snapshot", "payload")
        )
        require(
            kind in {"full", "hourly"} and isinstance(files, dict) and isinstance(deleted, list),
            "invalid recovery manifest",
        )
        require(
            isinstance(snapshot, dict)
            and snapshot.get("stamp") == point_id
            and snapshot.get("format") == 1
            and snapshot.get("has_database") is True,
            "invalid snapshot metadata",
        )
        if kind == "full":
            require(
                parent is None and not deleted and REQUIRED <= files.keys(),
                "full recovery point has dependencies",
            )
        else:
            require(
                isinstance(parent, dict)
                and SHA256.fullmatch(parent["sha256"])
                and parent["id"] < point_id,
                "invalid recovery parent",
            )
            point_time(parent["id"])
        for name, info in files.items():
            require(safe_member(name) and valid_file_info(info), "invalid recovery object")
        require(
            all(
                isinstance(name, str)
                and safe_member(name)
                and name not in files
                and name not in REQUIRED
                for name in deleted
            )
            and len(deleted) == len(set(deleted)),
            "invalid recovery deletion",
        )
        require(
            isinstance(payload, dict)
            and payload.keys() == object_names(files).keys()
            and all(valid_file_info(info) for info in payload.values())
            and len({info["sha256"] for info in payload.values()}) == len(payload),
            "invalid ciphertext inventory",
        )
        instance_id = doc.get("instance_id") if doc["format"] == FORMAT else None
        require(
            doc["format"] == 2 or isinstance(instance_id, str) and SHA256.fullmatch(instance_id),
            "invalid recovery target identifier",
        )
        return cls(
            point_id,
            hashlib.sha256(data).hexdigest(),
            kind,
            parent,
            files,
            deleted,
            snapshot,
            payload,
            instance_id,
        )

    def reference(self):
        return {"id": self.id, "sha256": self.sha256}

    def objects(self):
        return object_names(self.files)

    def ciphertext_sizes(self):
        return {info["sha256"]: info["bytes"] for info in self.payload.values()}


@dataclass
class Inventory:
    points: dict
    invalid: set
    objects: set
    recorded: dict = field(default_factory=dict)

    def chain(self, point_id):
        require(point_id in self.points, "recovery point missing or chain is broken")
        chain = []
        while point_id is not None:
            point = self.points[point_id]
            chain.append(point)
            point_id = point.parent["id"] if point.parent else None
        return chain[::-1]

    def latest(self, kind=None):
        return max(
            (point.id for point in self.points.values() if kind is None or point.kind == kind),
            default=None,
        )

    def newest_first(self):
        return (self.points[point_id] for point_id in sorted(self.points, reverse=True))


def decrypt_commit(remote, encrypted, decoded, record):
    if record is not None:
        require(
            file_info(encrypted) == record[1],
            "recovery commit differs from trusted publication record",
        )
    remote.cipher.decrypt(encrypted, decoded)
    point = Point.read(decoded.read_bytes())
    if record is not None:
        require(
            point.reference() == record[0].reference(),
            "manifest differs from trusted publication record",
        )
    return point


def exact_chain(remote, point_id, work, recorded):
    point_time(point_id)
    chain = []
    parent = None
    while point_id is not None:
        record = recorded.get(point_key(point_id))
        require(
            not recorded or record is not None,
            "recovery point is missing a trusted publication record",
        )
        encrypted = work / "manifest.age"
        path = work / "manifest.json"
        try:
            remote.download(commit_path(point_id), encrypted)
            point = decrypt_commit(remote, encrypted, path, record)
            require(point.id == point_id, "recovery point and commit name differ")
        except CryptError as error:
            if error.code not in POINT_READ_ERRORS:
                raise
            raise RecoveryError("recovery point missing or chain is broken") from error
        except RecoveryError as error:
            raise RecoveryError(f"recovery point missing or chain is broken: {error}") from error
        except (ValueError, TypeError, KeyError) as error:
            raise RecoveryError("recovery point missing or chain is broken") from error
        require(parent is None or point.reference() == parent, "broken recovery chain")
        chain.append(point)
        parent = point.parent
        point_id = parent["id"] if parent else None
        encrypted.unlink()
        path.unlink()
    return chain[::-1]


def journal_dir(root, remote):
    scope = json.dumps(
        [remote.target, remote.account, remote.storage_profile, remote.cipher.recipient],
        sort_keys=True,
    )
    return root / "run/backup-remote-points" / reference_id(scope)


def read_journal(root, remote):
    directory = journal_dir(root, remote)
    require(directory == directory.resolve(), "unsafe recovery journal directory")
    records = {}
    for path in directory.glob("*.json"):
        try:
            private_file(path, "local recovery journal entry")
            doc = json.loads(path.read_bytes())
            point = Point.read(doc["manifest"].encode("utf-8"))
            require(
                path.stem == point_key(point.id) and valid_file_info(doc["commit"]),
                "invalid recovery journal entry",
            )
            records[path.stem] = point, doc["commit"]
        except (CryptError, ValueError, TypeError, KeyError, AttributeError):
            # Listed remote commits without a readable local record are flagged below.
            continue
    return records


def inventory(remote, work, root=None, *, restore_records=None):
    commits = work / "commits"
    commits.mkdir()
    listed = remote.list_files(COMMITS)
    recorded = read_journal(root, remote) if root is not None else (restore_records or {})
    if listed:
        try:
            remote.download_tree(COMMITS, commits)
        except CryptError as error:
            if error.code not in POINT_READ_ERRORS:
                raise
    objects = remote.list_files(OBJECTS)
    by_point = {}
    for name, size in objects.items():
        point, sep, sha = name.partition("/")
        if sep:
            by_point.setdefault(point, {})[sha] = size
    candidates, points, invalid = {}, {}, set()
    for filename, size in sorted(listed.items()):
        key = filename.removesuffix(".age")
        point_id = recorded[key][0].id if key in recorded else key
        try:
            require(filename == key + ".age" and SHA256.fullmatch(key), "invalid commit name")
            require((root is None and not recorded) or key in recorded, "unknown recovery commit")
            path = commits / filename
            if not path.is_file():
                remote.download(f"{COMMITS}/{filename}", path)
            require(path.is_file() and path.stat().st_size == size, "commit download incomplete")
            if root is None:
                decoded = work / (key + ".json")
                point = decrypt_commit(remote, path, decoded, recorded.get(key))
                require(point_key(point.id) == key, "recovery point and commit name differ")
            else:
                point, expected = recorded[key]
                require(file_info(path) == expected, "recovery commit ciphertext differs")
            point_id = point.id
            require(
                by_point.get(key, {}) == point.ciphertext_sizes(),
                "committed object inventory mismatch",
            )
            candidates[point.id] = point
        except CryptError as error:
            if error.code not in POINT_READ_ERRORS:
                raise
            invalid.add(point_id)
        except (ValueError, TypeError, KeyError):
            invalid.add(point_id)
    for point in sorted(candidates.values(), key=lambda point: point.id):
        if point.parent:
            parent = points.get(point.parent["id"])
            if parent is None or parent.reference() != point.parent:
                invalid.add(point.id)
                continue
        points[point.id] = point
    return Inventory(points, invalid, set(by_point), recorded)


def state_path(root):
    return root / "run/backup-remote-status.json"


def reference_id(name):
    return hashlib.sha256(b"fertile-age-remote-v1\0" + name.encode()).hexdigest()


def status_id(name):
    # Older readers must not credit a cached head they cannot restore. Keep
    # the archive journal and isolated restore receipt namespaces unchanged.
    return hashlib.sha256(b"fertile-age-status-v3\0" + name.encode()).hexdigest()


def read_state(root, name):
    path = state_path(root)
    try:
        state = json.loads(path.read_bytes())
        if not isinstance(state, dict) or state.get("remote_id") not in (
            status_id(name),
            reference_id(name),
        ):
            return {}
        for key in ("last_point", "full", "hourly"):
            if state.get(key) is not None:
                point_time(state[key])
        if "profile" in state:
            require(SHA256.fullmatch(state["profile"]), "invalid backup profile")
        if "coverage" in state:
            coverage = state["coverage"]
            require(
                "profile" in state
                and isinstance(coverage, dict)
                and SHA256.fullmatch(coverage.get("instance_id", "")),
                "invalid backup coverage",
            )
            for kind in ("full", "hourly"):
                if coverage.get(kind) is not None:
                    point_time(coverage[kind])
            if "hourly_parents" in coverage:
                parents = coverage["hourly_parents"]
                require(
                    isinstance(parents, list) and parents and coverage.get("hourly"),
                    "invalid hourly ancestry",
                )
                child = coverage["hourly"]
                for parent in reversed(parents):
                    point_time(parent)
                    require(parent < child, "invalid hourly ancestry")
                    child = parent
        require(type(state.get("degraded", False)) is bool, "invalid backup status")
    except FileNotFoundError:
        return {}
    except (ValueError, TypeError):
        return {"degraded": True}
    return state


def update_state(
    root, name, *, published=None, profile=None, chain=(), degraded=None, forget_disaster=False
):
    with locked(root / "run/backup-remote-state.lock"):
        state: dict = read_state(root, name)
        if published:
            require(profile and published.instance_id, "missing backup publication identity")
            if state.get("profile") != profile:
                state = {"profile": profile}
            if state.get("coverage", {}).get("instance_id") != published.instance_id:
                state["coverage"] = {"instance_id": published.instance_id}
            active = state["coverage"]
            if published.id > (active.get(published.kind) or ""):
                active[published.kind] = published.id
                if published.kind == "hourly":
                    active["hourly_parents"] = [point.id for point in chain]
            for key in ("last_point", published.kind):
                state[key] = max(published.id, state.get(key) or "")
        state["remote_id"] = status_id(name)
        if degraded is not None:
            state["degraded"] = degraded
        if forget_disaster:
            state.pop("disaster", None)
        atomic_json(state_path(root), state)
    return state


def record_observation(
    root, name, found, heads, before, *, disaster=None, profile=None, coverage=None
):
    with locked(root / "run/backup-remote-state.lock"):
        current = read_state(root, name)
        state: dict = {"remote_id": status_id(name)}
        if profile:
            # An empty listing under a different profile cannot disprove a
            # recovery point verified with the original settings.
            if current.get("profile") not in (None, profile):
                if not heads or current != before:
                    return current
                current = before = {}
            state["profile"] = profile
        if coverage:
            active = current.get("coverage", {})
            previous_active = before.get("coverage", {})
            if active.get("instance_id") != coverage["instance_id"]:
                active = {}
            state["coverage"] = coverage.copy()
            for kind in ("full", "hourly"):
                cached = active.get(kind)
                if (
                    cached
                    and cached != previous_active.get(kind)
                    and cached not in found.invalid
                    and cached > (coverage.get(kind) or "")
                ):
                    state["coverage"][kind] = cached
                    if kind == "hourly":
                        state["coverage"].pop("hourly_parents", None)
                        if "hourly_parents" in active:
                            state["coverage"]["hourly_parents"] = active["hourly_parents"]
        lost = False
        for kind in ("full", "hourly"):
            previous, cached = before.get(kind), current.get(kind)
            lost |= previous is not None and previous not in found.points
            # A full may finish publishing after the hourly listing. Preserve
            # that new observation unless this scan already disproved it.
            concurrent = cached if cached != previous and cached not in found.invalid else None
            state[kind] = max(heads.get(kind) or "", concurrent or "") or None
        state["last_point"] = max(state["full"] or "", state["hourly"] or "") or None
        state["degraded"] = bool(
            found.invalid or lost or not state["last_point"] and current.get("degraded")
        )
        if disaster is None:
            prior = current.get("disaster")
            records = prior.get("records") if isinstance(prior, dict) else None
            if isinstance(records, dict):
                observed = {point_key(point_id) for point_id in found.points.keys() - found.invalid}
                if records.keys() <= observed:
                    disaster = prior
        if disaster:
            state["disaster"] = disaster
        atomic_json(state_path(root), state)
    return state


def status_fields(state, now):
    latest = state.get("last_point")
    age = now - point_time(latest) if latest else None
    degraded = state.get("degraded", False)
    return {
        "last_recoverable_at": iso_point(latest),
        "last_recoverable_point": latest,
        "last_recoverable_scope": "local_journal",
        "last_full_at": iso_point(state.get("full")),
        "last_hourly_at": iso_point(state.get("hourly")),
        "age_seconds": int(age.total_seconds()) if age is not None else None,
        "alert": age is None or age < timedelta(0) or age > RPO or degraded,
        "degraded": degraded,
    }


def filesystem_device(path):
    for candidate in (path, *path.parents):
        try:
            return candidate.stat().st_dev
        except FileNotFoundError:
            continue
    raise RecoveryError("cannot identify the backup source filesystem")


def separate_filesystem(directory, sources):
    return directory.stat().st_dev not in {filesystem_device(source) for source in sources}


def disaster_copy_directory(root, settings, scope):
    copy = Path(settings["FERTILE_BACKUP_JOURNAL_COPY"])
    _, data, catalog, research = backup_locations(
        root, backup_runtime_settings(root, settings), restoring=True
    )
    sources = (root, data, catalog.resolve(), research.resolve())
    require(
        copy.is_absolute()
        and copy == copy.resolve()
        and isinstance(scope, str)
        and SHA256.fullmatch(scope)
        and not any(
            overlaps(copy, path) for path in (*sources, Path(__file__).resolve().parent.parent)
        ),
        "publication record copy must be separate from backup sources and the repository",
    )
    devices = (*sources, root / "run/backup-remote-points" / scope)
    directory = copy / scope
    for path in (copy, directory):
        info = path.lstat()
        require(
            stat.S_ISDIR(info.st_mode)
            and info.st_uid == os.geteuid()
            and not (info.st_mode & 0o077),
            "publication record copy directories must be private and owned by the service user",
        )
        require(
            separate_filesystem(path, devices),
            "publication record copy must use a separate filesystem",
        )
    return directory


def copied_record_digest(directory, key):
    path = directory / (key + ".json")
    info = private_file(path, "copied publication record")
    require(
        info.st_dev == directory.stat().st_dev,
        "copied publication record must use the independent filesystem",
    )
    return digest(path)


def trusted_copy_records(root, remote, settings, found):
    local = journal_dir(root, remote)
    copy = disaster_copy_directory(root, settings, local.name)
    require(
        remote.local_root is None or not overlaps(remote.local_root, copy.parent),
        "publication record copy must be separate from the remote archive",
    )
    records = {}
    for point_id in found.points:
        key = point_key(point_id)
        try:
            copied = copied_record_digest(copy, key)
        except (CryptError, ValueError):
            continue
        if copied == digest(local / (key + ".json")):
            records[key] = copied
    return records


def copied_chains(found, records):
    for point in found.newest_first():
        chain = found.chain(point.id)
        if all(point_key(item.id) in records and item.id not in found.invalid for item in chain):
            yield chain


def observe_disaster_copy(remote, root, settings, found, checked, instance_id):
    copy = settings.get("FERTILE_BACKUP_JOURNAL_COPY")
    if not copy or not instance_id:
        return {}
    try:
        records = trusted_copy_records(root, remote, settings, found)
        for chain in copied_chains(found, records):
            if not all(item.instance_id == instance_id for item in chain):
                continue
            if verified_chain(remote, found, chain[-1], checked) is not None:
                return {
                    "point": chain[-1].id,
                    "copy_id": reference_id(copy),
                    "instance_id": instance_id,
                    "scope": journal_dir(root, remote).name,
                    "verified_at": utc_stamp(),
                    "records": {point_key(item.id): records[point_key(item.id)] for item in chain},
                }
    except (RuntimeError, OSError, ValueError):
        pass
    return {}


def disaster_status_fields(root, name, settings, now, *, state=None):
    fields = {
        "last_disaster_recoverable_at": None,
        "last_disaster_recoverable_point": None,
        "disaster_age_seconds": None,
        "disaster_alert": True,
        "disaster_verified_at": None,
    }
    copy = settings.get("FERTILE_BACKUP_JOURNAL_COPY")
    if not copy:
        return fields
    if state is None:
        state = read_state(root, name)
    observation = state.get("disaster")
    if not isinstance(observation, dict) or observation.get("copy_id") != reference_id(copy):
        return fields
    try:
        point = observation["point"]
        instant = point_time(point)
        verified_at = point_time(observation["verified_at"])
        records = observation["records"]
        require(
            instant <= verified_at <= now
            and isinstance(records, dict)
            and point_key(point) in records,
            "invalid disaster recovery observation",
        )
        scope = journal_dir(root, configured_remote(root, settings)).name
        require(
            scope == observation["scope"],
            "disaster observation belongs to a different backup profile",
        )
        require(
            observation.get("instance_id") and observation["instance_id"] == active_instance(root),
            "disaster observation belongs to a different backup target",
        )
        directory = disaster_copy_directory(root, settings, scope)
        for key, expected in records.items():
            require(
                SHA256.fullmatch(key) and isinstance(expected, str) and SHA256.fullmatch(expected),
                "invalid copied publication record digest",
            )
            require(
                copied_record_digest(directory, key) == expected,
                "copied publication record has changed",
            )
    except (RuntimeError, KeyError, OSError, TypeError, ValueError):
        return fields
    age = now - instant
    return {
        "last_disaster_recoverable_at": iso_point(point),
        "last_disaster_recoverable_point": point,
        "disaster_age_seconds": int(age.total_seconds()),
        "disaster_verified_at": iso_point(observation["verified_at"]),
        "disaster_alert": age > RPO or state.get("degraded", False),
    }


def status_report(root, name, settings, state):
    now = datetime.now(UTC)
    known = status_fields(state, now)
    active, _ = coverage_fields(root, settings, state, now)
    return {
        **known,
        **active,
        "alert": known["alert"] or active["coverage_alert"] or active["publication_alert"],
        **disaster_status_fields(root, name, settings, now, state=state),
    }


def configured_remote(root, settings, identity=None):
    name = settings.get("FERTILE_BACKUP_REMOTE", "")
    require(name, "configure FERTILE_BACKUP_REMOTE to enable encrypted backup")
    secret_dir = root / "secrets"
    try:
        info = secret_dir.lstat()
    except FileNotFoundError:
        raise CryptError("key_missing", "backup secrets directory missing") from None
    require(
        stat.S_ISDIR(info.st_mode) and info.st_uid == os.geteuid() and not (info.st_mode & 0o077),
        "backup secrets directory must be owned by the service user and private",
    )
    binary = settings.get("FERTILE_BACKUP_RCLONE", "/usr/bin/rclone")
    require(Path(binary).is_absolute(), "FERTILE_BACKUP_RCLONE must be absolute")
    age = settings.get("FERTILE_BACKUP_AGE", "/usr/bin/age")
    require(Path(age).is_absolute(), "FERTILE_BACKUP_AGE must be absolute")
    recipient, account = backup_credentials(secret_dir / "backup.env")
    if identity is not None:
        identity = identity.absolute()
        resolved = identity.resolve()
        runtime = backup_runtime_settings(root, settings)
        _, data, catalog, research = backup_locations(root, runtime, restoring=True)
        blocked = (root, Path(__file__).resolve().parent.parent, data, catalog, research)
        require(
            not any(
                identity.is_relative_to(path) or resolved.is_relative_to(path.resolve())
                for path in blocked
            ),
            "the temporary age identity must be outside secrets, the runtime root, the repository "
            "and all backup input directories",
        )
        private_identity(identity)
        identity = resolved
    return BackupRemote(
        binary,
        secret_dir / "backup-rclone.conf",
        name,
        account,
        AgeCipher(age, recipient, identity),
    )


def remote_instance(box, products):
    # Scope the backup to the requested data, independent of executable paths,
    # version changes, list order and the contents of the local credentials.
    wal = sorted(products) if products is not None else ("all" if box.wal_bin else None)
    scope = [box.snapshot_id(), wal, sorted(box.historical_sources)]
    return hashlib.sha256(b"fertile-age-target-v3\0" + json.dumps(scope).encode()).hexdigest()


def check_selected_wal(box, products):
    for source, product in products:
        path = box.data / WAL_ROOT / source / product
        require(path == path.resolve(), "unsafe F3 product directory")
        local_file(path / "checkpoint.json")
        fd = os.open(path / "access.json", os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
        with os.fdopen(fd, "rb") as handle:
            info = os.fstat(fd)
            require(stat.S_ISREG(info.st_mode) and info.st_nlink == 1, "invalid F3 policy")
            # Bound the read even if a malformed local policy file grows.
            content = handle.read(65537)
            require(len(content) <= 65536, "oversize F3 policy")
        policy = json.loads(content)
        require(
            product_key(policy) == (source, product)
            and identifier(policy.get("license"))
            and all(type(policy.get(flag)) is bool for flag in POLICY_FLAGS)
            and policy["record_local"]
            and policy["backup_personal_drive"],
            "unavailable F3 permission",
        )


def check_historical_sources(box):
    historical = box.catalog / "historical"
    require(not historical.is_symlink(), "unsafe historical root")
    for source in (BAR_ARCHIVES | {TRADE_ARCHIVE}) - box.historical_sources:
        # Unpublished empty series are allowed, in any directory order.
        # Check only the first entry in each series. Never walk its contents.
        path = historical / source
        require(not path.is_symlink(), "unsafe historical source")
        try:
            entries = os.scandir(path)
        except FileNotFoundError:
            continue
        with entries:
            for series in entries:
                require(series.is_dir(follow_symlinks=False), "unsafe historical series")
                with os.scandir(series) as files:
                    require(next(files, None) is None, "missing historical permission")


def active_target(root):
    """Read local configuration, selected policies and historical series metadata."""
    try:
        box = Box(monitor_root=root)
        require(box.data.is_dir(), "missing backup root")
        products = parse_products_setting(box.wal_products)
        if not box.wal_bin:
            require(
                products is None
                and not any(
                    (box.trees[kind] / name).exists()
                    for kind, names in F3_TREES.items()
                    for name in names
                ),
                "missing F3 publication settings",
            )
        if products:
            check_selected_wal(box, products)
        check_historical_sources(box)
        instance = remote_instance(box, products)
        if box.wal_bin and not (Path(box.wal_bin).is_file() and os.access(box.wal_bin, os.X_OK)):
            return instance, "tools_unavailable"
        return instance, "configured"
    except (OSError, RuntimeError, ValueError, KeyError, TypeError):
        # Python 3.12 pathlib reports symlink loops as RuntimeError.
        return None, "configuration_unavailable"


def active_instance(root):
    return active_target(root)[0]


def confirm_publication(root, remote, instance_id, *, retention=None):
    current = backup_settings(root)
    configured = configured_remote(root, current)
    require(
        journal_dir(root, remote) == journal_dir(root, configured)
        and active_instance(root) == instance_id,
        "backup target or publication profile changed during transfer",
    )
    if retention is not None:
        keys = ("FERTILE_BACKUP_DAYS", "FERTILE_BACKUP_WEEKS", "FERTILE_BACKUP_JOURNAL_COPY")
        require(
            all(current.get(key) == retention.get(key) for key in keys),
            "backup retention settings changed",
        )


def coverage_fields(root, settings, state, now):
    """Check local eligibility only. Never contact the remote or reveal identities."""
    active = state.get("coverage", {})
    status = "unmatched" if state.get("last_point") else "missing"
    scheduled = {}
    try:
        remote = configured_remote(root, settings)
        directory = journal_dir(root, remote)
        if remote.cipher is None:
            raise RecoveryError("missing backup encryption settings")
        tools = (remote.binary, remote.cipher.binary)
        publication = (
            "configured"
            if all(Path(path).is_file() and os.access(path, os.X_OK) for path in tools)
            else "tools_unavailable"
        )
    except (RuntimeError, OSError, ValueError, KeyError, TypeError):
        directory = None
        publication = "configuration_unavailable"
    instance, target_status = active_target(root)
    if publication == "configured":
        publication = target_status
    if "profile" not in state:
        # An older scheduler did not bind the cached timestamps to an instance.
        # Keep its cadence, but never accept these timestamps as present coverage.
        scheduled = state
        if state.get("last_point"):
            status = "legacy"
    elif directory is None:
        status = "configuration_unavailable"
    elif state["profile"] != directory.name:
        status = publication = "profile_changed"
    elif instance is None:
        status = "target_unavailable"
    elif active.get("instance_id") != instance:
        status = "target_changed" if active else "missing"
    elif active.get("hourly") and not active.get("hourly_parents"):
        status = "legacy"
    elif active.get("full"):
        try:
            require(directory == directory.resolve(), "unsafe recovery journal")
            required = {active["full"], *active.get("hourly_parents", [])}
            if active.get("hourly"):
                required.add(active["hourly"])
            for point in required:
                private_file(directory / (point_key(point) + ".json"), "publication record")
        except (RuntimeError, OSError, ValueError):
            status = "journal_unavailable"
        else:
            status = "verified"
            scheduled = active
    if not settings.get("FERTILE_BACKUP_REMOTE"):
        status = publication = "disabled"

    current = active if status == "verified" else {}
    latest = max(current.get("full") or "", current.get("hourly") or "") or None
    age = now - point_time(latest) if latest else None
    return {
        "publication_status": publication,
        "publication_alert": publication != "configured",
        "coverage_status": status,
        "coverage_alert": age is None
        or not timedelta(0) <= age <= RPO
        or state.get("degraded", False),
        "current_recoverable_point": latest,
        "current_recoverable_at": iso_point(latest),
        "current_age_seconds": int(age.total_seconds()) if age is not None else None,
        "current_full_at": iso_point(current.get("full")),
        "current_hourly_at": iso_point(current.get("hourly")),
    }, scheduled


def file_map(snapshot):
    manifest = snapshot / "SHA256SUMS"
    entries = [line.split("  ", 1) for line in manifest.read_text().removesuffix("\n").split("\n")]
    entries.append((digest(manifest), manifest.name))
    return {
        name: {"sha256": sha, "bytes": (snapshot / name).stat().st_size} for sha, name in entries
    }


def effective(chain):
    files = {}
    for point in chain:
        for name in point.deleted:
            require(name in files, "recovery deletion has no predecessor")
            del files[name]
        files.update(point.files)
    return files


def payload_available(remote, point):
    expected = point.ciphertext_sizes()
    if not expected:
        return True
    try:
        return remote.object_hashes(payload_path(point.id)) == {name: name for name in expected}
    except CryptError as error:
        if error.code not in POINT_READ_ERRORS:
            raise
        return False


def verified_chain(remote, found, point, checked):
    chain = found.chain(point.id)
    for item in chain:
        if item.id in found.invalid:
            return None
        if item.id not in checked:
            if not payload_available(remote, item):
                found.invalid.add(item.id)
                return None
            checked.add(item.id)
    return chain


def verified_heads(remote, found, checked, *, instance_id=None):
    heads = {}
    for point in found.newest_first():
        if instance_id and (
            point.instance_id != instance_id
            or any(item.instance_id != instance_id for item in found.chain(point.id))
        ):
            continue
        if point.kind not in heads and verified_chain(remote, found, point, checked):
            heads[point.kind] = point.id
        if len(heads) == 2:
            break
    return heads


def observed_coverage(remote, found, checked, instance_id):
    if instance_id is None:
        return None
    coverage = {
        "instance_id": instance_id,
        **verified_heads(remote, found, checked, instance_id=instance_id),
    }
    if "hourly" in coverage:
        chain = found.chain(coverage["hourly"])
        coverage["hourly_parents"] = [point.id for point in chain[:-1]]
    return coverage


def hour_parent(remote, found, point_id, checked, instance_id):
    base = next(
        (
            point.id
            for point in found.newest_first()
            if point.kind == "full"
            and point.instance_id == instance_id
            and point.id < point_id
            and verified_chain(remote, found, point, checked)
        ),
        None,
    )
    if base is None:
        return None
    for point in found.newest_first():
        if (
            point.id < point_id
            and point.instance_id == instance_id
            and found.chain(point.id)[0].id == base
            and all(item.instance_id == instance_id for item in found.chain(point.id))
        ):
            if chain := verified_chain(remote, found, point, checked):
                return chain


def check_objects(directory, expected):
    entries = list(directory.iterdir())
    actual = {p.name: p.stat().st_size for p in entries if p.is_file() and not p.is_symlink()}
    require(
        actual == expected and len(entries) == len(expected),
        "remote recovery object count or size mismatch",
    )
    require(
        all(digest(directory / name) == name for name in expected),
        "remote recovery object SHA256 mismatch",
    )


def check_recipient_binding(remote, *, initialize=False):
    fingerprint = hashlib.sha256(
        b"fertile-age-recipient-v1\0" + remote.cipher.recipient.encode()
    ).hexdigest()
    bindings = remote.list_dirs(RECIPIENT_BINDING)
    if not bindings:
        require(
            not remote.list_files(REMOTE_NAMESPACE),
            "nonempty backup remote has no recipient binding",
        )
        if not initialize:
            return
        remote.mkdir(f"{RECIPIENT_BINDING}/{fingerprint}")
        bindings = remote.list_dirs(RECIPIENT_BINDING)
    require(bindings == [fingerprint], "backup remote recipient binding differs")


def publish(remote, root, work, snapshot, meta, kind, chain=(), *, instance_id):
    parent = chain[-1] if chain else None
    current = file_map(snapshot)
    before = effective(chain)
    changed = {name: value for name, value in current.items() if before.get(name) != value}
    point_id = meta["stamp"]
    directory = journal_dir(root, remote)
    require(directory == directory.resolve(), "unsafe recovery journal directory")
    record = directory / (point_key(point_id) + ".json")
    require(not record.exists(), "recovery point already staged")
    outgoing = work / "outgoing"
    outgoing.mkdir()
    source, encrypted = work / "payload", work / "payload.age"
    payload = {}
    for name, info in changed.items():
        sha256 = info["sha256"]
        if sha256 in payload:
            continue
        # Seal a private copy whose plaintext checksum matches the snapshot.
        shutil.copyfile(snapshot / name, source)
        require(file_info(source) == info, "snapshot object changed before encryption")
        remote.cipher.encrypt(source, encrypted)
        source.unlink()
        payload[sha256] = sealed = file_info(encrypted)
        encrypted.rename(outgoing / sealed["sha256"])
    commit = work / "manifest.json"
    atomic_json(
        commit,
        dict(
            format=FORMAT,
            id=point_id,
            kind=kind,
            instance_id=instance_id,
            parent=parent.reference() if parent else None,
            snapshot=meta,
            files=changed,
            deleted=sorted(before.keys() - current.keys()),
            payload=payload,
        ),
    )
    manifest = commit.read_bytes()
    point = Point.read(manifest, point_id)
    encrypted_commit = work / "manifest.age"
    remote.cipher.encrypt(commit, encrypted_commit)
    commit_info = file_info(encrypted_commit)
    expected = point.ciphertext_sizes()
    remote.capacity(sum(expected.values()) + commit_info["bytes"])
    confirm_publication(root, remote, instance_id)
    # Keep initialization separate from the long transfer so both schedules can publish.
    with locked(root / "run/backup-remote-recipient.lock"):
        check_recipient_binding(remote, initialize=True)
    # Persist the verification record before any remote upload. An interrupted
    # pre-commit upload can then be identified for retention after the grace period.
    directory.mkdir(mode=0o700, parents=True, exist_ok=True)
    atomic_json(record, {"manifest": manifest.decode("utf-8"), "commit": commit_info})
    sync_dir(directory.parent)
    sync_dir(directory.parent.parent)
    target = payload_path(point_id)
    if expected:
        remote.upload_tree(outgoing, target)
        require(payload_available(remote, point), "remote recovery ciphertext SHA256 mismatch")
    require(remote.list_files(target) == expected, "remote recovery object inventory mismatch")
    confirm_publication(root, remote, instance_id)
    target = commit_path(point_id)
    received = work / "published.age"
    # A write can be acknowledged remotely even if the command lost its response.
    try:
        remote.upload(encrypted_commit, target)
    except CryptError as error:
        try:
            remote.download(target, received)
        except CryptError:
            raise error from None
    else:
        remote.download(target, received)
    require(file_info(received) == commit_info, "published recovery manifest ciphertext differs")
    return point


def materialize(remote, chain, snapshot):
    snapshot.mkdir(mode=0o700)
    for point in chain:
        received = Path(tempfile.mkdtemp(dir=snapshot.parent))
        try:
            try:
                ciphertext = received / "ciphertext"
                ciphertext.mkdir()
                if point.files:
                    remote.download_tree(payload_path(point.id), ciphertext)
                check_objects(ciphertext, point.ciphertext_sizes())
                for sha256, info in point.payload.items():
                    remote.cipher.decrypt(ciphertext / info["sha256"], received / sha256)
                shutil.rmtree(ciphertext)
                check_objects(received, point.objects())
            except CryptError as error:
                if error.code not in POINT_READ_ERRORS:
                    raise
                raise UnavailablePoint(point.id, "recovery payload is unreadable") from error
            except RecoveryError as error:
                raise UnavailablePoint(point.id, str(error)) from error
            stale = set(point.deleted) | set(point.files)
            for name in sorted(stale):
                path = snapshot / name
                if path.is_file():
                    path.unlink()
                    for parent in path.parents:
                        if parent == snapshot or any(parent.iterdir()):
                            break
                        parent.rmdir()
                else:
                    if name in point.deleted:
                        raise UnavailablePoint(point.id, "recovery deletion has no predecessor")
            for name, info in point.files.items():
                path = snapshot / name
                path.parent.mkdir(parents=True, exist_ok=True)
                os.link(received / info["sha256"], path)
        finally:
            shutil.rmtree(received)
    expected = chain[-1].snapshot
    try:
        for tree in expected["trees"]:
            require(tree in ALLOWED_TREES, "unknown snapshot tree")
            (snapshot / tree).mkdir(exist_ok=True)
        if "wal" in expected:
            for tree in ("manifests", "segments"):
                (snapshot / "wal" / tree).mkdir(parents=True, exist_ok=True)
        require(verify(snapshot) == expected, "recovered snapshot differs from committed metadata")
    except (ValueError, KeyError, TypeError) as error:
        raise UnavailablePoint(chain[-1].id, "invalid recovered snapshot") from error
    return snapshot


def stage_restore(remote, selection, work, snapshot, recorded):
    if selection != "latest":
        chain = exact_chain(remote, selection, work, recorded)
        materialize(remote, chain, snapshot)
        return chain[-1]

    found = inventory(remote, work, restore_records=recorded)
    for point in found.newest_first():
        chain = found.chain(point.id)
        if any(item.id in found.invalid for item in chain):
            continue
        try:
            materialize(remote, chain, snapshot)
        except UnavailablePoint as error:
            found.invalid.add(error.point_id)
            shutil.rmtree(snapshot)
        else:
            return point
    raise RecoveryError("no readable recovery point with an intact chain")


def keep_points(found, days, weeks, restored):
    daily, weekly, keep, daily_fulls = set(), set(), set(), set()
    for point in sorted(found.points.values(), key=lambda p: p.id, reverse=True):
        if point.kind != "full":
            continue
        date = point_time(point.id).date()
        week = date.isocalendar()[:2]
        if date not in daily and len(daily) < days:
            daily_fulls.add(point.id)
            daily.add(date)
        if week not in weekly and len(weekly) < weeks:
            keep.add(point.id)
            weekly.add(week)
    keep.update(daily_fulls)
    # Keep hours anchored to any full on a retained date, including a retry
    # that completed later with a second full on the same UTC date.
    for point in found.points.values():
        if point.kind == "hourly":
            chain = found.chain(point.id)
            if point_time(chain[0].id).date() in daily:
                keep.update(item.id for item in chain)
    for point_id in (found.latest(), restored):
        keep.update(item.id for item in found.chain(point_id))
    return keep


def receipt_file(root):
    return root / "run/backup-remote-restore.json"


def prune_remote(remote, root, name, work, settings, *, automatic=False):
    receipt = receipt_file(root)
    proof = json.loads(receipt.read_bytes()) if receipt.is_file() else {}
    recent = proof.get("remote_id") == reference_id(name) and (
        timedelta(0) <= datetime.now(UTC) - point_time(proof["restored_at"]) <= RESTORE_MAX_AGE
    )
    if automatic and not recent:
        return
    require(recent, "remote prune requires a successful isolated restore within seven days")
    found = inventory(remote, work, root)
    require(not found.invalid, "remote prune blocked by invalid recovery points")
    restored = found.points.get(proof["point"]["id"])
    require(
        restored and restored.reference() == proof["point"],
        "restored recovery point no longer verified",
    )
    days = int(settings.get("FERTILE_BACKUP_DAYS", 7))
    weeks = int(settings.get("FERTILE_BACKUP_WEEKS", 4))
    require(days >= 1 and weeks >= 0, "retention requires days>=1 and weeks>=0")
    # A restore drill only authorizes retention for its own active target.
    # Preserve legacy records and all other targets, including their parents.
    instance_id = active_instance(root)
    require(instance_id, "cannot identify current backup target")
    eligible = {
        point.id: point
        for point in found.points.values()
        if all(item.instance_id == instance_id for item in found.chain(point.id))
    }
    require(
        restored.id in eligible, "remote prune requires an isolated restore of the current target"
    )
    keep = keep_points(Inventory(eligible, set(), set()), days, weeks, restored.id)
    for point_id in found.points.keys() - eligible.keys():
        keep.update(item.id for item in found.chain(point_id))
    if settings.get("FERTILE_BACKUP_JOURNAL_COPY"):
        records = trusted_copy_records(root, remote, settings, found)
        disaster_chain = next(
            (chain for chain in copied_chains(found, records) if chain[-1].id in eligible), None
        )
        require(
            disaster_chain, "remote prune requires a complete independent publication record copy"
        )
        keep.update(item.id for item in disaster_chain)
    # The retention set includes all ancestors. Check each point's current
    # content once, before deleting any commit or object.
    for point_id in sorted(keep):
        require(
            payload_available(remote, found.points[point_id]),
            "remote prune blocked by unreadable or corrupt retained recovery payload",
        )

    # Deleting one object can take minutes. Stop a stale plan before sending
    # another request, including before removing its trusted local receipt.
    def confirm_removal():
        confirm_publication(root, remote, instance_id, retention=settings)

    obsolete = set(found.points) - keep
    previous = read_state(root, name).get("disaster")
    records = previous.get("records") if isinstance(previous, dict) else None
    if isinstance(records, dict) and any(point_key(point_id) in records for point_id in obsolete):
        confirm_removal()
        update_state(root, name, forget_disaster=True)
    for point_id in sorted(obsolete, reverse=True):
        confirm_removal()
        remote.delete(commit_path(point_id))
    for key, (point, _) in sorted(found.recorded.items()):
        if point.id in keep or point.instance_id != instance_id:
            continue
        if point.id in obsolete or datetime.now(UTC) - point_time(point.id) > RESTORE_MAX_AGE:
            if key in found.objects:
                confirm_removal()
                remote.purge(payload_path(point.id))
            confirm_removal()
            (journal_dir(root, remote) / (key + ".json")).unlink()
    if obsolete:
        # Only an intentional removal can retire a cached observation. Do not
        # suppress an alert for a point that vanished before this retention pass.
        retained = Inventory({k: found.points[k] for k in keep}, set(), set())
        with locked(root / "run/backup-remote-state.lock"):
            state = read_state(root, name)
            if state.get("profile") == journal_dir(root, remote).name:
                heads = verified_heads(remote, retained, set(keep))
                for kind in ("full", "hourly"):
                    if state.get(kind) in obsolete:
                        state[kind] = heads.get(kind)
                state["last_point"] = (
                    max(state.get("full") or "", state.get("hourly") or "") or None
                )
                active = state.get("coverage", {})
                if active.get("instance_id") == instance_id and (
                    active.get("hourly") in obsolete or active.get("full") in obsolete
                ):
                    state["coverage"] = observed_coverage(remote, retained, set(keep), instance_id)
                atomic_json(state_path(root), state)
    print(json.dumps({"pruned": len(obsolete), "retained": len(keep)}))


def run_backup(args, root, name, remote, work):
    kind = args.action
    settings = backup_settings(root)
    with (
        locked(root / f"run/backup-remote-{kind}.lock"),
        locked(root / "run/backup-remote.lock", fcntl.LOCK_SH),
    ):
        try:
            check_recipient_binding(remote)
        except CryptError:
            if kind == "hourly":
                update_state(root, name, degraded=True)
            raise
        snapshot = work / "snapshot"
        snapshot.mkdir()
        with restore_session(root) as fd:
            box = Box(quiet=True)
            box.fds = [fd]
            instance_id = remote_instance(box, parse_products_setting(box.wal_products))
            previous = next(snapshots(box.backups), None) if box.backups.exists() else None
            meta = capture_snapshot(box, snapshot, previous, remote=True, seal_wal=args.seal_wal)
        chain = ()
        profile = journal_dir(root, remote).name
        if kind == "hourly":
            before = read_state(root, name)
            try:
                found = inventory(remote, work, root)
                checked = set()
                heads = verified_heads(remote, found, checked)
                coverage = observed_coverage(remote, found, checked, instance_id)
                chain = hour_parent(remote, found, meta["stamp"], checked, instance_id)
            except CryptError:
                update_state(root, name, degraded=True)
                raise
            record_observation(root, name, found, heads, before, profile=profile, coverage=coverage)
            require(chain, "hourly backup requires a verified full recovery point for this target")
        point = publish(remote, root, work, snapshot, meta, kind, chain, instance_id=instance_id)
        state = update_state(root, name, published=point, profile=profile, chain=chain)
    print(
        json.dumps({"point": point.id, "kind": kind, **status_report(root, name, settings, state)})
    )


def run_restore(args, root, name, remote, work):
    with (
        locked(root / "run/backup-remote-restore.lock"),
        locked(root / "run/backup-remote.lock", fcntl.LOCK_SH),
    ):
        recorded = read_journal(root, remote)
        if not recorded:
            try:
                journal_dir(root, remote).lstat()
            except FileNotFoundError:
                pass
            else:
                raise RecoveryError("local recovery journal has no trusted publication records")
        if args.snapshot_to is not None:
            target = args.snapshot_to
            check_backup_path(target)
            require(
                target.is_absolute()
                and target == target.resolve()
                and target.parent.is_dir()
                and not target.exists(),
                "snapshot destination must be an absent absolute path",
            )
            with tempfile.TemporaryDirectory(
                dir=target.parent, prefix=".backup-receive-"
            ) as temporary:
                stage = Path(temporary) / "snapshot"
                point = stage_restore(remote, args.point, work, stage, recorded)
                sync_tree(stage)
                stage.rename(target)
                sync_dir(target.parent)
            print(
                json.dumps(
                    {
                        "point": point.id,
                        "snapshot": str(target),
                        "publication_verified": bool(recorded),
                    }
                )
            )
            return
        require(recorded, "database restore requires trusted local publication records")
        targets = (args.target_data_root, args.target_database, None)
        stage = work / "snapshot"
        point = stage_restore(remote, args.point, work, stage, recorded)
        stage = stage.rename(work / point.id)
        with restore_session(root, targets, quiet=True) as fd:
            box = Box(restoring=True, quiet=True)
            box.fds = [fd]
            require(
                args.target_database != box.db
                and not overlaps(args.target_data_root.resolve(), box.data),
                "remote restore requires a data root and database separate from the active instance",
            )
            meta = verify_restore(box, stage, targets)
            restore(box, stage, meta, False, targets)
            atomic_json(
                receipt_file(root),
                {
                    "remote_id": reference_id(name),
                    "point": point.reference(),
                    "restored_at": utc_stamp(),
                },
            )


def parse_args():
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(dest="action", required=True)
    for command in ("full", "hourly"):
        commands.add_parser(command).add_argument("--seal-wal", action="store_true")
    commands.add_parser("status").add_argument("--cached", action="store_true")
    commands.add_parser("prune")
    recovery = commands.add_parser("restore")
    recovery.add_argument("point", help="exact recovery point identifier or latest")
    recovery.add_argument(
        "--identity", type=Path, required=True, help="temporary age identity file"
    )
    recovery.add_argument("--snapshot-to", type=Path)
    recovery.add_argument("--target-data-root", type=Path)
    recovery.add_argument("--target-database")
    args = parser.parse_args()
    if args.action == "restore":
        if args.snapshot_to is not None:
            if args.target_data_root is not None or args.target_database is not None:
                recovery.error("--snapshot-to is exclusive with database and data roots")
        elif args.target_data_root is None or args.target_database is None:
            recovery.error("specify --snapshot-to or both --target-data-root and --target-database")
    return args


def main():
    args = parse_args()
    os.umask(0o077)
    name = ""
    root = None
    settings = {}
    try:
        root = resolve_root().resolve(strict=True)
        settings = backup_settings(root)
        name = settings.get("FERTILE_BACKUP_REMOTE", "")
        if args.action == "status" and args.cached:
            print(json.dumps(status_report(root, name, settings, read_state(root, name))))
            return
        remote = configured_remote(
            root, settings, identity=args.identity if args.action == "restore" else None
        )
        backups = root / "backups"
        require(backups == backups.resolve(), "unsafe backup staging directory")
        backups.mkdir(mode=0o700, exist_ok=True)
        with tempfile.TemporaryDirectory(prefix=".remote-", dir=backups) as temporary:
            work = Path(temporary)
            if args.action in {"full", "hourly"}:
                run_backup(args, root, name, remote, work)
            elif args.action == "restore":
                run_restore(args, root, name, remote, work)
            else:
                with locked(root / "run/backup-remote.lock"):
                    if args.action == "status":
                        before = read_state(root, name)
                        found = inventory(remote, work, root)
                        checked = set()
                        heads = verified_heads(remote, found, checked)
                        instance_id = active_instance(root)
                        coverage = observed_coverage(remote, found, checked, instance_id)
                        disaster = observe_disaster_copy(
                            remote, root, settings, found, checked, instance_id
                        )
                        state = record_observation(
                            root,
                            name,
                            found,
                            heads,
                            before,
                            disaster=disaster,
                            profile=journal_dir(root, remote).name,
                            coverage=coverage,
                        )
                        print(json.dumps(status_report(root, name, settings, state)))
                    else:
                        prune_remote(remote, root, name, work, settings)
        if args.action == "full":
            try:
                with locked(root / "run/backup-remote.lock", fcntl.LOCK_EX | fcntl.LOCK_NB):
                    with tempfile.TemporaryDirectory(prefix=".remote-", dir=backups) as temporary:
                        prune_remote(remote, root, name, Path(temporary), settings, automatic=True)
            except BlockingIOError:
                pass
            except (RuntimeError, ValueError, OSError, KeyError, TypeError) as error:
                print(f"Remote retention deferred ({type(error).__name__})", file=sys.stderr)
    except (
        RuntimeError,
        ValueError,
        OSError,
        KeyError,
        TypeError,
        sqlite3.Error,
        subprocess.SubprocessError,
    ) as error:
        if args.action == "status":
            state = {"degraded": True}
            if name and not args.cached:
                try:
                    state = update_state(root, name, degraded=True)
                except OSError:
                    pass
            print(json.dumps(status_report(root, name, settings, state)))
        if isinstance(error, CryptError):
            sys.exit(f"Encrypted backup ({error.code}): {error}")
        if isinstance(error, RecoveryError):
            sys.exit(f"Encrypted backup: {error}")
        # Local path names and subprocess arguments can include private identifiers.
        sys.exit(f"Encrypted backup failed ({type(error).__name__})")


if __name__ == "__main__":
    from backup_job import guard_if_scheduled

    guard_if_scheduled()
    main()
