"""Numeric summaries of local evidence. No raw records or driver errors leave this process."""

from contextlib import closing
from datetime import UTC, datetime
import os
from pathlib import Path
import re
import shutil
import sqlite3
import stat
import time

from host_config import Refused, check, decode, read
from production_references import expiration, settlement, sparse_fields

MIB = 1024**2
MIN_EPOCH_S = 946_684_800
MAX_EXACT = (1 << 53) - 1
DISPATCHER_MAX_AGE_S = 300
FORBIDDEN_CAUSES = frozenset({"password", "api_key", "api_token", "access_token", "client_secret"})
DISPATCHER_STATE_MAP = {
    "unconfigured": "unconfigured",
    "waiting": "waiting",
    "paused": "waiting",
    "paused_health_guard": "waiting",
    "starting": "starting",
    "running": "running",
    "idle": "running",
    "healthy": "running",
    "recovering": "recovering",
    "attention": "attention",
    "degraded": "attention",
    "degraded_low_cu": "attention",
    "error": "attention",
    "retrying": "retrying",
    "disabled": "disabled",
}
IB = """SELECT min(CASE WHEN actual>0 THEN day END),max(CASE WHEN actual>0 THEN day END),
    sum(state='complete'),sum(state IN ('waiting','running','retry')),sum(state IN ('retry','sparse')),
    sum(state='blocked'),sum(archive IS NOT NULL) FROM jobs WHERE source='ibkr'"""
OPTIONS = """SELECT min(CASE WHEN state='done' THEN day END),max(CASE WHEN state='done' THEN day END),
    sum(state='done'),sum(state IN ('waiting','running','retry')),sum(state IN ('retry','empty')),
    sum(state='blocked'),0 FROM work"""
TAPE = """SELECT min(day),max(day),count(*),sum(archive IS NULL),
    (SELECT count(*) FROM tape_days WHERE interruptions>0 OR conflicts>0 OR invalid>0),0,
    sum(archive IS NOT NULL) FROM tape_series"""
EVENTS = """SELECT date(min(available)/1000000000,'unixepoch'),
    date(max(available)/1000000000,'unixepoch'),count(*),0,0,0,count(*) FROM events"""


def valid_cause_slug(slug: str) -> bool:
    return (
        1 <= len(slug) <= 48
        and slug[0].isascii()
        and slug[0].islower()
        and not slug.endswith(("_", "-"))
        and "__" not in slug
        and "--" not in slug
        and bool(re.fullmatch(r"[a-z0-9_-]+", slug))
        and slug not in FORBIDDEN_CAUSES
    )


def valid_gap_symbol(symbol: str, *, ibkr: bool = False) -> bool:
    # The sole numeric-leading reference root is the dated CME euro future.
    if ibkr and symbol.startswith("6E-"):
        try:
            expiration(symbol)
        except Refused:
            return False
        return True
    if (
        not (1 <= len(symbol) <= 24)
        or not (symbol[0].isascii() and symbol[0].isupper())
        or symbol.endswith((".", "-"))
        or ".." in symbol
        or not re.fullmatch(r"[A-Z0-9.-]+", symbol)
    ):
        return False
    tail = (
        symbol.removeprefix("DU")
        if symbol.startswith("DU")
        else (symbol[1:] if symbol.startswith("U") else "")
    )
    if tail and tail.isascii() and tail.isdigit():
        return False
    return True


def _format_observed_ns(raw_ns: object, now_s: float, *, allow_future_days: int = 0) -> str | None:
    if not isinstance(raw_ns, int) or raw_ns <= 0:
        return None
    ts_s = raw_ns / 1_000_000_000 if raw_ns > 10**13 else float(raw_ns)
    max_s = now_s + (allow_future_days * 86400 if allow_future_days else 0)
    if ts_s < MIN_EPOCH_S:
        return None
    if not allow_future_days and ts_s > now_s:
        return None
    elif ts_s > max_s:
        return None
    return datetime.fromtimestamp(int(ts_s), tz=UTC).strftime("%Y-%m-%dT%H:%M:%SZ")


def _parse_valid_rfc3339(value: object, now_s: float) -> str | None:
    if not isinstance(value, str) or not re.fullmatch(
        r"\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}Z", value
    ):
        return None
    try:
        dt = datetime.strptime(value, "%Y-%m-%dT%H:%M:%SZ").replace(tzinfo=UTC)
    except ValueError:
        return None
    ts_s = dt.timestamp()
    if ts_s < MIN_EPOCH_S or ts_s > now_s + 2:
        return None
    return value


def _connect_readonly(path: Path):
    info = path.lstat()
    check(
        path.resolve() == path
        and stat.S_ISREG(info.st_mode)
        and info.st_nlink == 1
        and info.st_uid == os.getuid(),
        "unsafe",
    )
    deadline = time.monotonic() + 4
    db = sqlite3.connect(f"{path.as_uri()}?mode=ro", uri=True, timeout=0.5)
    db.execute("PRAGMA query_only=ON")
    db.execute("PRAGMA trusted_schema=OFF")
    db.set_progress_handler(lambda: int(time.monotonic() > deadline), 10000)
    return db


def query(path, sql):
    with closing(_connect_readonly(path)) as db:
        row = db.execute(sql).fetchone()
        if (
            sql == OPTIONS
            and db.execute(
                "SELECT 1 FROM sqlite_master WHERE type='table' AND name='cold_study'"
            ).fetchone()
        ):
            # The tape release marker is unrelated to option research inputs.
            (count,) = db.execute("SELECT count(*) FROM cold_study").fetchone()
            return (*row[:-1], count)
        return row


def _columns(db, table):
    return {column[1] for column in db.execute(f"PRAGMA table_info({table})")}


def _clock(row, now, latest=None, archive=None, retry=None):
    for field, ts in (
        ("latest_data_at", latest),
        ("verified_archive_at", archive),
        ("next_retry_at", retry),
    ):
        retrying = field == "next_retry_at"
        value = _format_observed_ns(ts, now, allow_future_days=366 if retrying else 0)
        if value:
            row[field] = (min if retrying else max)(row.get(field, value), value)


def _samples(row, candidates):
    selected = row.get("sample_gap_symbols", [])
    for (symbol,) in candidates:
        symbol = str(symbol).strip().upper()
        if len(selected) >= 16:
            break
        if symbol not in selected and valid_gap_symbol(symbol, ibkr=row["product"] == "ibkr"):
            selected.append(symbol)
    if selected:
        row["sample_gap_symbols"] = selected


def _daily(path, row, now, license_id):
    if not path.exists():
        return
    with closing(_connect_readonly(path)) as db:
        db.execute("BEGIN")
        if license_id and (
            not _columns(db, "owner")
            or not db.execute(
                "SELECT 1 FROM owner WHERE id=1 AND license=?", (license_id,)
            ).fetchone()
        ):
            return
        if _columns(db, "snapshots"):
            first, last, done, pending, archived, latest, stamp, retry = db.execute(
                """SELECT min(day),max(day),sum(state IN ('ready','not_reported')),
                sum(state='pending'),sum(chain_receipt IS NOT NULL OR oi_receipt IS NOT NULL),
                max(coalesce(oi_ns,chain_ns)),
                max(CASE WHEN oi_receipt IS NOT NULL THEN oi_ns WHEN chain_receipt IS NOT NULL THEN chain_ns END),
                min(CASE WHEN state='pending' AND next_ns>0 THEN next_ns END)
                FROM snapshots"""
            ).fetchone()
            if first:
                row["first_day"] = min(row["first_day"] or first, first)
                row["last_day"] = max(row["last_day"] or last, last)
                row["completed"] += done
                row["pending"] += pending
                row["archived"] += archived
                _clock(row, now, latest, stamp, retry)
                _samples(
                    row,
                    db.execute(
                        "SELECT root FROM snapshots WHERE state='pending' ORDER BY day DESC,root LIMIT 64"
                    ),
                )
        if _columns(db, "directory_retry"):
            _clock(
                row,
                now,
                retry=db.execute(
                    "SELECT min(next_ns) FROM directory_retry WHERE next_ns>0"
                ).fetchone()[0],
            )


def _enrich_ledger_coverage(db, row, now):
    product = row["product"]
    if product == "macro":
        if "recorded" in _columns(db, "events"):
            _clock(
                row, now, *db.execute("SELECT max(available),max(recorded) FROM events").fetchone()
            )
        if _columns(db, "quarantine_receipts"):
            row["gaps"] = db.execute("SELECT count(*) FROM quarantine_receipts").fetchone()[0]
            if row["gaps"]:
                row["backlog_by_cause"] = {"quarantined": row["gaps"]}
        return
    if product == "flow":
        if "last_ns" in _columns(db, "tape_days"):
            latest = db.execute("SELECT max(last_ns) FROM tape_days").fetchone()[0]
            stamp = db.execute(
                "SELECT max(d.last_ns) FROM tape_days d JOIN tape_series s USING(day) WHERE s.archive IS NOT NULL"
            ).fetchone()[0]
            _clock(row, now, latest, stamp)
        counts = db.execute(
            "SELECT sum(interruptions>0),sum(conflicts>0),sum(invalid>0) FROM tape_days"
        ).fetchone()
        causes = {
            k: v
            for k, v in zip(
                ("interrupted", "print_conflict", "stream_invalid", "unarchived"),
                (*counts, row["pending"]),
                strict=True,
            )
            if v
        }
        if causes:
            row["backlog_by_cause"] = causes
        if "symbol" in _columns(db, "print_conflicts"):
            _samples(
                row,
                db.execute(
                    "SELECT DISTINCT symbol FROM print_conflicts ORDER BY day DESC,symbol LIMIT 64"
                ),
            )
        if "symbol" in _columns(db, "tape_series"):
            _samples(
                row,
                db.execute("""SELECT DISTINCT s.symbol FROM tape_series s JOIN tape_days d USING(day)
                WHERE s.archive IS NULL OR d.interruptions>0 ORDER BY s.day DESC,s.symbol LIMIT 64"""),
            )
        return

    ib = product == "ibkr"
    table = "jobs" if ib else "work"
    columns = _columns(db, table)
    source = "source='ibkr' AND " if ib else ""
    cause = "cause" if ib else "reason"
    if cause in columns:
        active = (
            "state!='complete'"
            if ib
            else "state IN ('waiting','running','retry','blocked','paused')"
        )
        causes = {}
        for raw, count in db.execute(f"""SELECT coalesce({cause},state),count(*) FROM {table}
            WHERE {source}{active} GROUP BY coalesce({cause},state) ORDER BY count(*) DESC,1 LIMIT 32"""):
            raw = str(raw).strip().lower()
            slug = {"throttled": "pacing", "denied": "not_entitled"}.get(raw, raw)
            if valid_cause_slug(slug):
                causes[slug] = causes.get(slug, 0) + count
        if causes:
            row["backlog_by_cause"] = causes

    if ib:
        if "updated_ns" in columns:
            condition = "actual>0"
            if "cause" in columns:
                condition += (
                    " OR (state='sparse' AND cause IN ('settled_sparse','no_trade_confirmed'))"
                )
            _clock(
                row,
                now,
                *db.execute(f"""SELECT max(CASE WHEN {condition} THEN updated_ns END),
                  max(CASE WHEN archive IS NOT NULL THEN updated_ns END)
                  FROM jobs WHERE source='ibkr'""").fetchone(),
            )
        if "symbol" in columns:
            db.create_function("settlement", 7, settlement, deterministic=True)
            _samples(
                row,
                db.execute(f"""SELECT symbol FROM jobs WHERE source='ibkr' AND
                (state IN ('blocked','retry') OR (state='sparse' AND settlement(symbol,{sparse_fields(db)}) IS NULL))
                ORDER BY CASE state WHEN 'blocked' THEN 0 WHEN 'retry' THEN 1 ELSE 2 END,
                  day DESC,symbol LIMIT 128"""),
            )
    else:
        if "completed_ns" in columns:
            _clock(
                row,
                now,
                db.execute(
                    "SELECT max(completed_ns) FROM work WHERE state IN ('done','empty')"
                ).fetchone()[0],
            )
        if "available_ns" in _columns(db, "option_bars"):
            _clock(row, now, db.execute("SELECT max(available_ns) FROM option_bars").fetchone()[0])
        if "root" in columns:
            _samples(
                row,
                db.execute("""SELECT root FROM work WHERE state IN ('blocked','retry','paused') AND root!='*'
                ORDER BY CASE state WHEN 'blocked' THEN 0 WHEN 'retry' THEN 1 ELSE 2 END, day DESC,root LIMIT 128"""),
            )
        cold = _columns(db, "cold_study")
        if cold:
            valid = (
                "WHERE length(digest)=64 AND digest NOT GLOB '*[^a-f0-9]*'"
                if "digest" in cold
                else ""
            )
            row["archived"] = db.execute(f"SELECT count(*) FROM cold_study {valid}").fetchone()[0]

    retry_col = next(
        (c for c in ("due_ms", "next_ns", "retry_ns", "retry_at") if c in columns), None
    )
    if retry_col:
        pending = "state IN ('waiting','running','retry')" if ib else "state IN ('waiting','retry')"
        extra = "" if ib else f" AND {retry_col}>0"
        retry = db.execute(
            f"SELECT min({retry_col}) FROM {table} WHERE {source}{pending}{extra}"
        ).fetchone()[0]
        if isinstance(retry, int):
            if retry_col == "due_ms":
                retry *= 1_000_000
            if ib and "pause_until" in _columns(db, "handoff"):
                pause = db.execute("SELECT pause_until FROM handoff WHERE id=1").fetchone()
                if pause and isinstance(pause[0], int):
                    retry = max(retry, pause[0] * 1_000_000)
            _clock(row, now, retry=retry)


def coverage(product, path, sql, *, snapshot_watermarks=None, now_s=None):
    now = time.time() if now_s is None else float(now_s)
    result: dict[str, object] = dict(
        product=product,
        first_day=None,
        last_day=None,
        completed=0,
        pending=0,
        gaps=0,
        blocked=0,
        archived=0,
    )
    owner = None
    if path.exists() or product != "theta":
        with closing(_connect_readonly(path)) as db:
            db.execute("BEGIN")
            first, last, *values = db.execute(sql).fetchone()
            result.update(first_day=first, last_day=last)
            result.update(
                zip(
                    ("completed", "pending", "gaps", "blocked", "archived"),
                    (n or 0 for n in values),
                    strict=True,
                )
            )
            _enrich_ledger_coverage(db, result, now)
            if product == "theta" and "license" in _columns(db, "option_owner"):
                owner = db.execute("SELECT license FROM option_owner WHERE id=1").fetchone()
    if product == "theta":
        _daily(path.with_name("option-days-v1.sqlite"), result, now, owner[0] if owner else None)
    if isinstance(snapshot_watermarks, dict):
        snap_ts = _parse_valid_rfc3339(snapshot_watermarks.get(product), now)
        if snap_ts:
            result["research_snapshot_at"] = snap_ts
    return result


def read_research_dispatcher_status(
    status_file: Path, *, now_s: float | None = None
) -> dict | None:
    if not status_file.exists():
        return None
    current_s = time.time() if now_s is None else float(now_s)
    try:
        raw = decode(read(status_file))
    except Exception:
        return None
    if raw.get("schema", "research-dispatcher-status.v1") != "research-dispatcher-status.v1":
        return None
    mapped_state = DISPATCHER_STATE_MAP.get(str(raw.get("status", "")))
    if mapped_state is None:
        return None
    if raw.get("low_cu_alert") is True and mapped_state == "running":
        mapped_state = "attention"
    active = raw.get("active_colab_sessions")
    maximum = raw.get("max_colab_sessions")
    reaped = raw.get("reaped_orphans")
    raw_nodes = raw.get("online_research_nodes", 0)
    node_count = len(raw_nodes) if isinstance(raw_nodes, list) else raw_nodes
    if (
        type(active) is not int
        or type(maximum) is not int
        or type(reaped) is not int
        or type(node_count) is not int
        or not (0 <= active <= maximum <= 1024)
        or not (0 <= node_count <= 1024)
        or not (0 <= reaped <= MAX_EXACT)
    ):
        return None
    summary: dict[str, object] = {
        "status": mapped_state,
        "active_colab_sessions": active,
        "max_colab_sessions": maximum,
        "reaped_orphans": reaped,
        "online_research_nodes": node_count,
    }
    reap_at = _parse_valid_rfc3339(raw.get("last_orphan_reap_at"), current_s)
    if reap_at is not None:
        # The reaper stamps every pass. Regenerating the host summary does not
        # make an old dispatcher observation current.
        age = current_s - datetime.fromisoformat(reap_at).timestamp()
        if not 0 <= age <= DISPATCHER_MAX_AGE_S:
            return None
        summary["last_orphan_reap_at"] = reap_at
    elif raw.get("last_orphan_reap_at") is not None or mapped_state not in (
        "disabled",
        "unconfigured",
    ):
        return None
    return summary


def storage(cache, budget):
    total, _, free = shutil.disk_usage(cache)
    size = 0
    for parent, _, files in os.walk(cache, followlinks=False):
        for name in files:
            try:
                info = os.stat(os.path.join(parent, name), follow_symlinks=False)
            except FileNotFoundError:
                continue
            if stat.S_ISREG(info.st_mode):
                size += info.st_blocks * 512
    return dict(
        budget_mib=budget * 1024,
        used_mib=(size + MIB - 1) // MIB,
        free_mib=free // MIB,
        total_mib=total // MIB,
    )


def _databento(path, cfg, now_ns):
    """Observe a single read snapshot. Never infer coverage from a running process."""
    from production_market import day, feed_id, history_starts, market_day

    today = str(market_day())
    with closing(_connect_readonly(path)) as db:
        db.execute("BEGIN")
        # The latest visible revision can shorten a listing. Resolve revisions
        # before filtering dates, and reject overlapping listing identities.
        symbols, unique = db.execute(
            """SELECT count(*),count(DISTINCT symbol) FROM definitions d
            WHERE since<=? AND until_day>=? AND available=(
                SELECT max(available) FROM definitions
                WHERE symbol=d.symbol AND since=d.since AND available<=?)""",
            (today, today, now_ns),
        ).fetchone()
        if symbols != unique:
            raise ValueError("ambiguous roster")
        args = ()
        where = ""
        aliases = {}
        if cfg is not None:
            starts = history_starts(cfg)
            if not starts:
                return symbols, None
            aliases = {feed_id(cfg, alias): alias for alias in starts}
            where = "WHERE " + " OR ".join("(r.feed=? AND r.day>=?)" for _ in aliases)
            args = tuple(v for feed, alias in aliases.items() for v in (feed, starts[alias]))
        held = "0"
        if _columns(db, "archive_review"):
            held = """EXISTS (SELECT 1 FROM archive_review a
                      WHERE (a.feed,a.day,a.symbol)=(r.feed,r.day,r.symbol))"""
        first, last, completed, pending, gaps, blocked, archived, invalid = db.execute(
            f"""WITH slices AS (
                SELECT day,actual,expected,archive,{held} AS held FROM received r {where}
            )
            SELECT min(CASE WHEN actual>0 THEN day END),max(CASE WHEN actual>0 THEN day END),
              count(*) FILTER (WHERE actual=expected AND NOT held),
              count(*) FILTER (WHERE actual<expected AND NOT held),
              count(*) FILTER (WHERE actual<expected),
              count(*) FILTER (WHERE held),
              count(*) FILTER (WHERE archive IS NOT NULL AND NOT held),
              count(*) FILTER (WHERE expected<=0 OR actual<0 OR actual>expected
                OR typeof(expected)!='integer' OR typeof(actual)!='integer'
                OR (archive IS NOT NULL AND actual!=expected))
            FROM slices""",
            args,
        ).fetchone()
        if invalid:
            raise ValueError("invalid coverage")
        if first is not None:
            day(first)
            day(last)
        result: dict[str, object] = dict(
            product="databento",
            first_day=first,
            last_day=last,
            completed=completed,
            pending=pending,
            gaps=gaps,
            blocked=blocked,
            archived=archived,
        )
        if aliases and _columns(db, "reconciliation"):
            # A later successful call for a different product cannot clear these
            # outstanding partitions. Only expose known reasons, never provider text.
            reasons = {
                "pending",
                "missing",
                "incomplete",
                "partial",
                "not_found",
                "unavailable",
                "not_entitled",
                "payment_required",
                "rate_limited",
                "split_required",
                "unreported",
            }
            causes = {}
            retries = []
            for feed, reason, count, due in db.execute(
                f"""SELECT r.feed, r.reason, count(*), min(nullif(r.retry_after, 0))
                    FROM reconciliation r {where}
                    GROUP BY r.feed, r.reason""",
                args,
            ):
                name = aliases[feed] + "_" + (reason if reason in reasons else "unknown")
                causes[name] = causes.get(name, 0) + count
                retry = _format_observed_ns(due, now_ns / 1e9, allow_future_days=1)
                if retry:
                    retries.append(retry)
            if causes:
                result["backlog_by_cause"] = causes
            if retries:
                result["next_retry_at"] = min(retries)
        return symbols, result


def observe(
    ledger,
    cache,
    budget,
    *,
    cfg=None,
    run_dir: Path | None = None,
    dispatcher_file: Path | None = None,
):
    now_s = time.time()
    snapshot_watermarks: dict[str, str] = {}
    if run_dir is not None:
        wm_file = run_dir / "research-snapshot-status.json"
        if wm_file.exists():
            try:
                wm_data = decode(read(wm_file))
                if isinstance(wm_data.get("products"), dict):
                    snapshot_watermarks = {
                        str(k): str(v) for k, v in wm_data["products"].items() if isinstance(v, str)
                    }
            except Exception:
                snapshot_watermarks = {}
    rows = []
    errors = set()
    symbols = 0
    for key, name, sql in (
        ("ibkr", "minutes-v1.sqlite", IB),
        ("theta", "options-v1.sqlite", OPTIONS),
        ("flow", "tape-v1.sqlite", TAPE),
    ):
        try:
            path = ledger / name
            if path.exists() or (key == "theta" and (ledger / "option-days-v1.sqlite").exists()):
                if key == "ibkr":
                    with closing(_connect_readonly(path)) as db:
                        if "until_day" in _columns(db, "listings"):
                            symbols = db.execute(
                                "SELECT count(*) FROM listings WHERE until_day IS NULL"
                            ).fetchone()[0]
                rows.append(
                    coverage(
                        key,
                        path,
                        sql,
                        snapshot_watermarks=snapshot_watermarks,
                        now_s=now_s,
                    )
                )
        except (OSError, sqlite3.Error, ValueError):
            errors.add("ibkr" if key == "ibkr" else "options")
    payload = dict(symbols=symbols, storage=storage(cache, budget), coverage=rows)
    equities = ledger / "databento-v1.sqlite"
    if (cfg is None and equities.exists()) or (cfg is not None and cfg.get("databento")):
        # An old IBKR directory cannot attest the active Databento universe.
        payload.update(symbols=0, symbols_known=False)
        try:
            if equities.exists():
                roster, result = _databento(equities, cfg, time.time_ns())
                payload.update(symbols=roster, symbols_known=True)
                if result is not None:
                    snap = _parse_valid_rfc3339(snapshot_watermarks.get("databento"), now_s)
                    if snap:
                        result["research_snapshot_at"] = snap
                    rows.append(result)
        except (OSError, sqlite3.Error, ValueError, KeyError, Refused):
            errors.add("databento")
    candidates = []
    if dispatcher_file is not None:
        candidates.append(dispatcher_file)
    if run_dir is not None:
        candidates.extend(
            [
                run_dir / "dispatcher-status.json",
                run_dir.parent / "research-dispatcher/dispatcher-status.json",
            ]
        )
    for candidate in candidates:
        disp = read_research_dispatcher_status(candidate, now_s=now_s)
        if disp is not None:
            payload["research_dispatcher"] = disp
            break
    return payload, errors
