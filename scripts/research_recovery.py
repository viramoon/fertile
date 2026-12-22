"""Quiescent, explicit backups of research histories. Never include secrets or input vaults."""

from contextlib import closing, ExitStack
import hashlib
import os
from pathlib import Path
import re
import secrets
import shutil
import sqlite3
import tempfile
import time

from research_cycle import bridge, connected, connection, stored, wait_idle
from research_service_config import (
    Blocked,
    check,
    decode,
    digest,
    external,
    flush,
    locked,
    private,
    read,
    record,
    save,
)


STATE = re.compile(
    r"(?:exchange\.id|observations|charges\.sqlite|(?:replayed|report|week)-[a-f0-9]{64}\.json)"
)
WITNESS = re.compile(r"v[23]-[a-z0-9-]{1,153}\.json(?:\.seen)?")
INBOX = Path("inbox/requests.sqlite")


def unchanged(role, target, anchor):
    check(not connected(role), "stop_before_archive")
    role.locations()
    private(target.parent, directory=True)
    private(anchor.parent, directory=True)
    external(target)
    external(anchor)
    private_roots = (
        role.home,
        role.root,
        role.source,
        role.registry,
        role.grants,
        role.drive,
        role.signals,
        role.policy,
        role.coordination,
        role.release,
        role.rclone,
    )
    for folder in (target, anchor):
        for reserved in private_roots:
            if reserved:
                check(
                    not folder.is_relative_to(reserved) and not reserved.is_relative_to(folder),
                    "archive_overlap",
                )
    check(
        not anchor.is_relative_to(target)
        and not target.is_relative_to(anchor)
        and target.parent != anchor.parent,
        "separate_checkpoint_required",
    )


def source(role, logical):
    path = Path(logical)
    if path == INBOX and role.projection:
        return role.projection / "research-v2/requests.sqlite"
    if (path.parent == Path("state") and STATE.fullmatch(path.name)) or (
        path.parent == Path("state/witness") and WITNESS.fullmatch(path.name)
    ):
        return role.root / path.relative_to("state")
    raise Blocked("unknown_archive_member")


def fingerprint(path):
    info = private(path)
    with path.open("rb") as file:
        check(os.path.samestat(info, os.fstat(file.fileno())), "file_changed")
        return [info.st_size, hashlib.file_digest(file, "sha256").hexdigest()]


def inventory(role):
    if role.projection and source(role, INBOX).exists():
        yield INBOX
    for path in role.root.iterdir():
        if STATE.fullmatch(path.name):
            yield Path("state") / path.name
    cache = role.root / "witness"
    if cache.exists():
        private(cache, directory=True)
        for path in cache.iterdir():
            if WITNESS.fullmatch(path.name):
                yield Path("state/witness") / path.name


def database(src, dest):
    # Use SQLite's own snapshot API, never a live database file or its sidecars.
    info = src.lstat()
    check(
        src.is_file()
        and not src.is_symlink()
        and info.st_uid == os.getuid()
        and info.st_nlink == 1,
        "database_path",
    )
    for suffix in ("-wal", "-shm", "-journal"):
        sidecar = Path(str(src) + suffix)
        if os.path.lexists(sidecar):
            private(sidecar)
    with (
        closing(sqlite3.connect(src.as_uri() + "?mode=ro", uri=True, timeout=3)) as original,
        closing(sqlite3.connect(dest)) as copy,
    ):
        original.execute("PRAGMA trusted_schema=OFF")
        copy.execute("PRAGMA trusted_schema=OFF")
        original.backup(copy)
        check(copy.execute("PRAGMA quick_check").fetchall() == [("ok",)], "database_integrity")
        copy.execute("PRAGMA journal_mode=DELETE")
    dest.chmod(0o600)


def transfer(src, dest):
    private(src)
    with src.open("rb") as reader, dest.open("xb") as writer:
        shutil.copyfileobj(reader, writer)
        writer.flush()
        os.fsync(writer.fileno())
    dest.chmod(0o600)


def linked(role, anchor, checkpoint, *, restored=None):
    # Distinct local custodians of the same snapshot must not be able to
    # resume independently, even before either one has uploaded an event.
    binding = {
        **checkpoint,
        "anchor": str(anchor),
        "custodian": secrets.token_hex(32),
        "restored": str(restored) if restored else None,
        "reconciled": restored is None,
    }
    # Losing the home-side link must not silently opt a previously sealed
    # ledger out of the cold-recovery protocol.
    save(role.root / ".checkpoint", {"bound": True})
    save(role.home / "checkpoint.json", binding)


def binding_for(role):
    binding = stored(role.home / "checkpoint.json", {})
    check(bool(binding) == (role.root / ".checkpoint").exists(), "checkpoint_mismatch")
    if binding:
        check(binding.get("reconciled") is True, "reconciliation_required")
    return binding


def check_seal(binding, anchor):
    check(binding.get("anchor") == str(anchor), "checkpoint_mismatch")
    current = record(anchor)
    sealed = {"latest": binding["latest"]}
    active = {**sealed, "active": binding["custodian"]}
    check(current in (sealed, active), "checkpoint_mismatch")
    return current, active


def verify_restored(role, binding):
    # Never rely on a successful restore from an earlier process. Locking,
    # validating the trusted manifest again and checking SQLite sidecars guard
    # against subsequent loss, replacement and partially committed writes.
    target = Path(binding["restored"])
    private(target, directory=True)
    raw = read(target / "history.json", 32 * 1024**2)
    check(digest(raw) == binding["latest"], "checkpoint_mismatch")
    for name, identity in decode(raw)["files"].items():
        dest = source(role, name)
        check(dest.is_file() and fingerprint(dest) == identity, "restored_history_changed")
        if dest.suffix == ".sqlite":
            check(
                not any(
                    os.path.lexists(str(dest) + suffix) for suffix in ("-wal", "-shm", "-journal")
                ),
                "restored_history_changed",
            )


def resume(role, *, commit=False):
    binding = binding_for(role)
    if not binding:
        return
    anchor = external(Path(binding["anchor"]))
    private(anchor.parent, directory=True)
    with locked(anchor.parent):
        current, active = check_seal(binding, anchor)
        if current == active:
            return
        if binding["restored"]:
            with locked(role.root):
                verify_restored(role, binding)
        # This cold point is unusable for any further restore as soon as the
        # original or one recovered role can incur costs, including offline
        # charges. Only that role may subsequently seal a fresh stopped backup.
        if commit:
            save(anchor, active)


def backup(role, target, anchor):
    unchanged(role, target, anchor)
    check(not (role.home / "recovery.json").exists(), "reconciliation_required")
    check(not os.path.lexists(target), "archive_exists")
    previous = binding_for(role)
    if previous:
        current, active = check_seal(previous, anchor)
        if previous["restored"] and current != active:
            verify_restored(role, previous)
    else:
        check(not os.path.lexists(anchor), "checkpoint_mismatch")
    with tempfile.TemporaryDirectory(dir=target.parent) as name:
        folder = Path(name) / "snapshot"
        folder.mkdir(mode=0o700)
        files = {}
        for rel in inventory(role):
            check(len(files) < 65536, "archive_capacity")
            src, dest = source(role, rel), folder / rel
            dest.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
            if rel.suffix == ".sqlite":
                database(src, dest)
            else:
                transfer(src, dest)
                check(fingerprint(src) == fingerprint(dest), "file_changed")
            files[str(rel)] = fingerprint(dest)
        check(files, "no_history")
        manifest = folder / "history.json"
        save(
            manifest,
            {
                "schema": "research-history.v1",
                "role": role.role,
                "replica": role.replica,
                "exchange": connection(role, role.transport()),
                "created": int(time.time()),
                "previous": previous.get("latest", ""),
                "files": files,
            },
        )
        checkpoint = {"latest": fingerprint(manifest)[1]}
        for child in (folder / "state/witness", folder / "state", folder / "inbox", folder):
            if child.is_dir():
                flush(child)
        folder.rename(target)
        flush(target.parent)
        linked(role, anchor, checkpoint)
        save(anchor, checkpoint)
    return {"status": "backed_up", "files": len(files)}


def restore(role, target, anchor):
    unchanged(role, target, anchor)
    private(target, directory=True)
    raw = read(target / "history.json", 32 * 1024**2)
    checkpoint = {"latest": digest(raw)}
    check(checkpoint == record(anchor), "checkpoint_mismatch")
    data = decode(raw)
    check(
        data["schema"] == "research-history.v1"
        and data["role"] == role.role
        and data["replica"] is role.replica
        and data["exchange"] == connection(role, role.transport()),
        "restore_scope",
    )
    waiting = role.home / "recovery.json"
    files = data["files"]
    check(0 < len(files) <= 65536, "archive_capacity")
    for name, identity in files.items():
        source(role, name)
        check(fingerprint(target / name) == identity, "archive_integrity")
    # The pending marker precedes all writes and survives interruption. A repeated
    # restore may finish the same bytes, never replace known history.
    progress = {"checkpoint": checkpoint, "anchor": str(anchor), "restored": str(target)}
    if waiting.exists():
        pending = record(waiting)
        check(all(pending.get(k) == v for k, v in progress.items()), "restore_in_progress")
    else:
        check(
            not any(inventory(role)) and not (role.home / "checkpoint.json").exists(),
            "restore_requires_fresh_role",
        )
        save(waiting, {**progress, "ready": False})
    for name, identity in files.items():
        dest = source(role, name)
        dest.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        private(dest.parent, directory=True)
        if not os.path.lexists(dest):
            with tempfile.TemporaryDirectory(dir=dest.parent) as folder:
                temp = Path(folder) / "record"
                transfer(target / name, temp)
                check(fingerprint(temp) == identity, "archive_integrity")
                # The role, Finance root and inbox are locked. Never leave a
                # two-link SQLite file behind if interrupted during installation.
                check(not os.path.lexists(dest), "restore_conflict")
                temp.replace(dest)
                flush(dest.parent)
        check(fingerprint(dest) == identity, "restore_conflict")
    linked(role, anchor, checkpoint, restored=target)
    save(waiting, {**progress, "ready": True})
    return {"status": "reconciliation_required", "files": len(files)}


def archive(role, operation, target, anchor):
    with ExitStack() as stack:
        stack.enter_context(locked(role.home))
        wait_idle(role)
        private(anchor.parent, directory=True)
        stack.enter_context(locked(anchor.parent))
        stack.enter_context(locked(role.root))
        if role.projection:
            stack.enter_context(locked(role.coordination or role.projection / "research-v2"))
        if operation == "backup":
            return backup(role, target, anchor)
        return restore(role, target, anchor)


def reconcile(role):
    with ExitStack() as stack:
        stack.enter_context(locked(role.home))
        wait_idle(role)
        pending = role.home / "recovery.json"
        status = record(pending)
        check(not connected(role) and status["ready"] is True, "recovery_incomplete")
        marker = record(role.home / "checkpoint.json")
        anchor = external(Path(marker["anchor"]))
        private(anchor.parent, directory=True)
        stack.enter_context(locked(anchor.parent))
        if role.projection:
            stack.enter_context(locked(role.coordination or role.projection / "research-v2"))
        check(
            status["anchor"] == marker["anchor"]
            and status["restored"] == marker["restored"]
            and status["checkpoint"] == {"latest": marker["latest"]} == record(anchor),
            "checkpoint_mismatch",
        )
        check(role.approvals(), "missing_grant")
        with locked(role.root):
            verify_restored(role, marker)
        bridge(role, "runtime")
        result = bridge(role, "reconcile")
        check(result["status"] == "reconciled", "reconciliation_required")
        with locked(role.root):
            verify_restored(role, marker)
            check(status["checkpoint"] == record(anchor), "checkpoint_mismatch")
            if (role.root / "charges.sqlite").exists():
                role.account(bind=True)
            save(role.home / "checkpoint.json", {**marker, "reconciled": True})
            pending.unlink()
            flush(role.home)
        return result
