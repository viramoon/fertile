"""Private, restartable sampling, incident reduction and transactional outbox."""

import os
import re
import secrets
import sqlite3

from diagnostic_events import (
    HOUR,
    bounded,
    encoded,
    require,
    secure_dir,
    secure_open,
    strict_json,
    validate,
)
from observation_drive import LIMIT, deliver, sha
from observation_inputs import (
    ERRORS,
    MINUTE,
    SOURCES,
    finance_window,
    receipt_window,
    identity,
    sample,
    summarize,
)

DAY = 24 * HOUR
SEAL = 2 * MINUTE
# Success in an unrelated phase, skipped probes and silence never resolve an incident.
FAULTS = {
    "gateway_timeout": "timeout",
    "gateway_unavailable": "network",
    "gateway_offline": "network",
    "gateway_error": "service",
    "disconnected": "network",
    "unreachable": "network",
    "permissions": "permission",
    "missing_feed_permissions": "permission",
    "rate_limit": "rate_limit",
    "quote_permission": "permission",
    "order_permission": "permission",
    "order_rejected": "rejected",
    "minute_gap": "data_anomaly",
    "invalid_data": "format",
    "invalid_bar": "format",
    "conflicting_record": "data_anomaly",
    "storage": "local",
    "decision_failed": "local",
    "execution_unavailable": "service",
    "invalid_snapshot": "format",
    "broker_error": "service",
    "order_unconfirmed": "service",
    "account_mismatch": "data_anomaly",
}
GOOD = {"ready", "verified", "confirmed", "published"}
DDL = """
CREATE TABLE IF NOT EXISTS meta(k TEXT PRIMARY KEY, body BLOB NOT NULL);
CREATE TABLE IF NOT EXISTS samples(minute INTEGER PRIMARY KEY, body BLOB NOT NULL);
CREATE TABLE IF NOT EXISTS segments(hour INTEGER, stream TEXT, offset INTEGER, invalid INTEGER,
    PRIMARY KEY(hour,stream));
CREATE TABLE IF NOT EXISTS events(id TEXT PRIMARY KEY, group_key TEXT, code TEXT, first INTEGER,
    last INTEGER,recovered INTEGER,body BLOB NOT NULL);
CREATE INDEX IF NOT EXISTS by_group ON events(group_key,code,recovered);
CREATE INDEX IF NOT EXISTS by_time ON events(first);
CREATE TABLE IF NOT EXISTS objects(digest TEXT PRIMARY KEY,kind TEXT, at INTEGER,
    body BLOB NOT NULL, sent INTEGER, attempts INTEGER DEFAULT 0, retry INTEGER DEFAULT 0, error TEXT);
CREATE INDEX IF NOT EXISTS by_retry ON objects(sent,retry,at);
"""


def connect(conf, limit_mib=256):
    base = secure_dir(conf.directory, create=True)
    directory = secure_dir(base / "observations", create=True)
    path = directory / "observations.sqlite"
    require(8 <= limit_mib <= 4096, "configuration")
    with secure_open(path, os.O_CREAT | os.O_RDWR, maximum=limit_mib * 1024**2):
        pass
    db = sqlite3.connect(path, timeout=2)
    db.execute("PRAGMA trusted_schema=OFF")
    db.execute("PRAGMA temp_store=MEMORY")
    size = db.execute("PRAGMA page_size").fetchone()[0]
    db.execute(f"PRAGMA max_page_count={limit_mib * 1024**2 // size}")
    db.executescript(DDL)
    with db:
        db.execute(
            "INSERT OR IGNORE INTO meta VALUES('sender',?)", (encoded(secrets.token_hex(16)),)
        )
    return db


def get(db, key, default=None):
    row = db.execute("SELECT body FROM meta WHERE k=?", (key,)).fetchone()
    return strict_json(row[0]) if row else default


def set_value(db, key, value):
    db.execute("INSERT OR REPLACE INTO meta VALUES(?,?)", (key, encoded(value)))


def stage(db, kind, at, value):
    data = encoded(value)
    require(len(data) <= LIMIT, "object_limit")
    db.execute(
        "INSERT OR IGNORE INTO objects(digest,kind,at,body) VALUES(?,?,?,?)",
        (sha(data), kind, at, data),
    )


def sync_state(db):
    n, oldest, errors = db.execute(
        "SELECT count(*),min(at),count(error) FROM objects WHERE sent IS NULL"
    ).fetchone()
    return dict(
        bound=get(db, "destination") is not None,
        pending=n,
        oldest_pending_ms=oldest,
        failed=errors,
        last_verified_ms=get(db, "verified"),
        last_attempt_ms=get(db, "attempt"),
        last_error=get(db, "error"),
    )


def sync(db, remote, now, limit=8):
    """No database transaction or producer lock is held during remote I/O."""
    with db:
        if get(db, "destination") is None:
            set_value(db, "destination", remote.scope)
        require(get(db, "destination") == remote.scope, "destination_changed")
    sender = get(db, "sender")
    pending = db.execute(
        """SELECT digest,kind,at,body,attempts FROM objects
        WHERE sent IS NULL AND retry<=? ORDER BY retry,at LIMIT ?""",
        (now, limit),
    ).fetchall()
    for digest, kind, at, data, attempt in pending:
        error = None
        try:
            deliver(remote, sender, kind, at, digest, data)
        except Exception as exc:
            error = (
                "integrity" if str(exc) in ("ambiguous_object", "integrity") else "upload_failed"
            )
        with db:
            set_value(db, "attempt", now)
            set_value(db, "error", error)
            if error is None:
                db.execute(
                    "UPDATE objects SET sent=?,attempts=attempts+1,error=NULL WHERE digest=?",
                    (now, digest),
                )
                set_value(db, "verified", now)
            else:
                retry = now + min(15, 2 ** min(4, attempt)) * MINUTE
                db.execute(
                    "UPDATE objects SET attempts=attempts+1,retry=?,error=? WHERE digest=?",
                    (retry, error, digest),
                )
        if error == "upload_failed":
            break
    return sync_state(db)


def incident(db, group, code, category, at, trace, release):
    """One open episode per fault fingerprint, with immutable open/recovery notices."""
    service, module, phase = group
    key = "/".join(group)
    if code is None:
        for eid, body in db.execute(
            "SELECT id,body FROM events WHERE group_key=? AND recovered IS NULL AND last<=?",
            (key, at),
        ).fetchall():
            row = strict_json(body)
            row.update(
                recovered_ms=at, recovery_ms=at - row["first_ms"], recovery="observed_success"
            )
            db.execute("UPDATE events SET recovered=?,body=? WHERE id=?", (at, encoded(row), eid))
            stage(db, "incidents", at, row)
        return
    existing = db.execute(
        "SELECT body FROM events WHERE group_key=? AND code=? AND recovered IS NULL", (key, code)
    ).fetchone()
    if existing:
        row = strict_json(existing[0])
        row.update(last_ms=max(at, row["last_ms"]), count=row["count"] + 1)
        db.execute(
            "UPDATE events SET last=?,body=? WHERE id=?",
            (row["last_ms"], encoded(row), row["event_id"]),
        )
        return
    repeat = db.execute(
        "SELECT 1 FROM events WHERE group_key=? AND code=? LIMIT 1", (key, code)
    ).fetchone()
    eid = secrets.token_hex(16)
    row = {
        "schema": "fertile.incident.v1",
        "event_id": eid,
        "service": service,
        "module": module,
        "phase": phase,
        "code": code,
        "category": category,
        "summary": f"{module}/{phase}: {code}",
        "impact": module,
        "trace": trace,
        "deployment": release,
        "first_ms": at,
        "last_ms": at,
        "count": 1,
        "repeat": bool(repeat),
        "recovered_ms": None,
        "recovery_ms": None,
        "recovery": "unknown",
        "automatic_recovery": None,
        "context_from_ms": at - 5 * MINUTE,
    }
    db.execute(
        "INSERT INTO events VALUES(?,?,?,?,?,NULL,?)", (eid, key, code, at, at, encoded(row))
    )
    stage(db, "incidents", at, row)


def decode_event(raw, stream, hour):
    item = strict_json(raw)
    if stream == "sources":
        at, source, outcome = item["at_ms"], item["source"], item["outcome"]
        require(bounded(at, 10**15) and at // HOUR == hour and source in SOURCES)
        require(outcome in ERRORS | {"success", "connect", "disconnect", "persist"})
        if outcome == "persist":
            return None
        code = None if outcome in ("success", "connect") else outcome
        return (
            ("finance", source, "transport"),
            code,
            ("network" if outcome == "disconnect" else outcome),
            at,
            None,
        )
    row = validate(item, stream, hour)
    code = row["code"]
    if stream == "system":
        if code == "skipped":
            return None
        probe = row["probe"]
        service = probe.split(":")[1] if probe.startswith("service:") else "healthwatch"
        return (
            (service, probe, "health"),
            ("failed" if code == "failed" else None),
            "service",
            row["at_ms"],
            None,
        )
    if code not in FAULTS and code not in GOOD:
        return None
    return (
        ("finance", row.get("source", "finance"), row["phase"]),
        None if code in GOOD else code,
        FAULTS.get(code),
        row["at_ms"],
        row.get("trace"),
    )


def reduce_events(db, events, release, watermarks):
    """Keep incident transitions chronological without buffering a whole journal."""
    late = 0
    resolved = set()
    for event in sorted(events, key=lambda e: e[3]):
        group, code, category, at, trace = event
        key = "/".join(group)
        if at < watermarks.get(key, 0):
            # A notice may already have been delivered. Never reopen an old
            # outage or dismiss a current one on the basis of late evidence.
            late += 1
            continue
        watermarks[key] = at
        # The first success closes all open faults in this group. Until its
        # next fault, only the watermark changes, even across other groups.
        if code is not None:
            resolved.discard(key)
        elif key in resolved:
            continue
        else:
            resolved.add(key)
        incident(db, group, code, category, at, trace, release)
    events.clear()
    return late


def consume(db, conf, hour, release, sources=None, *, sealed=False):
    watermarks = get(db, "event_times", {})
    for name in ("system", "finance", "sources"):
        directory = sources if name == "sources" else conf.directory
        if directory is None:
            continue
        prev = db.execute(
            "SELECT offset,invalid FROM segments WHERE hour=? AND stream=?", (hour, name)
        ).fetchone()
        offset, invalid = prev or (0, 0)
        pending = []
        try:
            path = secure_dir(directory) / f"{name}-{hour}.jsonl"
            with secure_open(path) as handle:
                end = os.fstat(handle.fileno()).st_size
                require(end >= offset)
                handle.seek(offset)
                while handle.tell() < end:
                    start = handle.tell()
                    raw = handle.readline(min(1025, end - start))
                    oversized = len(raw) > 1024
                    while not raw.endswith(b"\n") and handle.tell() < end:
                        raw = handle.readline(min(4096, end - handle.tell()))
                        require(raw)
                    if not raw.endswith(b"\n"):
                        # A concurrent append can still finish before sealing.
                        invalid += int(sealed)
                        handle.seek(start)
                        break
                    if oversized:
                        invalid += 1
                        continue
                    try:
                        event = decode_event(raw, name, hour)
                    except (ValueError, TypeError, KeyError, AttributeError, RecursionError):
                        invalid += 1
                        continue
                    if event:
                        pending.append(event)
                        if len(pending) == 4096:
                            invalid += reduce_events(db, pending, release, watermarks)
                            offset = handle.tell()
                offset = handle.tell()
        except FileNotFoundError:
            if not prev:
                continue
            invalid += 1
        except (ValueError, OSError):
            invalid += 1
            pending.clear()
        invalid += reduce_events(db, pending, release, watermarks)
        db.execute("INSERT OR REPLACE INTO segments VALUES(?,?,?,?)", (hour, name, offset, invalid))
    set_value(db, "event_times", watermarks)


def summary(db, start, end, external, release):
    rows = [
        strict_json(row[0])
        for row in db.execute(
            "SELECT body FROM samples WHERE minute>=? AND minute<? ORDER BY minute",
            (start // MINUTE, end // MINUTE),
        )
    ]
    events = db.execute(
        """SELECT body FROM events WHERE first<? AND (recovered IS NULL OR recovered>=?)
                      ORDER BY first DESC LIMIT 257""",
        (end, start),
    ).fetchall()
    invalid, segments = db.execute(
        "SELECT coalesce(sum(invalid),0),count(*) FROM segments WHERE hour>=? AND hour<?",
        (start // HOUR, end // HOUR),
    ).fetchone()
    expected = (end - start) // MINUTE
    metrics = summarize(rows)
    # Current partition counts help triage a missing window, but they do
    # not reconstruct the past. Only timestamped progress belongs to it.
    in_window = (
        rows
        or segments
        or (external.get("compute") or {}).get("attempts")
        or any(
            product.get("completed_in_window")
            or any(
                start <= (product.get(k) or -1) < end
                for k in ("latest_data_ms", "verified_archive_ms", "research_snapshot_ms")
            )
            for product in external.get("collection", [])
        )
        or any(
            source.get("requests") is not None or source.get("connection", "unknown") != "unknown"
            for source in external.get("sources", [])
        )
    )
    observed = (
        in_window
        or external.get("collection")
        or external.get("compute") is not None
        or any(s.get("backlog") is not None for s in external.get("sources", []))
    )
    complete = (
        len(rows) == expected
        and metrics["health_samples"] == expected
        and not invalid
        and "compute_error" not in external
        and len(events) <= 256
        and external.get("source_evidence") == {"missing_hours": 0, "invalid_records": 0}
    )
    return dict(
        schema="fertile.observations.v1",
        period="hourly" if end - start == HOUR else "daily",
        start_ms=start,
        end_ms=end,
        samples=len(rows),
        expected_samples=expected,
        evidence="complete" if complete else ("partial" if observed else "missing"),
        snapshot_only=bool(observed and not in_window),
        invalid_records=invalid,
        segments=segments,
        incidents_truncated=len(events) > 256,
        incidents=[strict_json(row[0]) for row in events[:256]],
        deployment=release,
        sync=sync_state(db),
        **metrics,
        **external,
    )


def cleanup(db, cutoff):
    with db:
        for table, key, threshold in (
            ("samples", "minute", cutoff // MINUTE),
            ("segments", "hour", cutoff // HOUR),
            ("events", "recovered", cutoff),
        ):
            db.execute(f"DELETE FROM {table} WHERE {key}<?", (threshold,))
        # Local-only data expires normally. After binding, never discard an unconfirmed object.
        db.execute(
            "DELETE FROM objects WHERE at<? AND (sent IS NOT NULL OR ?)",
            (cutoff, get(db, "destination") is None and not get(db, "retain_pending")),
        )


def expire_sources(directory, cutoff):
    for path in secure_dir(directory).iterdir():
        match = re.fullmatch(r"sources-([1-9][0-9]{0,7})\.jsonl", path.name)
        if match and (int(match[1]) + 1) * HOUR <= cutoff:
            with secure_open(path, maximum=8 * 1024**2) as stream:
                require(os.path.samestat(path.lstat(), os.fstat(stream.fileno())))
                path.unlink()


def cycle(
    db, conf, now, *, sources=None, ledger=None, kind=None, export=finance_window, sampler=sample
):
    """One owner. Advance offsets, events and outbox atomically per sealed UTC hour."""
    release = identity(conf.root)
    hour = now // HOUR
    minute = now // MINUTE
    cutoff = now - conf.retention * DAY
    cleanup(db, cutoff - DAY)
    if not db.execute("SELECT 1 FROM samples WHERE minute=?", (minute,)).fetchone():
        row, prior = sampler(conf, now, get(db, "prior", {}))
        with db:
            db.execute("INSERT INTO samples VALUES(?,?)", (minute, encoded(row)))
            set_value(db, "prior", prior)
            set_value(db, "heartbeat", now)
    cursor = get(db, "cursor", hour - 1)
    if cursor < cutoff // HOUR:
        with db:
            set_value(
                db, "unobserved_hours", get(db, "unobserved_hours", 0) + cutoff // HOUR - cursor
            )
            # A failed first export must not count the same gap on restart.
            cursor = cutoff // HOUR
            set_value(db, "cursor", cursor)
    require(cursor <= hour, "clock_regressed")
    for h in range(cursor, min(hour + 1, cursor + 3)):
        end = (h + 1) * HOUR
        sealed = now >= end + SEAL
        windows = []
        if sealed:
            for width in [HOUR, DAY] if end % DAY == 0 else [HOUR]:
                external: dict = dict(sources=[], collection=[], source_evidence=None)
                if sources is not None:
                    try:
                        external = export(conf, sources, end - width, end)
                    except Exception:
                        external["source_error"] = "unavailable"
                if ledger is not None:
                    try:
                        external["compute"] = receipt_window(conf, ledger, kind, end - width, end)
                    except Exception:
                        external["compute"] = None
                        external["compute_error"] = "unavailable"
                windows.append((width, external))
        with db:
            consume(db, conf, h, release, sources, sealed=sealed)
            for width, external in windows:
                record = summary(db, end - width, end, external, release)
                stage(db, record["period"], end, record)
            if sealed:
                set_value(db, "cursor", h + 1)
            elif get(db, "cursor") is None:
                set_value(db, "cursor", h)
        if not sealed:
            break
    if sources is not None and get(db, "last_cleanup", 0) + HOUR <= now:
        try:
            expire_sources(sources, cutoff - HOUR)
        except (OSError, ValueError):
            with db:
                set_value(db, "cleanup_failed", True)
        else:
            with db:
                set_value(db, "cleanup_failed", False)
                set_value(db, "last_cleanup", now)
    return status(db, now)


def context(db, event_id):
    require(re.fullmatch("[0-9a-f]{32}", event_id))
    row = db.execute("SELECT body FROM events WHERE id=?", (event_id,)).fetchone()
    require(row is not None, "unknown_event")
    event = strict_json(row[0])
    # Never span a long-running outage with a single unbounded range.
    windows = []
    for at in dict.fromkeys((event["first_ms"], event["recovered_ms"] or event["last_ms"])):
        minute = at // MINUTE
        items = db.execute(
            "SELECT minute,body FROM samples WHERE minute BETWEEN ? AND ? ORDER BY minute",
            (minute - 5, minute + 5),
        )
        samples = [dict(at_ms=m * MINUTE, **strict_json(body)) for m, body in items]
        windows.append(dict(at_ms=at, samples=samples, missing_minutes=11 - len(samples)))
    return dict(event=event, windows=windows)


def status(db, now) -> dict:
    last = get(db, "heartbeat")
    pages = db.execute("PRAGMA page_count").fetchone()[0]
    size = db.execute("PRAGMA page_size").fetchone()[0]
    return dict(
        heartbeat_ms=last,
        cleanup_failed=get(db, "cleanup_failed", False),
        fresh=last is not None and 0 <= now - last < 3 * MINUTE,
        unobserved_hours=get(db, "unobserved_hours", 0),
        cursor_hour=get(db, "cursor"),
        bytes=pages * size,
        sync=sync_state(db),
    )
