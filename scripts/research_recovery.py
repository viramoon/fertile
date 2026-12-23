"""Quiescent, explicit backups of research histories. Never include secrets or input vaults."""

from contextlib import closing, ExitStack
import hashlib
from itertools import zip_longest
import os
from pathlib import Path
import re
import secrets
import shutil
import sqlite3
import tempfile
import time

import research_account
from research_account import recover_confirmed
from research_cycle import bridge, connected, connection, stored, wait_idle
from research_signals import authorization
from research_service_config import (
    Blocked,
    check,
    decode,
    digest,
    encode,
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
EXCHANGE_HISTORY = re.compile(
    r"(?:charges\.sqlite(?:-wal|-shm|-journal)?|(?:verified|replayed|report)-[0-9a-f]{64}\.json)"
)
WITNESS = re.compile(r"v[23]-[a-z0-9-]{1,153}\.json(?:\.seen)?")
INBOX = Path("inbox/requests.sqlite")


def unchanged(role, target, anchor, *, backup=False):
    check(not connected(role), "stop_before_archive")
    check(not (role.home / "accounting.json").exists(), "account_unsealed")
    if backup:
        # First establish ownership, without opening a hot rollback journal
        # read-only. The account audit follows SQLite recovery under lock.
        role.volumes()
        role.account_identity()
    else:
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


def check_witness_names(names, bound):
    # An intent or directly verified control can exist without a listing
    # stamp. A stamp alone must never stand in for the immutable original.
    check(
        (bound or not names)
        and all(
            WITNESS.fullmatch(name) and (not name.endswith(".seen") or name[:-5] in names)
            for name in names
        ),
        "witness_incomplete",
    )


def check_unbound(paths):
    # Preflight observations and inbox registrations can precede exchange
    # creation. Even an unarchived verification cache or sidecar proves use.
    check(not any(EXCHANGE_HISTORY.fullmatch(path.name) for path in paths), "witness_incomplete")


def witness_names(role):
    cache = role.root / "witness"
    bound = os.path.lexists(role.root / "exchange.id")
    if not bound:
        check_unbound(role.root.iterdir())
        if not os.path.lexists(cache):
            return set()
    try:
        info = private(cache, directory=True)
        check(info.st_mode & 0o500 == 0o500, "witness_unavailable")
        # Unlike glob, listdir propagates a failed or interrupted enumeration.
        names = set(os.listdir(cache))
    except OSError:
        raise Blocked("witness_unavailable") from None
    check_witness_names(names, bound)
    return names


def sealed_witnesses(data):
    files = data["files"]
    prefix = "state/witness/"
    names = {name.removeprefix(prefix) for name in files if name.startswith(prefix)}
    bound = "state/exchange.id" in files
    check_witness_names(names, bound)
    # Older nonempty manifests authenticate each file. An old empty listing
    # cannot distinguish a lost directory from a successfully enumerated one.
    count = data.get("witness_files", len(names) or None)
    if bound:
        check(type(count) is int and count == len(names), "witness_incomplete")
    else:
        check(count is None, "witness_incomplete")
        check_unbound(map(Path, files))
    return names


def inventory(role):
    if role.projection and source(role, INBOX).exists():
        yield INBOX
    for path in role.root.iterdir():
        if STATE.fullmatch(path.name):
            yield Path("state") / path.name
    for name in witness_names(role):
        yield Path("state/witness") / name


def table_prefix(db, table, previous):
    """Commit whole rows. Only a previously pending delivery may advance."""
    # Names are selected from fixed allowlists, never the manifest or the DB.
    rows = db.execute(f"SELECT rowid,* FROM {table} ORDER BY rowid")
    names = [c[0] for c in rows.description]
    mutable = {
        "charges": ("state",),
        "outbox": ("sent", "failures", "after"),
    }.get(table, ())
    positions = [names.index(name) for name in mutable if name in names]
    check(not positions or len(positions) == len(mutable), "database_integrity")
    old = dict(previous["pending"]) if previous is not None else {}
    pending = {}
    prefix = hashlib.sha256()
    current = hashlib.sha256()
    count = 0
    for count, row in enumerate(rows, 1):
        # Exact bytes for payloads, no raw request, result or payload in the seal.
        fields = [{"sha256": digest(v)} if type(v) is bytes else v for v in row]
        current.update(encode(fields))
        if positions:
            key = str(row[0])
            state = [row[i] for i in positions]
            before = old.pop(key, None)
            if table == "charges":
                if state[0] == "pending_acceptance":
                    pending[key] = state
                if before is not None:
                    check(
                        before == ["pending_acceptance"]
                        and state[0] in ("pending_acceptance", "accepted", "expired"),
                        "sealed_history_changed",
                    )
            else:
                sent, failures, earliest = state
                check(
                    all(type(v) is int for v in state)
                    and sent in (-1, 0, 1)
                    and min(failures, earliest) >= 0,
                    "database_integrity",
                )
                if not sent:
                    pending[key] = state
                if before is not None:
                    check(
                        before[0] == 0
                        and (
                            state[1:] == before[1:]
                            or (failures > before[1] and earliest > before[2])
                        ),
                        "sealed_history_changed",
                    )
            # Replay the old pending state for comparison only. Terminal
            # rows, identities, costs and immutable payloads must match as-is.
            if before is not None:
                for position, value in zip(positions, before, strict=True):
                    fields[position] = value
        if previous is not None and count <= previous["rows"]:
            prefix.update(encode(fields))
    if previous is not None:
        check(
            not old and count >= previous["rows"] and prefix.hexdigest() == previous["sha256"],
            "sealed_history_changed",
        )
    return {"rows": count, "sha256": current.hexdigest(), "pending": pending}


def database_prefix(db, name, previous):
    inbox = name == str(INBOX)
    wanted = {"requests", "controls"} if inbox else set(research_account.HISTORY)
    # Stream the canonical schema array too. Keep only the known table names.
    tables = set()
    schema = hashlib.sha256(b"[")
    rows = db.execute("SELECT type,name,sql FROM sqlite_schema ORDER BY type,name")
    for index, row in enumerate(rows):
        if index:
            schema.update(b",")
        schema.update(encode(row))
        if row[0] == "table" and row[1] in wanted:
            tables.add(row[1])
    schema.update(b"]")
    signature = schema.hexdigest()
    check(tables, "database_integrity")
    if previous is not None:
        check(
            signature == previous["schema"] and tables == previous["tables"].keys(),
            "sealed_history_changed",
        )
    check(db.execute("PRAGMA quick_check").fetchall() == [("ok",)], "database_integrity")
    if inbox and "controls" in tables:
        columns = {c[1] for c in db.execute("PRAGMA table_info(controls)")}
        if "revision" in columns:
            check(
                not db.execute(
                    "SELECT 1 FROM (SELECT digest, revision, created, "
                    "row_number() OVER w AS expected, lag(created) OVER w AS prior, "
                    "lag(action) OVER w AS action FROM controls "
                    "WINDOW w AS (PARTITION BY digest ORDER BY rowid)) c "
                    "LEFT JOIN requests r ON r.digest=c.digest "
                    "WHERE r.digest IS NULL OR c.revision<>c.expected OR c.action='cancel' "
                    "OR c.created<coalesce(c.prior,1) LIMIT 1"
                ).fetchone(),
                "sealed_history_changed",
            )
    # Summaries are a refreshable projection, never an authority for controls.
    return {
        "schema": signature,
        "tables": {
            table: table_prefix(db, table, previous["tables"][table] if previous else None)
            for table in sorted(tables)
        },
    }


def sealed_databases(data):
    names = {name for name in data["files"] if name.endswith(".sqlite")}
    prefixes = data.get("database_history", {})
    reason = "checkpoint_history_required"
    check(type(prefixes) is dict and prefixes.keys() == names, reason)
    for entry in prefixes.values():
        if type(entry) is not dict or entry.keys() != {"schema", "tables"}:
            raise Blocked(reason)
        tables = entry["tables"]
        if type(tables) is not dict or not tables:
            raise Blocked(reason)
        for proof in tables.values():
            check(
                type(proof) is dict
                and proof.keys() == {"rows", "sha256", "pending"}
                and type(proof["rows"]) is int
                and proof["rows"] >= 0
                and type(proof["pending"]) is dict,
                reason,
            )
    return prefixes


def reserve_database(stack, path):
    # Open only an existing private database. An independent caller of the
    # registration CLI need not use the role's coordination directory.
    private(path)
    for suffix in ("-wal", "-shm", "-journal"):
        sidecar = Path(str(path) + suffix)
        if os.path.lexists(sidecar):
            private(sidecar)
    try:
        # ExitStack closes the reservation first. Keep a real read transaction
        # until then so closing the last writable connection cannot checkpoint
        # a committed WAL left by an interrupted service and invalidate intent.
        reader = stack.enter_context(
            closing(sqlite3.connect(path.as_uri() + "?mode=ro", uri=True, timeout=0))
        )
        db = stack.enter_context(
            closing(sqlite3.connect(path.as_uri() + "?mode=rw", uri=True, timeout=0))
        )
        db.execute("PRAGMA trusted_schema=OFF")
        db.execute("BEGIN IMMEDIATE")
        db.execute("PRAGMA query_only=ON")
        reader.execute("PRAGMA trusted_schema=OFF")
        reader.execute("BEGIN")
        reader.execute("SELECT count(*) FROM sqlite_schema").fetchone()
        return reader
    except sqlite3.Error:
        raise Blocked("history_unavailable") from None


def check_databases(role, databases, prefixes, *, exact=False):
    check(databases.keys() == prefixes.keys(), "backup_source_changed")
    # A live account may include spending since the last cold point. Neither
    # the independent seal nor the account's local binding replaces the other.
    if "state/charges.sqlite" in databases:
        role.account()
    for name, db in databases.items():
        current = database_prefix(db, name, prefixes[name])
        if exact:
            check(current == prefixes[name], "backup_source_changed")


def database(original, dest, name, previous):
    # SQLite's snapshot API needs a read connection separate from the
    # reservation. Validate the exact snapshot against the prior prefix too.
    with closing(sqlite3.connect(dest)) as copy:
        copy.execute("PRAGMA trusted_schema=OFF")
        original.backup(copy)
        copy.execute("PRAGMA journal_mode=DELETE")
        prefix = database_prefix(copy, name, previous)
    dest.chmod(0o600)
    return prefix


def transfer(src, dest):
    private(src)
    with src.open("rb") as reader, dest.open("xb") as writer:
        shutil.copyfileobj(reader, writer)
        writer.flush()
        os.fsync(writer.fileno())
    dest.chmod(0o600)


def binding_at(anchor, checkpoint, *, restored=None):
    # Distinct local custodians of the same snapshot must not be able to
    # resume independently, even before either one has uploaded an event.
    return {
        **checkpoint,
        "anchor": str(anchor),
        "custodian": secrets.token_hex(32),
        "restored": str(restored) if restored else None,
        "reconciled": restored is None,
    }


def linked(role, binding, manifest):
    # Losing the home-side link must not silently opt a previously sealed
    # ledger out of the cold-recovery protocol. Keep just the authenticated
    # inventory locally. An active node must not need the backup volume.
    with tempfile.TemporaryDirectory(dir=role.home) as folder:
        copy = Path(folder) / "history.json"
        transfer(manifest, copy)
        check(fingerprint(copy)[1] == binding["latest"], "checkpoint_mismatch")
        copy.replace(role.home / research_account.CHECKPOINT_HISTORY)
        flush(role.home)
    save(role.root / ".checkpoint", {"bound": True})
    save(role.home / "checkpoint.json", binding)


def binding_for(role):
    check(not (role.home / "backup.json").exists(), "backup_in_progress")
    binding = research_account.checkpoint(role)
    if binding:
        check(binding.get("reconciled") is True, "reconciliation_required")
    return binding


def check_seal(binding, anchor):
    check(binding.get("anchor") == str(anchor), "checkpoint_mismatch")
    current = stored(anchor, {})
    sealed = {"latest": binding["latest"]}
    active = {**sealed, "active": binding["custodian"]}
    check(current in (sealed, active), "checkpoint_mismatch")
    return current, active


def verify_history(role, binding, *, restored=False, locks=None):
    # The independent checkpoint authenticates the exact names and bytes,
    # not just a count. Never infer a missing inventory from today's listing.
    manifest = role.home / research_account.CHECKPOINT_HISTORY
    check(os.path.lexists(manifest), "checkpoint_mismatch")
    raw = read(manifest, 32 * 1024**2)
    check(digest(raw) == binding["latest"], "checkpoint_mismatch")
    data = decode(raw)
    files = data["files"]
    witnesses = sealed_witnesses(data)
    reason = "restored_history_changed" if restored else "sealed_history_changed"
    if restored:
        # Until first activation the restore must still match the external
        # snapshot in full, including database presence and clean sidecars.
        target = Path(binding["restored"])
        private(target, directory=True)
        check(read(target / "history.json", 32 * 1024**2) == raw, "checkpoint_mismatch")
        databases = [Path("state/charges.sqlite")]
        if role.projection:
            databases.append(INBOX)
        for name in databases:
            db = source(role, name)
            check(os.path.lexists(db) == (str(name) in files), reason)
            check(
                not any(
                    os.path.lexists(str(db) + suffix) for suffix in ("-wal", "-shm", "-journal")
                ),
                reason,
            )
    check(witnesses <= witness_names(role), reason)
    for name, identity in files.items():
        dest = source(role, name)
        # SQLite snapshots can differ from the source even when quiescent.
        # Their live contents have separate audit rules. Measurements grow.
        if not restored and name == "state/observations":
            continue
        check(dest.is_file(), reason)
        if restored or dest.suffix != ".sqlite":
            check(fingerprint(dest) == identity, reason)
    prefixes = sealed_databases(data)
    if prefixes:
        role.volumes()
        role.account_identity()
    with ExitStack() as reservations:
        databases = {
            name: reserve_database(reservations, source(role, name)) for name in sorted(prefixes)
        }
        check_databases(role, databases, prefixes, exact=restored)
        if locks is not None:
            locks.enter_context(reservations.pop_all())
    return prefixes


def resume(role, *, commit=False):
    binding = binding_for(role)
    if not binding:
        return
    anchor = external(Path(binding["anchor"]))
    private(anchor.parent, directory=True)
    with locked(anchor.parent), locked(role.root), ExitStack() as locks:
        if role.projection:
            locks.enter_context(locked(role.coordination or role.projection / "research-v2"))
        current, active = check_seal(binding, anchor)
        verify_history(
            role, binding, restored=bool(binding["restored"] and current != active), locks=locks
        )
        if current == active:
            return
        # This cold point is unusable for any further restore as soon as the
        # original or one recovered role can incur costs, including offline
        # charges. Only that role may subsequently seal a fresh stopped backup.
        if commit:
            save(anchor, active)


def storage_identity(role):
    def identity(path, *, directory=False):
        info = private(path, directory=directory)
        return [info.st_dev, info.st_ino]

    volumes = {"state": identity(role.root, directory=True)}
    names = [Path("state/charges.sqlite")]
    if role.projection:
        names.append(INBOX)
        volumes["inbox"] = identity(role.projection / "research-v2", directory=True)
    databases = {}
    for name in names:
        path = source(role, name)
        if os.path.lexists(path):
            databases[str(name)] = identity(path)
    return {"volumes": volumes, "databases": databases}


def source_identity(role):
    # Never open SQLite as a raw file while holding a transaction. The intent
    # binds the original inodes and the exact bytes of all other files. The
    # authenticated SQLite copies are the reference for every committed row.
    items = {
        str(name): fingerprint(source(role, name))
        for name in inventory(role)
        if name.suffix != ".sqlite"
    }
    return {
        "schema": "research-source.v2",
        "storage": storage_identity(role),
        "files": digest(encode(items)),
    }


def reserve_sources(role, locks, storage):
    databases = {
        name: reserve_database(locks, source(role, name)) for name in sorted(storage["databases"])
    }
    check(storage_identity(role) == storage, "backup_source_changed")
    return databases


def quoted(name):
    return '"' + name.replace('"', '""') + '"'


def ordered_rows(db, name):
    # Include sqlite_sequence, statistics, and tables outside the immutable
    # accounting prefix. Only ordinary tables have a stable local definition.
    kind, without_rowid = db.execute(
        "SELECT type,wr FROM pragma_table_list WHERE schema='main' AND name=?", (name,)
    ).fetchone()
    check(kind == "table", "database_integrity")
    columns = db.execute(
        "SELECT name,pk FROM pragma_table_xinfo(?) ORDER BY pk", (name,)
    ).fetchall()
    if without_rowid:
        order = ",".join(quoted(column) for column, rank in columns if rank)
        check(order, "database_integrity")
        return f"SELECT * FROM {quoted(name)} ORDER BY {order}"
    reserved = {column.lower() for column, _ in columns}
    for alias in ("rowid", "_rowid_", "oid"):
        if alias not in reserved:
            return f"SELECT {alias},* FROM {quoted(name)} ORDER BY {alias}"
    raise Blocked("database_integrity")


def check_snapshot(db, path):
    # SQLite can checkpoint a WAL, recover an undo journal or rewrite page
    # headers without a committed change. Stream typed rows from the locked
    # source and the byte-verified snapshot, never log or collect a table.
    with closing(sqlite3.connect(path.as_uri() + "?mode=ro&immutable=1", uri=True)) as archived:
        archived.execute("PRAGMA trusted_schema=OFF")

        def matching(sql):
            for row, original in zip_longest(db.execute(sql), archived.execute(sql)):
                check(
                    row is not None
                    and row == original
                    and all(type(a) is type(b) for a, b in zip(row, original, strict=True)),
                    "backup_source_changed",
                )
                yield row

        for setting in ("application_id", "user_version", "encoding"):
            for _ in matching(f"PRAGMA {setting}"):
                pass
        for kind, name, _, _ in matching(
            "SELECT type,name,tbl_name,sql FROM sqlite_schema ORDER BY type,name"
        ):
            if kind == "table":
                for _ in matching(ordered_rows(db, name)):
                    pass


def commit_backup(role, target, anchor, databases=None):
    intent = role.home / "backup.json"
    plan = record(intent)
    binding = plan["binding"]
    check(
        plan["target"] == str(target)
        and binding["anchor"] == str(anchor)
        and plan["owner"] == role.marker(),
        "backup_in_progress",
    )
    expected_source = plan.get("source")
    check(
        isinstance(expected_source, dict) and expected_source.get("schema") == "research-source.v2",
        "backup_history_required",
    )
    check(expected_source["storage"] == storage_identity(role), "backup_source_changed")
    checkpoint = {"latest": binding["latest"]}
    current = stored(anchor, {})
    local = stored(role.home / "checkpoint.json", {})
    check(
        current in (plan["seal"], checkpoint) and local in (plan["previous"], binding),
        "checkpoint_mismatch",
    )
    staging = external(Path(plan["staging"]))
    check(staging.parent == target.parent and staging != target, "archive_overlap")
    folder = target if os.path.lexists(target) else staging
    private(folder, directory=True)
    raw = read(folder / "history.json", 32 * 1024**2)
    check(digest(raw) == binding["latest"], "checkpoint_mismatch")
    data = decode(raw)
    check(data["exchange"] == connection(role, role.transport()), "drive_changed")
    check(sealed_witnesses(data) == witness_names(role), "backup_source_changed")
    for name, expected in data["files"].items():
        source(role, name)
        check(fingerprint(folder / name) == expected, "archive_integrity")
    with ExitStack() as locks:
        if databases is None:
            databases = reserve_sources(role, locks, expected_source["storage"])
        check(expected_source == source_identity(role), "backup_source_changed")
        prefixes = sealed_databases(data)
        check(prefixes.keys() == databases.keys(), "backup_source_changed")
        for name, db in databases.items():
            check_snapshot(db, folder / name)
        check_databases(role, databases, prefixes, exact=True)
        check(expected_source["storage"] == storage_identity(role), "backup_source_changed")
        if folder != target:
            staging.rename(target)
        flush(target.parent)
        linked(role, binding, target / "history.json")
        check(expected_source["storage"] == storage_identity(role), "backup_source_changed")
        save(anchor, checkpoint)
        intent.unlink()
        flush(role.home)
    return {"status": "backed_up", "files": len(data["files"])}


def backup(role, target, anchor):
    unchanged(role, target, anchor, backup=True)
    check(not (role.home / "recovery.json").exists(), "reconciliation_required")
    intent = role.home / "backup.json"
    if intent.exists():
        return commit_backup(role, target, anchor)
    check(not os.path.lexists(target), "archive_exists")
    previous = binding_for(role)
    if previous:
        current, active = check_seal(previous, anchor)
        prefixes = verify_history(
            role, previous, restored=bool(previous["restored"] and current != active)
        )
    else:
        check(not os.path.lexists(anchor), "checkpoint_mismatch")
        # Do not let SQLite recover an orphaned ledger from an unbound root.
        witness_names(role)
        current = {}
        prefixes = {}
    with ExitStack() as locks:
        storage = storage_identity(role)
        databases = reserve_sources(role, locks, storage)
        role.account()
        prepare_backup(role, target, anchor, previous, current, prefixes, storage, databases)
        return commit_backup(role, target, anchor, databases)


def prepare_backup(role, target, anchor, previous, current, prefixes, storage, databases):
    intent = role.home / "backup.json"
    before = source_identity(role)
    check(before["storage"] == storage, "backup_source_changed")
    folder = Path(tempfile.mkdtemp(dir=target.parent))
    try:
        files = {}
        histories = {}
        for rel in inventory(role):
            check(len(files) < 65536, "archive_capacity")
            src, dest = source(role, rel), folder / rel
            dest.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
            if rel.suffix == ".sqlite":
                check(str(rel) in databases, "backup_source_changed")
                histories[str(rel)] = database(
                    databases[str(rel)], dest, str(rel), prefixes.get(str(rel))
                )
            else:
                transfer(src, dest)
                check(fingerprint(src) == fingerprint(dest), "file_changed")
            files[str(rel)] = fingerprint(dest)
        check(files, "no_history")
        check(prefixes.keys() <= histories.keys(), "sealed_history_changed")
        witnesses = witness_names(role)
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
                "database_history": histories,
                "witness_files": len(witnesses) if "state/exchange.id" in files else None,
            },
        )
        check(manifest.stat().st_size <= 32 * 1024**2, "archive_capacity")
        checkpoint = {"latest": fingerprint(manifest)[1]}
        for child in (folder / "state/witness", folder / "state", folder / "inbox", folder):
            if child.is_dir():
                flush(child)
        flush(target.parent)
        # Commit intent before publishing any externally visible snapshot
        # or advancing either side of the custody binding.
        check(before == source_identity(role), "backup_source_changed")
        save(
            intent,
            {
                "owner": role.marker(),
                "source": before,
                "target": str(target),
                "staging": str(folder),
                "previous": previous,
                "seal": current,
                "binding": binding_at(anchor, checkpoint),
            },
        )
    finally:
        if not intent.exists():
            shutil.rmtree(folder)


def restore(role, target, anchor):
    unchanged(role, target, anchor)
    check(not (role.home / "backup.json").exists(), "backup_in_progress")
    private(target, directory=True)
    raw = read(target / "history.json", 32 * 1024**2)
    checkpoint = {"latest": digest(raw)}
    check(checkpoint == stored(anchor, {}), "checkpoint_mismatch")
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
    witnesses = sealed_witnesses(data)
    for name, identity in files.items():
        source(role, name)
        check(fingerprint(target / name) == identity, "archive_integrity")
    for name, prefix in sealed_databases(data).items():
        with closing(
            sqlite3.connect((target / name).as_uri() + "?mode=ro&immutable=1", uri=True)
        ) as db:
            db.execute("PRAGMA trusted_schema=OFF")
            check(database_prefix(db, name, prefix) == prefix, "archive_integrity")
    # The pending marker precedes all writes and survives interruption. A repeated
    # restore may finish the same bytes, never replace known history.
    progress = {"checkpoint": checkpoint, "anchor": str(anchor), "restored": str(target)}
    if waiting.exists():
        pending = record(waiting)
        check(all(pending.get(k) == v for k, v in progress.items()), "restore_in_progress")
        if pending["ready"] or os.path.lexists(role.home / "checkpoint.json"):
            binding = research_account.checkpoint(role)
            check(
                binding
                and binding["anchor"] == str(anchor)
                and binding["latest"] == checkpoint["latest"]
                and binding["restored"] == str(target),
                "checkpoint_mismatch",
            )
    else:
        check(
            not any(inventory(role)) and not research_account.checkpoint(role),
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
    if "state/exchange.id" in files and not witnesses:
        # Only explicit, authenticated restore may recreate a known empty
        # witness directory. Never initialize it during backup or reconcile.
        (role.root / "witness").mkdir(mode=0o700, exist_ok=True)
        flush(role.root)
    check(witnesses <= witness_names(role), "restore_conflict")
    linked(role, binding_at(anchor, checkpoint, restored=target), target / "history.json")
    save(waiting, {**progress, "ready": True})
    return {"status": "reconciliation_required", "files": len(files)}


def archive(role, operation, target, anchor):
    with ExitStack() as stack:
        stack.enter_context(locked(role.home))
        wait_idle(role)
        if operation == "backup":
            check(not connected(role), "stop_before_archive")
            recover_confirmed(role, home_locked=True)
        private(anchor.parent, directory=True)
        stack.enter_context(locked(anchor.parent))
        stack.enter_context(locked(role.root))
        if role.projection:
            stack.enter_context(locked(role.coordination or role.projection / "research-v2"))
        if operation == "backup":
            return backup(role, target, anchor)
        return restore(role, target, anchor)


def approvals(role):
    keys = role.approvals()
    ids = role.transport()
    check(keys, "missing_grant")
    return [role.approve(key, ids)[1] for key in keys]


def reconcile_account(role):
    """A stopped, interrupted node may retain proven additions, never reset them."""
    with ExitStack() as stack:
        stack.enter_context(research_account.custody(role))
        if role.projection:
            stack.enter_context(locked(role.coordination or role.projection / "research-v2"))
        role.locations()
        allowed = approvals(role)
        ids = role.transport()
        keys = [grant["request"] for grant in allowed]
        with locked(role.home / "active"), locked(role.root):
            intent = research_account.interrupted(role)
            binding = research_account.checkpoint(role)
            if binding:
                verify_history(role, binding)
            check(intent["exchange"] == connection(role, ids), "drive_changed")
            check(intent["request"] in keys, "history_grant_missing")
            current = research_account.audit(role, intent)
            before = {name: fingerprint(source(role, name)) for name in inventory(role)}
            authorization(role, keys, ids)
        # The bridge owns Finance's root lock for its complete read-only
        # audit. New immutable witnesses are allowed. No previous file may
        # disappear or change while controls and receipts are being checked.
        bridge(role, "runtime")
        result = bridge(role, "reconcile")
        check(result["status"] == "reconciled", "reconciliation_required")
        with locked(role.home / "active"), locked(role.root):
            check(research_account.interrupted(role) == intent, "account_unsealed")
            witness_names(role)
            check(
                current == research_account.audit(role, intent)
                and all(fingerprint(source(role, name)) == stamp for name, stamp in before.items()),
                "account_changed",
            )
            check(approvals(role) == allowed, "permission")
            authorization(role, keys, ids)
            research_account.commit(role, intent, current)
        return result


def reconcile(role):
    with ExitStack() as stack:
        stack.enter_context(locked(role.home))
        wait_idle(role)
        pending = role.home / "recovery.json"
        check(not connected(role), "recovery_incomplete")
        if not os.path.lexists(pending):
            check(os.path.lexists(role.home / "accounting.json"), "recovery_incomplete")
            return reconcile_account(role)
        check(not os.path.lexists(role.home / "accounting.json"), "account_unsealed")
        status = record(pending)
        check(status["ready"] is True, "recovery_incomplete")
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

        approved = approvals(role)
        with locked(role.root):
            verify_history(role, marker, restored=True)
        bridge(role, "runtime")
        result = bridge(role, "reconcile")
        check(result["status"] == "reconciled", "reconciliation_required")
        with locked(role.root):
            verify_history(role, marker, restored=True)
            check(status["checkpoint"] == record(anchor), "checkpoint_mismatch")
            if (role.root / "charges.sqlite").exists():
                role.account(bind=True)
            # A slow remote read or local integrity scan may outlive the
            # original grant. Never publish a ready mark on stale authority.
            check(approvals(role) == approved, "permission")
            bridge(role, "recovery-permission")
            save(role.home / "checkpoint.json", {**marker, "reconciled": True})
            pending.unlink()
            flush(role.home)
        return result
