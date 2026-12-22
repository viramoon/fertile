"""Check a previously bound research ledger before Finance may open it for writing."""

from contextlib import closing
import hashlib
import os
from pathlib import Path
import sqlite3

from research_service_config import Blocked, check, digest, encode, private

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
