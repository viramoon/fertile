"""IBKR reference whitelist and local-only evidence for the holder console."""

from contextlib import closing
from datetime import date, datetime, timedelta
from pathlib import Path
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
FUTURES = re.compile(r"(VX|VXM|ES|NQ|RTY|SOFR|6E|YM|ZN|ZB|GC|CL)-([0-9]{8})")
DEFAULTS = dict(ib_futures=[], ib_lines=100, ib_reserve=5)
EARLIEST = date(2007, 1, 3)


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
    check(all(s in REFERENCES for s in names) and len(set(names)) == len(names), "license")
    lines, reserve = cfg["ib_lines"], cfg["ib_reserve"]
    check(
        type(lines) is int and type(reserve) is int and 0 <= reserve < lines <= 100, "ib_capacity"
    )
    history = {name: str(EARLIEST) for name in names}
    core = list(names)
    dated = {}
    if cfg["vx"]:
        for symbol, since in contracts.items():
            end = expiration(symbol)
            check(
                symbol.startswith("VX-") and EARLIEST <= date.fromisoformat(since) < end,
                "ib_contract",
            )
            dated[symbol] = (end, since)
    for symbol in cfg["ib_futures"]:
        end = expiration(symbol)
        dated.setdefault(symbol, (end, str(max(EARLIEST, end - timedelta(days=275)))))
    for symbol, (end, since) in sorted(dated.items()):
        history[symbol] = since
        if today < end:
            core.append(symbol)
    check(len(core) <= lines - reserve, "ib_capacity")
    check(len(history) <= 100, "ib_history")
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
        and 0 <= actual < expected <= (1380 if FUTURES.fullmatch(symbol) else 390)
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
