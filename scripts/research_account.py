"""Check a previously bound research ledger before Finance may open it for writing."""

from contextlib import closing, contextmanager, ExitStack
import hashlib
import os
from pathlib import Path
import sqlite3
import time

from research_service_config import (
    Blocked,
    KEY,
    check,
    decode,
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
    "reservations": set(),
    "inputs": set(),
    "reveals": set(),
    "seen": set(),
    "outbox": {"sent", "failures", "after"},
}
CHECKPOINT_HISTORY = "checkpoint-history.json"


def checkpoint(role):
    path = role.home / "checkpoint.json"
    witness = role.root / ".checkpoint"
    check(os.path.lexists(path) == os.path.lexists(witness), "checkpoint_mismatch")
    if not os.path.lexists(path):
        check(not os.path.lexists(role.home / CHECKPOINT_HISTORY), "checkpoint_mismatch")
        return {}
    check(record(witness) == {"bound": True}, "checkpoint_mismatch")
    binding = record(path)
    check(binding, "checkpoint_mismatch")
    return binding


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


MAX_TURN = 1800 + 300


def begin(role, key, *, deadline=None):
    pending = role.home / "accounting.json"
    check(not os.path.lexists(pending), "account_unsealed")
    confirmed = role.account(runtime=True, strict=True)
    check(confirmed == record(role.home / "account.json"), "account_unsealed")
    ledger = role.root / "charges.sqlite"
    # A WAL checkpoint can postdate the actual receipt. Switch only a
    # fully settled, idle ledger under the role lock, never a pending turn.
    with readonly(ledger) as db:
        mode = db.execute("PRAGMA journal_mode").fetchone()[0]
    if mode != "delete":
        try:
            with closing(sqlite3.connect(ledger.as_uri() + "?mode=rw", uri=True, timeout=0)) as db:
                db.execute("PRAGMA trusted_schema=OFF")
                check(
                    db.execute("PRAGMA journal_mode=DELETE").fetchone() == ("delete",),
                    "history_unavailable",
                )
        except sqlite3.Error:
            raise Blocked("history_unavailable") from None
        check(role.account(runtime=True, strict=True) == confirmed, "account_changed")
    # Ledger.flush visits the pending suffix of one request in id order and
    # stops on its first unsuccessful delivery. Only the original head can
    # have a previous retry. Later pending rows must still have zero counters.
    with readonly(ledger) as db:
        check(db.execute("PRAGMA journal_mode").fetchone() == ("delete",), "account_changed")
        check_reservations(db)
        first = db.execute(
            "SELECT id,failures,after FROM outbox WHERE digest=? AND sent=0 ORDER BY id LIMIT 1",
            (key,),
        ).fetchone()
    started = int(time.time())
    if deadline is None:
        deadline = started + MAX_TURN
    check(started <= deadline <= started + MAX_TURN, "operation_timeout")
    save(
        pending,
        {
            "schema": "research-accounting.v3",
            "owner": role.marker(),
            "checkpoint": digest(encode(checkpoint(role))),
            "exchange": digest(encode([role.role, role.transport()])),
            "request": key,
            "pending": first,
            "started": started,
            "deadline": deadline,
            "before": digest(encode(confirmed)),
        },
    )


def interrupted(role):
    check(role.role in {"worker", "evaluator"}, "account_unsealed")
    check(record(role.root / ".role-volume") == role.marker(), "volume_changed")
    intent = record(role.home / "accounting.json")
    check(
        intent.get("schema") in ("research-accounting.v2", "research-accounting.v3")
        and intent["owner"] == role.marker()
        and intent["checkpoint"] == digest(encode(checkpoint(role)))
        and (intent["request"] == "" or KEY.fullmatch(intent["request"]))
        and type(intent["started"]) is type(intent["deadline"]) is int
        and 0 < intent["started"] <= intent["deadline"] <= intent["started"] + MAX_TURN
        and (
            "rollback_through" not in intent
            or (
                type(intent["rollback_through"]) is int
                and 0 < intent["rollback_through"] <= intent["deadline"]
            )
        )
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


def recover_journal(stack, role, intent):
    """Under activity, custody and state locks, only SQLite may undo a crashed write."""
    ledger = role.root / "charges.sqlite"
    if not os.path.lexists(str(ledger) + "-journal"):
        return intent
    role.volumes()
    role.account_identity(runtime=True, strict=True)
    check(
        intent["exchange"] == digest(encode([role.role, role.transport()])),
        "drive_changed",
    )
    # A journal may be cold or still have a writer. Never infer a rollback
    # from its name or parse journal bytes. Ask SQLite on a read-only handle.
    hot = False
    with readonly(ledger) as reader:
        try:
            reader.execute("SELECT count(*) FROM sqlite_schema").fetchone()
        except sqlite3.Error as exc:
            if getattr(exc, "sqlite_errorcode", None) != sqlite3.SQLITE_READONLY_ROLLBACK:
                raise
            hot = True
    if hot:
        # SQLite recovery can advance the ledger mtime. Seal the earlier
        # evidence cutoff before opening a writable handle, even on retry.
        through = written_by(ledger, intent)
        check(through > 0 and interrupted(role) == intent, "account_unsealed")
        if intent.get("rollback_through") != through:
            intent = {**intent, "rollback_through": through}
            save(role.home / "accounting.json", intent)
    check(interrupted(role) == intent, "account_unsealed")
    role.account_identity(runtime=True, strict=True)
    reserve_database(stack, ledger)
    role.account_identity(runtime=True, strict=True)
    return intent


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
        intent = recover_journal(stack, role, intent)
        # The full summary includes mutable fields. A changed delivery needs
        # explicit reconciliation even when its immutable prefix is intact.
        current = role.account(runtime=True)
        check(
            digest(encode(current)) == intent.get("after", intent["before"]),
            "account_unsealed",
        )
        commit(role, intent, current)


def written_by(ledger, intent):
    """The interrupted turn cannot acquire new evidence merely by waiting."""
    check(intent.get("schema") == "research-accounting.v3", "account_unsealed")
    # Finance uses the synchronous rollback journal. Bound the SQLite write
    # by its file timestamp as well as the scheduler's original cutoff.
    return min(
        int(time.time()),
        private(ledger).st_mtime_ns // 10**9,
        intent["deadline"],
        intent.get("rollback_through", intent["deadline"]),
    )


def retry_step(db, prior, key, target, earliest, through):
    """Prove a new worker step queued a terminal event and flushed a second time."""
    # A single step can claim one job. Only its exception handler can
    # retry a failed renewal, result, checkpoint or completion in this turn.
    rows = db.execute(
        "SELECT id,digest,name,payload,purpose,sent FROM outbox ORDER BY id LIMIT -1 OFFSET ?",
        (prior["outbox"][0],),
    )
    events = []
    receipt = None
    previous = ""
    for index, request, name, data, purpose, sent in rows:
        check(request == key and sent in (0, 1), "account_changed")
        item = decode(data)
        if name.startswith("v2-result-"):
            check(receipt is None and events, "account_changed")
            receipt = (index, digest(data), item, purpose, len(events))
            continue
        check(
            len(events) <= 512
            and name.startswith("v2-event-")
            and item["previous"] == previous
            and item["sequence"] == len(events)
            and earliest <= item["at"] <= through
            and purpose == ("holdout" if item["job"]["phase"] == "holdout" else "research"),
            "account_changed",
        )
        if events:
            first = events[0][1]
            check(
                all(
                    item[k] == first[k]
                    for k in ("attempt", "job", "session", "revision", "lease", "device")
                )
                and item["elapsed_ms"] >= events[-1][1]["elapsed_ms"],
                "account_changed",
            )
        events.append((index, item))
        previous = digest(data)
        earliest = item["at"]

    check(len(events) >= 3 and events[0][1]["kind"] == "claimed", "account_changed")
    claim = events[0][1]
    step_id, step = events[-2]
    terminal = events[-1][1]
    completed = step["kind"] == "completed"
    check(
        terminal["kind"] == ("expired" if completed else "yielded")
        and step["kind"] in ("renewed", "checkpoint", "completed"),
        "account_changed",
    )
    if step["kind"] == "renewed":
        check(receipt is None and target == step_id, "account_changed")
        prefix = events[1:-1]
    else:
        checkpoint_pos = len(events) - (3 if completed else 2)
        _, checkpoint = events[checkpoint_pos]
        prefix = events[1:checkpoint_pos]
        check(
            checkpoint["kind"] == "checkpoint"
            and step["result"] == checkpoint["result"]
            and step["cached"] == checkpoint["cached"],
            "account_changed",
        )
        if receipt:
            _, sha, result, purpose, position = receipt
            check(position == checkpoint_pos and sha == checkpoint["result"], "account_changed")
        else:
            # A duplicate enqueue can reuse an already delivered result.
            earlier = db.execute(
                "SELECT payload,purpose FROM outbox WHERE digest=? AND name=? AND sent=1",
                (key, "v2-result-" + checkpoint["result"] + ".json"),
            ).fetchone()
            check(earlier, "account_changed")
            result, purpose = decode(earlier[0]), earlier[1]
        check(
            type(result) is dict
            and set(result) == {"experiment", "result"}
            and result["experiment"] == claim["job"]["experiment"]
            and purpose == ("holdout" if claim["job"]["phase"] == "holdout" else "research")
            and (target == step_id or (not completed and receipt and target == receipt[0])),
            "account_changed",
        )
    check(all(e["kind"] == "renewed" for _, e in prefix), "account_changed")

    charges = db.execute(
        "SELECT attempt,digest,started,device,experiment,state,elapsed_ms,cached,cpu_ms,gpu_wall_ms "
        "FROM charges "
        "ORDER BY rowid LIMIT 2 OFFSET ?",
        (prior["charges"][0],),
    ).fetchall()
    check(len(charges) == 1, "account_changed")
    job = (claim["attempt"], key, claim["at"], claim["device"], claim["job"]["experiment"])
    final = (terminal["kind"], terminal["elapsed_ms"], terminal["cached"])
    check(charges[0][:8] == job + final, "account_changed")
    # Node.execute records both meters together in its finally block. A
    # crash inside flush can leave the original reservation unmetered.
    cpu, gpu = charges[0][8:]
    check(
        (cpu is None and gpu is None)
        or (
            type(cpu) is type(gpu) is int
            and cpu >= 0
            and (gpu == 0 if claim["device"] == "cpu" else gpu >= terminal["elapsed_ms"])
        ),
        "account_changed",
    )
    return step["at"], terminal["at"]


def deliveries(db, prior, intent, through):
    """Reconstruct every old retry field. Return only settled acceptance changes."""
    key = intent["request"]
    head: list[int] | None = intent["pending"]
    check(
        head is None
        or (
            isinstance(head, list)
            and len(head) == 3
            and all(type(v) is int and v >= 0 for v in head)
            and head[0] > 0
            and bool(head[1]) == bool(head[2])
        ),
        "account_changed",
    )
    first, failures, earliest = head or (None, 0, 0)
    reached = False
    gap = False
    second = None
    previous = hashlib.sha256()
    accepted = {}
    rows = db.execute("SELECT id,digest,sent,failures,after,name,payload FROM outbox ORDER BY id")
    for position, (index, request, sent, count, after, name, data) in enumerate(rows):
        old = position < prior["outbox"][0]
        if not old:
            check(request == key, "account_changed")
        if old and (request != key or first is None or index < first):
            check(request != key or sent != 0, "account_changed")
            previous.update(encode([sent, count, after]))
            continue
        if index == first:
            check(old, "account_changed")
            reached = True
        before = (failures, earliest) if index == first else (0, 0)
        if old:
            previous.update(encode([0, *before]))
        check(
            type(count) is type(after) is type(sent) is int
            and sent in (-1, 0, 1)
            and not (gap and sent),
            "account_changed",
        )
        if not old and (sent, count) in ((1, 1), (0, 2)):
            check(not gap and second is None, "account_changed")
            step, terminal = retry_step(
                db, prior, key, index, max(intent["started"], earliest), through
            )
            if sent:
                # Success retains the original two-second backoff.
                check(step <= after - 2 <= terminal, "account_changed")
                second = max(terminal, after)
            else:
                # A second failure replaces the first retry timestamp. Its
                # start must admit both the earlier delay and the new event.
                second = after - 4
                check(second >= max(step + 2, terminal), "account_changed")
            check(second <= through, "account_changed")
        elif (count, after) != before:
            # Ledger.flush timestamps the attempt before the transfer, adds
            # exactly one failure, then returns immediately without sending.
            failed_at = after - min(3600, 2 ** min(12, before[0] + 1))
            check(
                not gap
                and sent == 0
                and count == before[0] + 1
                and max(intent["started"], earliest, second or 0) <= failed_at <= through,
                "account_changed",
            )
        gap = sent == 0
        if sent:
            # Finance checks the retry deadline even before reading an old
            # receipt. Its presence alone cannot date the local settlement.
            check(
                max(intent["started"], earliest) <= through <= intent["deadline"],
                "account_changed",
            )
            event = decode(data) if name.startswith("v2-event-") else {}
            if sent == -1:
                check(event.get("kind") == "accepted", "account_changed")
            if old and event.get("kind") == "accepted":
                attempt = event["attempt"]
                check(attempt not in accepted, "account_changed")
                accepted[attempt] = "accepted" if sent == 1 else "expired"
    check(
        (first is None or reached) and previous.hexdigest() == prior["outbox"][2], "account_changed"
    )
    return accepted


def audit(role, intent):
    """Called under the Finance lock before and after the independent remote audit."""
    current = role.account(runtime=True)
    if "after" in intent:
        check(digest(encode(current)) == intent["after"], "account_unsealed")
        return current
    prior = record(role.home / "account.json")["history"]
    ledger = role.root / "charges.sqlite"
    with readonly(ledger) as db:
        check(db.execute("PRAGMA journal_mode").fetchone() == ("delete",), "account_changed")
        accepted = deliveries(db, prior, intent, written_by(ledger, intent))
        # Both delivery and expiry close the exact matching reservation in
        # one transaction. Only the bridge can prove the remote disposition.
        previous = hashlib.sha256()
        rows = db.execute("SELECT digest,attempt,state FROM charges ORDER BY rowid")
        for position, (request, attempt, state) in enumerate(rows):
            if position >= prior["charges"][0]:
                check(request == intent["request"], "account_changed")
                continue
            if attempt in accepted:
                check(
                    request == intent["request"] and state == accepted.pop(attempt),
                    "account_changed",
                )
                state = "pending_acceptance"
            previous.update(encode([state]))
        check(not accepted and previous.hexdigest() == prior["charges"][2], "account_changed")
        check_reservations(db, reason="audit_conflict")
    return current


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


@contextmanager
def readonly(ledger):
    check(private(ledger).st_size >= 512, "account_changed")
    for suffix in ("-wal", "-shm", "-journal"):
        sidecar = Path(str(ledger) + suffix)
        if os.path.lexists(sidecar):
            private(sidecar)
    try:
        with closing(sqlite3.connect(ledger.as_uri() + "?mode=ro", uri=True, timeout=2)) as db:
            db.execute("PRAGMA trusted_schema=OFF")
            db.execute("PRAGMA query_only=ON")
            db.execute("BEGIN")
            yield db
    except sqlite3.Error:
        raise Blocked("account_changed") from None


def check_reservations(db, *, reason="account_changed"):
    """Mirror the Finance reservation binding in the isolated stdlib supervisor."""
    # Each debit owns exactly one immutable reservation, including metered
    # work. Never use the current policy to reconstruct an earlier approval.
    rows = db.execute("""
        SELECT c.attempt,NULL,c.digest,c.started,c.device,r.seconds,r.proof
        FROM charges c LEFT JOIN reservations r ON r.attempt=c.attempt
        UNION ALL
        SELECT NULL,c.id,c.request,c.started,'cpu',r.seconds,r.proof
        FROM checks c LEFT JOIN reservations r ON r.check_id=c.id
    """)
    count = 0
    for row in rows:
        count += 1
        check(
            type(row[5]) is int and 5 <= row[5] <= 1800 and row[6] == digest(encode(row[:6])),
            reason,
        )
    check(db.execute("SELECT count(*) FROM reservations").fetchone() == (count,), reason)


def validate(ledger, previous, *, runtime, writing):
    with readonly(ledger) as db:
        schema = db.execute("SELECT type,name,sql FROM sqlite_schema ORDER BY type,name").fetchall()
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
    return {"schema": signature, "history": prefix}
