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


ALLOWED_EQUITY_VENUES = frozenset({"XNYS", "XNAS", "ARCX", "ARCA", "NASDAQ", "NYSE"})
_EQUITY_ASSETS = frozenset({"stock", "etf", "stk"})


def _normalize_equity_venue(raw: object) -> str:
    venue = str(raw or "").strip().upper()
    if venue in ALLOWED_EQUITY_VENUES:
        return venue
    return ""


def _valid_con_id(raw: object) -> int | None:
    if isinstance(raw, bool):
        return None
    if isinstance(raw, int):
        return raw if 0 < raw < 2**31 - 1 else None
    if isinstance(raw, str) and raw.strip().isdigit():
        val = int(raw.strip())
        return val if 0 < val < 2**31 - 1 else None
    return None


_BROKER_VENUE = {
    "XNYS": "NYSE",
    "XNAS": "NASDAQ",
    "ARCX": "ARCA",
    "NYSE": "NYSE",
    "NASDAQ": "NASDAQ",
    "ARCA": "ARCA",
}
_BROKER_MIC = {"NYSE": "XNYS", "NASDAQ": "XNAS", "ARCA": "ARCX"}


def broker_equity_routes(target_symbols, query):
    """Keep broker identifiers separate from market-data and past route identifiers."""
    requests = {}
    for raw in target_symbols:
        symbol, dot, venue = raw.partition(".")
        if (
            re.fullmatch(r"[A-Z][A-Z0-9-]{0,15}", symbol)
            and cash_candidate(symbol)
            and (not dot or venue in _BROKER_VENUE)
        ):
            requests[raw] = (symbol, venue)
    symbols = sorted({symbol for symbol, _ in requests.values()})
    if not symbols or len(symbols) > 32:
        return {}, {}
    contracts = query(symbols)
    check(isinstance(contracts, dict) and set(contracts) == set(symbols), "ib_contract")
    resolved, canonical = {}, {}
    for raw, (symbol, venue) in requests.items():
        rows = contracts[symbol]
        check(isinstance(rows, list) and len(rows) <= 32, "ib_contract")
        ids, venues = set(), set()
        for row in rows:
            check(
                isinstance(row, dict)
                and row.get("symbol") == symbol
                and row.get("asset") == "stk"
                and row.get("currency") == "USD"
                and row.get("venue") in _BROKER_MIC
                and type(row.get("con_id")) is int
                and _valid_con_id(row["con_id"]) is not None,
                "ib_contract",
            )
            if venue and _BROKER_VENUE[venue] != row["venue"]:
                continue
            ids.add(row["con_id"])
            venues.add(row["venue"])
        if len(ids) == 1 and len(venues) == 1:
            canonical[raw] = f"{symbol}.{venue or _BROKER_MIC[next(iter(venues))]}"
        elif len(ids) == 1:
            continue
        resolved[raw] = sorted(ids)
    return resolved, canonical


def resolve_equity_contract_catalog(
    root: Path,
    *,
    extra_data_dirs: tuple[Path, ...] = (),
    contract_provider=None,
    target_symbols: tuple[str, ...] = (),
) -> tuple[dict[str, list[int]], dict[str, str]]:
    """Auto-resolve unique USD cash stock/ETF conIds from verified host contract catalogs & provider hook.

    Strictly checks asset in (stock, etf), exchange in ALLOWED_EQUITY_VENUES, currency == USD,
    cash_candidate(ticker), and valid 32-bit conId. Reference indexes (VIX/SPX) and futures
    are NEVER returned as tradable equity contracts.
    """
    import time as _time

    now_ns = _time.time_ns()
    resolved: dict[str, set[int]] = {}
    canonical_sets: dict[str, set[str]] = {}
    catalog_venues: dict[str, set[str]] = {}

    def _record_contract(
        ticker_raw: object,
        venue_raw: object,
        asset_raw: object,
        currency_raw: object,
        con_id_raw: object,
    ) -> None:
        asset = str(asset_raw or "").strip().lower()
        currency = str(currency_raw or "").strip().upper()
        venue = _normalize_equity_venue(venue_raw)
        cid = _valid_con_id(con_id_raw)
        if asset not in _EQUITY_ASSETS or currency != "USD" or not venue or cid is None:
            return
        sym_text = str(ticker_raw or "").strip().upper()
        if not sym_text:
            return
        base_ticker = sym_text.partition(".")[0] if "." in sym_text else sym_text
        if not re.fullmatch(r"[A-Z][A-Z0-9-]{0,15}", base_ticker) or not cash_candidate(
            base_ticker
        ):
            return
        qualified = f"{base_ticker}.{venue}"
        resolved.setdefault(qualified, set()).add(cid)
        resolved.setdefault(base_ticker, set()).add(cid)
        canonical_sets.setdefault(qualified, set()).add(qualified)
        canonical_sets.setdefault(base_ticker, set()).add(qualified)

    # 1. Verified Finance ContractCatalog SQLite (contracts.sqlite)
    candidate_dbs: list[Path] = []
    for base_dir in (root / "data", *extra_data_dirs):
        db_path = base_dir / "market-radar/contracts.sqlite"
        if db_path.is_file():
            candidate_dbs.append(db_path)
    seen_dbs: set[Path] = set()
    for db_path in candidate_dbs:
        real = db_path.resolve()
        if real in seen_dbs:
            continue
        seen_dbs.add(real)
        try:
            with closing(sqlite3.connect(db_path.as_uri() + "?mode=ro", uri=True, timeout=1)) as db:
                has_specs = db.execute(
                    "SELECT 1 FROM sqlite_master WHERE type='table' AND name='contract_specs'"
                ).fetchone()
                if not has_specs:
                    continue
                rows = db.execute(
                    """WITH visible AS (
                           SELECT *, row_number() OVER (
                               PARTITION BY identity ORDER BY effective DESC, revision DESC
                           ) AS rnk
                           FROM contract_specs
                           WHERE source='ibkr' AND asset IN ('stock','etf')
                             AND effective<=? AND available<=?
                       )
                       SELECT source_id, asset, body FROM visible
                       WHERE rnk=1 AND until_ns>?""",
                    (now_ns, now_ns, now_ns),
                ).fetchall()
                for source_id, asset, body in rows:
                    try:
                        spec = json.loads(body.decode("utf-8") if isinstance(body, bytes) else body)
                    except (UnicodeDecodeError, ValueError):
                        continue
                    if not isinstance(spec, dict):
                        continue
                    venue = (
                        spec.get("venue") or spec.get("primary_exchange") or spec.get("exchange")
                    )
                    currency = spec.get("currency")
                    names = {
                        spec.get("name"),
                        spec.get("root"),
                        spec.get("original"),
                        *(spec.get("aliases") or ()),
                    }
                    for nm in names:
                        if isinstance(nm, str) and nm.strip():
                            _record_contract(nm, venue, asset, currency, source_id)
        except (OSError, sqlite3.Error, ValueError):
            continue

    # 2. Verified reference contract JSON caches written by Finance/collector
    for cache_path in (
        root / "data/market-radar/ibkr-contracts.json",
        root / "run/production/ibkr-contracts.json",
        *(d / "market-radar/ibkr-contracts.json" for d in extra_data_dirs),
    ):
        if not cache_path.is_file():
            continue
        try:
            doc = json.loads(cache_path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            continue
        items = (
            doc
            if isinstance(doc, list)
            else (doc.get("contracts") if isinstance(doc, dict) else [])
        )
        if not isinstance(items, list):
            continue
        for item in items:
            if not isinstance(item, dict):
                continue
            _record_contract(
                item.get("symbol") or item.get("name"),
                item.get("venue") or item.get("primary_exchange") or item.get("exchange"),
                item.get("asset") or item.get("sec_type"),
                item.get("currency"),
                item.get("con_id") or item.get("source_id"),
            )

    # 3. UnifiedEquityCatalog active primary venues (for canonicalizing bare tickers)
    cat_db = root / "data/universe/catalog-v1.sqlite"
    if cat_db.is_file():
        try:
            with closing(sqlite3.connect(cat_db.as_uri() + "?mode=ro", uri=True, timeout=1)) as db:
                for sym, venue in db.execute(
                    "SELECT symbol, venue FROM securities WHERE status='active'"
                ):
                    norm_v = _normalize_equity_venue(venue)
                    if norm_v:
                        catalog_venues.setdefault(str(sym).strip().upper(), set()).add(norm_v)
        except (OSError, sqlite3.Error, ValueError):
            pass

    # 4. Live/Finance contract provider callback hook for unresolved target symbols
    if callable(contract_provider):
        for raw_sym in dict.fromkeys(s.strip().upper() for s in target_symbols if s and s.strip()):
            if raw_sym in resolved:
                continue
            try:
                provided = contract_provider(raw_sym)
            except Exception:
                continue
            if not isinstance(provided, (list, tuple)):
                continue
            for item in provided:
                if not isinstance(item, dict):
                    continue
                sym_val = item.get("symbol") or item.get("name") or raw_sym
                venue_val = (
                    item.get("venue")
                    or item.get("primary_exchange")
                    or item.get("exchange")
                    or (raw_sym.partition(".")[2] if "." in raw_sym else "")
                )
                if not venue_val:
                    base_sym = str(sym_val).strip().upper().partition(".")[0]
                    known_v = catalog_venues.get(base_sym, set())
                    if len(known_v) == 1:
                        venue_val = next(iter(known_v))
                _record_contract(
                    sym_val,
                    venue_val,
                    item.get("asset") or item.get("sec_type"),
                    item.get("currency"),
                    item.get("con_id") or item.get("source_id"),
                )

    out_ids = {k: sorted(v) for k, v in resolved.items()}
    out_canonical: dict[str, str] = {}
    for sym, cands in canonical_sets.items():
        if len(cands) == 1 and len(out_ids.get(sym, [])) == 1:
            out_canonical[sym] = next(iter(cands))
    return out_ids, out_canonical
