"""IBKR reference whitelist and local-only evidence for the holder console."""

from contextlib import closing
from datetime import date, datetime, timedelta
from pathlib import Path
from hashlib import sha256
import json
import re
import sqlite3
from zoneinfo import ZoneInfo

from host_config import check, Refused

# Old releases only understand the original six indices and VX.
INDEXES = ("SPX", "XSP", "VIX", "VVIX", "RUT", "NDX")
REFERENCES = (
    *INDEXES,
    "INDU",
    *(f"{kind}-{venue}" for venue in ("NYSE", "NASD") for kind in ("TICK", "TRIN", "AD", "VOL")),
)
# Read-only validation of the old pinned release, never the dynamic discovery grammar.
LEGACY_FAMILIES = "VX|VXM|ES|NQ|RTY|SOFR|6E|YM|ZN|ZB|GC|CL"
FUTURES = re.compile(r"(" + LEGACY_FAMILIES + r")-([0-9]{8})")
DEFAULTS = dict(ib_futures=[], ib_lines=100, ib_reserve=5)
EARLIEST = date(2007, 1, 3)


def cash_candidate(name):
    """Reject ambiguous identities before importing a USD/STK route or definition.

    This legacy filter grants nothing. In paired releases Finance separately
    applies the current exchange policy and the broker's exact contract details.
    """
    return (
        name not in REFERENCES
        and not re.fullmatch(r"D?U[0-9]+", name)
        and not re.search(r"-[0-9]{6,8}$", name)
        and not re.fullmatch(r".+[0-9]{6}[CP][0-9]{8}", name)
        and not ("-" in name and name.partition("-")[0] in LEGACY_FAMILIES.split("|"))
    )


def dated_record(symbol):
    """Recognize a calendar date on an existing receipt, never grant a subscription."""
    match = re.fullmatch(r"[A-Z0-9]{1,16}-([0-9]{8})", symbol)
    if not match:
        return False
    try:
        date.fromisoformat(match[1])
        return True
    except ValueError:
        return False


def market_day() -> date:
    return datetime.now(ZoneInfo("America/New_York")).date()


def expiration(name: str) -> date:
    match = FUTURES.fullmatch(name) if isinstance(name, str) else None
    if match is None:
        raise Refused("ib_contract") from None
    try:
        end = date.fromisoformat(name.split("-")[1])
    except ValueError:
        raise Refused("ib_contract") from None
    check(EARLIEST < end <= date(2261, 12, 31), "ib_contract")
    return end


def plan(cfg, contracts, *, today=None):
    """Return the exact two sets sent to Finance, including any generated VX."""
    today = today or market_day()
    names = cfg["indexes"]
    check(
        all(s in REFERENCES for s in names) and len(set(names)) == len(names),
        "license",
        field="indexes",
        label="迁移前的指数范围",
        reason="包含不受支持或重复的指数代码。",
        suggestion="请仅保留受支持的唯一指数代码。",
    )
    lines, reserve = cfg["ib_lines"], cfg["ib_reserve"]
    check(
        type(lines) is int and type(reserve) is int and 0 <= reserve < lines <= 100,
        "ib_capacity",
        field="ib_reserve",
        label="行情线总额 / 其他客户端预留",
        reason="行情线总额须在 1–100 之间且严格大于预留额度。",
        suggestion="请调整行情线总额或减少其他客户端预留额度。",
    )
    raw_sources = cfg.get("asset_sources") or {}
    if "indi" in raw_sources or "futures" in raw_sources:
        indi_on = raw_sources.get("indi") == "ibkr"
        futures_on = raw_sources.get("futures") == "ibkr"
    elif cfg.get("ib_indi_enabled") or cfg.get("ib_futures_enabled"):
        indi_on = bool(cfg.get("ib_indi_enabled"))
        futures_on = bool(cfg.get("ib_futures_enabled"))
    else:
        indi_on = bool(cfg.get("ib", True))
        futures_on = bool(cfg.get("ib", True))

    explicit_mode = (
        (not cfg.get("ib_indi_live", True))
        or bool(cfg.get("ib_indi_history"))
        or bool(cfg.get("ib_indi_history_start"))
        or bool(cfg.get("ib_indi_history_end"))
        or (not cfg.get("ib_futures_live", True))
        or bool(cfg.get("ib_futures_history"))
        or bool(cfg.get("ib_futures_history_start"))
        or bool(cfg.get("ib_futures_history_end"))
    )
    indi_live = indi_on and (bool(cfg.get("ib_indi_live", True)) if explicit_mode else True)
    indi_hist = indi_on and (bool(cfg.get("ib_indi_history", False)) if explicit_mode else True)
    fut_live = futures_on and (bool(cfg.get("ib_futures_live", True)) if explicit_mode else True)
    fut_hist = futures_on and (
        bool(cfg.get("ib_futures_history", False)) if explicit_mode else True
    )

    indi_start = cfg.get("ib_indi_history_start") or str(EARLIEST)
    fut_start_override = cfg.get("ib_futures_history_start") or ""

    history = {name: indi_start for name in names} if indi_hist else {}
    core = list(names) if indi_live else []
    dated = {}
    if futures_on:
        if cfg["vx"]:
            for symbol, since in contracts.items():
                end = expiration(symbol)
                check(
                    symbol.startswith("VX-") and EARLIEST <= date.fromisoformat(since) < end,
                    "ib_contract",
                    field="vx",
                    label="CFE Enhanced · VX 标准月",
                    reason="自动 VX 合约日期范围无效。",
                )
                dated[symbol] = (end, since)
        for symbol in cfg["ib_futures"]:
            end = expiration(symbol)
            dated.setdefault(symbol, (end, str(max(EARLIEST, end - timedelta(days=275)))))
    for symbol, (end, since) in sorted(dated.items()):
        if fut_hist:
            history[symbol] = fut_start_override or since
        if fut_live and today < end:
            core.append(symbol)
    check(
        len(core) <= lines - reserve,
        "ib_capacity",
        field="ib_lines",
        label="行情线总额",
        reason="实时参考清单超出可用行情线额度（总额减预留）。",
        suggestion="请增加行情线总额、减少预留或缩减参考合约清单。",
    )
    check(
        len(history) <= 100,
        "ib_history",
        field="indexes",
        label="参考合约清单",
        reason="历史参考清单超过 100 条上限。",
        suggestion="请缩减参考合约清单后再保存。",
    )
    return core, history


def requires_new_owner(cfg):
    return bool(cfg["ib_futures"] or set(cfg["indexes"]).difference(INDEXES))


def sparse_fields(db):
    columns = {row[1] for row in db.execute("PRAGMA table_info(jobs)")}
    # Only schemas predating the presence bitmap can use the legacy explicit marker.
    return (
        ",".join(
            name if name in columns else "NULL"
            for name in ("state", "cause", "actual", "expected", "daily")
        )
        + f",{int('daily' not in columns)}"
    )


def settlement(symbol, state, cause, actual, expected, daily, legacy):
    if state not in ("sparse", None) or cause not in ("no_trade_confirmed", "settled_sparse"):
        return None
    if legacy:
        return "no_trade" if cause == "no_trade_confirmed" and actual in (None, 0) else None
    if not isinstance(daily, str) or len(daily) > 65536:
        return None
    try:
        meta = json.loads(daily)
    except (ValueError, RecursionError):
        return None
    if not isinstance(meta, dict) or meta.get("schema") != "settled-sparse.v1":
        return None
    presence = meta.get("presence")
    if not (
        type(actual) is int
        and type(expected) is int
        and 0 <= actual < expected <= (1380 if dated_record(symbol) else 390)
        and meta.get("observed") == actual
        and meta.get("expected") == expected
        and type(meta.get("confirmations")) is int
        and meta["confirmations"] >= 2
        and isinstance(presence, str)
        and len(presence) == expected
        and presence.count("b") == actual
        and presence.count("n") == expected - actual
        and (cause == "no_trade_confirmed") == (actual == 0)
    ):
        return None
    return "settled_sparse" if actual else "no_trade"


def report(path: Path, symbols: list[str], today: date) -> dict:
    """Only return selected symbols and classified evidence, never raw broker messages."""
    from production_status import _connect_readonly

    start = today - timedelta(days=6)
    # Newest row is the current historical state. A quiet day requires explicit
    # confirmation, including when a blocked row has zero observed bars.
    results = {}
    if symbols and path.is_file():
        try:
            with closing(_connect_readonly(path)) as db:
                params = ",".join("?" for _ in symbols)
                rows = db.execute(
                    f"SELECT symbol, day, {sparse_fields(db)} FROM jobs WHERE source='ibkr' "
                    f"AND day BETWEEN ? AND ? AND symbol IN ({params}) ORDER BY day DESC",
                    (str(start), str(today), *symbols),
                )
                for symbol, day, state, cause, *proof in rows:
                    if cause in ("not_entitled", "NotEntitled", "permission", "denied"):
                        kind = "not_entitled"
                    elif confirmed := settlement(symbol, state, cause, *proof):
                        kind = confirmed
                    elif state == "complete":
                        kind = "complete"
                    elif state in ("waiting", "running"):
                        kind = "pending"
                    else:
                        kind = "gap"
                    results.setdefault(symbol, {})[day] = kind
        except (sqlite3.Error, ValueError, OSError):
            results.clear()
    return dict(start=str(start), end=str(today), days={s: results.get(s, {}) for s in symbols})


def managed_evidence(owner, symbol, use, start, end, now):
    """Require the actual line of the committed generation and a fresh receipt."""
    from host_config import decode
    from production_status import _connect_readonly

    try:
        active = owner.intent.effective()
        if not active or active["disabled"]:
            return "outside_scope"
        with closing(_connect_readonly(owner.ledger / "contracts.sqlite")) as db:
            db.execute("BEGIN")
            stamp, body = db.execute(
                "SELECT generation,body FROM market_head JOIN market_outbox USING(generation)"
            ).fetchone()
            plan = decode(body)
            if (
                sha256(body).hexdigest() != stamp
                or plan["schema"] != "reference-owner.v1"
                or plan["intent"] != active["generation"]
                or plan["policy"] != active["policy"]
                or not plan["asof"] <= now < plan["expires"]
            ):
                return "unknown"
            if use != "live":
                allowed = db.execute(
                    """SELECT source_id FROM owner_history WHERE generation=? AND name=?
                       AND first<=? AND last>=? AND expires>?""",
                    (stamp, symbol, start, end, now),
                ).fetchall()
                if len(allowed) != 1:
                    return "outside_scope"
                return int(allowed[0][0])
            lines = [
                line for line in plan["lines"] if line["name"] == symbol and line["ends_ns"] > now
            ]
            if len(lines) != 1:
                return "outside_scope"
            line = lines[0]
            if line["identity"] not in plan["active"]:
                return "pending"
            observed, session, payload = db.execute(
                "SELECT observed_ns,session,body FROM ib_line_snapshot WHERE id=1"
            ).fetchone()
            if session != plan["session"] or not 0 <= now - observed <= 15 * 10**9:
                return "pending"
            rows = [
                row
                for row in json.loads(payload)
                if row["identity"] == line["identity"]
                and row["version"] == line["version"]
                and row["session"] == session
                and row["con_id"] == str(line["con_id"])
                and line["requested_ns"] <= row["at"] <= observed
                and now - row["at"] <= 30 * 10**9
            ]
            if len(rows) != 1:
                return "pending"
            return {
                "realtime": "confirmed_live",
                "delayed": "delayed",
                "denied": "not_entitled",
            }.get(rows[0]["state"], "pending")
    except (OSError, ValueError, KeyError, TypeError, sqlite3.Error):
        return "unknown"
