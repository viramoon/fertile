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
from production_references import expiration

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


def _enrich_ledger_coverage(product: str, path: Path, row: dict, now_s: float) -> None:
    with closing(_connect_readonly(path)) as db:
        table = {"ibkr": "jobs", "theta": "work", "flow": "tape_series"}.get(product)
        if not table:
            return
        cols = {str(r[1]) for r in db.execute(f"PRAGMA table_info({table})").fetchall()}
        where_src = " WHERE source='ibkr'" if product == "ibkr" and "source" in cols else ""

        ts_col = next((c for c in ("updated_ns", "completed_ns", "recorded_ns") if c in cols), None)
        if ts_col:
            available = where_src
            if product == "ibkr" and "actual" in cols:
                available += " AND actual>0 AND state IN ('complete','sparse')"
            elif product == "theta":
                available = " WHERE state='done'"
            (latest_val,) = db.execute(f"SELECT max({ts_col}) FROM {table}{available}").fetchone()
            ts_str = _format_observed_ns(latest_val, now_s)
            if ts_str:
                row["latest_data_at"] = ts_str
            if "archive" in cols:
                arch_where = (
                    f"{where_src} AND archive IS NOT NULL"
                    if where_src
                    else " WHERE archive IS NOT NULL"
                )
                (arch_val,) = db.execute(
                    f"SELECT max({ts_col}) FROM {table}{arch_where}"
                ).fetchone()
                arch_str = _format_observed_ns(arch_val, now_s)
                if arch_str:
                    row["verified_archive_at"] = arch_str

        retry_col = next(
            (c for c in ("retry_ns", "next_ns", "due_ms", "retry_at") if c in cols), None
        )
        if retry_col and "state" in cols:
            retry_where = (
                f"{where_src} AND state='retry' AND {retry_col}>0"
                if where_src
                else f" WHERE state='retry' AND {retry_col}>0"
            )
            (next_val,) = db.execute(
                f"SELECT min({retry_col}) FROM {table}{retry_where}"
            ).fetchone()
            if retry_col == "due_ms" and isinstance(next_val, int):
                next_val *= 1_000_000
            retry_str = _format_observed_ns(next_val, now_s, allow_future_days=365)
            if retry_str:
                row["next_retry_at"] = retry_str

        cause_col = next((c for c in ("cause", "reason") if c in cols), None)
        if cause_col and "state" in cols:
            cause_where = (
                f"{where_src} AND state IN ('retry','sparse','blocked','empty') AND {cause_col} IS NOT NULL"
                if where_src
                else f" WHERE state IN ('retry','sparse','blocked','empty') AND {cause_col} IS NOT NULL"
            )
            causes: dict[str, int] = {}
            for raw_cause, cnt in db.execute(
                f"SELECT {cause_col}, count(*) FROM {table}{cause_where} GROUP BY {cause_col} ORDER BY count(*) DESC, {cause_col} ASC LIMIT 32"
            ).fetchall():
                slug = str(raw_cause).strip().lower()
                if valid_cause_slug(slug) and isinstance(cnt, int) and 0 < cnt <= MAX_EXACT:
                    causes[slug] = cnt
            if causes:
                row["backlog_by_cause"] = causes

        sym_col = next((c for c in ("symbol", "root") if c in cols), None)
        if sym_col and "state" in cols:
            gap_where = (
                f"{where_src} AND state IN ('retry','sparse','empty') AND {sym_col} IS NOT NULL"
                if where_src
                else f" WHERE state IN ('retry','sparse','empty') AND {sym_col} IS NOT NULL"
            )
            samples: list[str] = []
            seen: set[str] = set()
            for (raw_sym,) in db.execute(
                f"SELECT DISTINCT {sym_col} FROM {table}{gap_where} ORDER BY {sym_col} ASC LIMIT 32"
            ).fetchall():
                sym = str(raw_sym).strip().upper()
                if valid_gap_symbol(sym, ibkr=product == "ibkr") and sym not in seen:
                    seen.add(sym)
                    samples.append(sym)
                if len(samples) >= 16:
                    break
            if samples:
                row["sample_gap_symbols"] = samples


def coverage(product, path, sql, *, snapshot_watermarks=None, now_s=None):
    current_s = time.time() if now_s is None else float(now_s)
    first, last, *values = query(path, sql)
    result = dict(
        product=product,
        first_day=first,
        last_day=last,
        **dict(
            zip(
                ("completed", "pending", "gaps", "blocked", "archived"),
                (n or 0 for n in values),
                strict=True,
            )
        ),
    )
    _enrich_ledger_coverage(product, path, result, current_s)
    if isinstance(snapshot_watermarks, dict):
        snap_ts = _parse_valid_rfc3339(snapshot_watermarks.get(product), current_s)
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


def observe(
    ledger, cache, budget, *, run_dir: Path | None = None, dispatcher_file: Path | None = None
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
            if path.exists():
                if key == "ibkr":
                    symbols = query(path, "SELECT count(*) FROM listings WHERE until_day IS NULL")[
                        0
                    ]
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
