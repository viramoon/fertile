"""Check a previously bound research ledger before Finance may open it for writing."""

from contextlib import closing, contextmanager, ExitStack
import hashlib
import os
from pathlib import Path
import sqlite3

from research_service_config import (
    Blocked,
    KEY,
    check,
    digest,
    encode,
    external,
    flush,
    locked,
    private,
    record,
    save,
)

# Only these delivery fields and the evictable cache may be rewritten on a
# subsequent turn. Resource reservations, costs and completed verification
# charges must have the entire last settled prefix, including local-only work.
HISTORY = {
    "charges": {"state"},
    "checks": set(),
    "inputs": set(),
    "reveals": set(),
    "seen": set(),
    "outbox": {"sent", "failures", "after"},
}


def checkpoint(role):
    path = role.home / "checkpoint.json"
    witness = role.root / ".checkpoint"
    check(os.path.lexists(path) == os.path.lexists(witness), "checkpoint_mismatch")
    if not os.path.lexists(path):
        return {}
    check(record(witness) == {"bound": True}, "checkpoint_mismatch")
    return record(path)


@contextmanager
def custody(role):
    """Keep the live node's right to spend pinned throughout local recovery."""
    check(
        not os.path.lexists(role.home / "backup.json")
        and not os.path.lexists(role.home / "recovery.json"),
        "account_unsealed",
    )
    marker = checkpoint(role)
    if not marker:
        yield
        return
    anchor = external(Path(marker["anchor"]))
    private(anchor.parent, directory=True)
    with locked(anchor.parent):
        check(
            marker["reconciled"] is True
            and os.path.lexists(anchor)
            and record(anchor) == {"latest": marker["latest"], "active": marker["custodian"]},
            "checkpoint_mismatch",
        )
        yield


def begin(role, key):
    pending = role.home / "accounting.json"
    check(not os.path.lexists(pending), "account_unsealed")
    confirmed = role.account(runtime=True, strict=True)
    check(confirmed == record(role.home / "account.json"), "account_unsealed")
    save(
        pending,
        {
            "schema": "research-accounting.v1",
            "owner": role.marker(),
            "checkpoint": digest(encode(checkpoint(role))),
            "exchange": digest(encode([role.role, role.transport()])),
            "request": key,
            "before": digest(encode(confirmed)),
        },
    )


def interrupted(role):
    check(role.role in {"worker", "evaluator"}, "account_unsealed")
    check(record(role.root / ".role-volume") == role.marker(), "volume_changed")
    intent = record(role.home / "accounting.json")
    check(
        intent.get("schema") == "research-accounting.v1"
        and intent["owner"] == role.marker()
        and intent["checkpoint"] == digest(encode(checkpoint(role)))
        and (intent["request"] == "" or KEY.fullmatch(intent["request"]))
        and digest(encode(record(role.home / "account.json")))
        in (intent["before"], intent.get("after")),
        "account_unsealed",
    )
    return intent


def commit(role, intent, current):
    """Write the validated outcome first so either rename can be replayed."""
    pending = role.home / "accounting.json"
    outcome = digest(encode(current))
    check(record(pending) == intent and intent.get("after", outcome) == outcome, "account_unsealed")
    if "after" not in intent:
        save(pending, {**intent, "after": outcome})
    save(role.home / "account.json", current)
    pending.unlink()
    flush(role.home)


def recover_confirmed(role, *, home_locked=False):
    """Complete an interrupted, fully known transaction without inferring costs."""
    pending = role.home / "accounting.json"
    if not os.path.lexists(pending):
        return
    with ExitStack() as stack:
        if not home_locked:
            stack.enter_context(locked(role.home))
        stack.enter_context(locked(role.home / "active"))
        if not os.path.lexists(pending):
            return
        stack.enter_context(custody(role))
        stack.enter_context(locked(role.root))
        intent = interrupted(role)
        check(
            intent["exchange"] == digest(encode([role.role, role.transport()])),
            "drive_changed",
        )
        current = role.account(runtime=True, strict="after" not in intent)
        check(
            digest(encode(current)) == intent.get("after", intent["before"]),
            "account_unsealed",
        )
        commit(role, intent, current)


def history(db, table, prior, writing):
    # Names are selected exclusively from HISTORY. Ignore delivery retries
    # but include payload identity without persisting sensitive row contents.
    rows = db.execute(f"SELECT rowid,* FROM {table} ORDER BY rowid")
    fields = [i for i, col in enumerate(rows.description) if col[0] not in HISTORY[table]]
    mutable = [i for i, col in enumerate(rows.description) if col[0] in HISTORY[table]]
    value = hashlib.sha256()
    delivery = hashlib.sha256()
    count = 0

    def verify():
        check(
            value.hexdigest() == prior[1] and (writing or delivery.hexdigest() == prior[2]),
            "account_changed",
        )

    for row in rows:
        if prior and count == prior[0]:
            verify()
        value.update(encode([digest(row[i]) if type(row[i]) is bytes else row[i] for i in fields]))
        if mutable:
            delivery.update(encode([row[i] for i in mutable]))
        count += 1
    if prior:
        check(count >= prior[0], "account_changed")
        if count == prior[0]:
            verify()
    return [count, value.hexdigest(), delivery.hexdigest()]


def validate(ledger, previous, *, runtime, writing):
    check(ledger.stat().st_size >= 512, "account_changed")
    for suffix in ("-wal", "-shm", "-journal"):
        sidecar = Path(str(ledger) + suffix)
        if os.path.lexists(sidecar):
            private(sidecar)
    try:
        with closing(sqlite3.connect(ledger.as_uri() + "?mode=ro", uri=True, timeout=2)) as db:
            db.execute("PRAGMA trusted_schema=OFF")
            db.execute("BEGIN")
            schema = db.execute(
                "SELECT type,name,sql FROM sqlite_schema ORDER BY type,name"
            ).fetchall()
            tables = {name for kind, name, _ in schema if kind == "table"}
            check(tables & HISTORY.keys(), "account_changed")
            if runtime:
                check(HISTORY.keys() <= tables and "development_cache" in tables, "account_changed")
            signature = digest(encode(schema))
            if previous:
                check(signature == previous["schema"], "account_changed")
            check(db.execute("PRAGMA quick_check").fetchall() == [("ok",)], "account_changed")
            prefix = {
                name: history(db, name, previous["history"][name] if previous else None, writing)
                for name in HISTORY
                if name in tables
            }
    except sqlite3.Error:
        raise Blocked("account_changed") from None
    return {"schema": signature, "history": prefix}
