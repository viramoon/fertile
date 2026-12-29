"""Private market configuration and evidence queries. No provider I/O on a lookup."""

from contextlib import closing
from datetime import date, datetime
from hashlib import sha256
import json
import os
import re
import sqlite3
import time
from zoneinfo import ZoneInfo

from host_config import Refused, check, read

DEFAULTS = dict(
    databento=False,
    databento_license="private-equities",
    eq_archive=False,
    eq_mini=False,
    eq_summary=False,
    eq_daily=False,
    eq_live=False,
    eq_l1=False,
    eq_unmetered=False,
    eq_start="",
    eq_definitions="",
    eq_cross_device=False,
    eq_hosted_colab=False,
    references_only=False,
)
PRODUCTS = {
    "mini": ("equs.mini", "bars.1m", "2023-03-01"),
    "summary": ("equs.summary", "bars.1m", "2018-01-01"),
    "daily": ("equs.summary", "bars.1d", "2018-01-01"),
}
HEADER = "symbol,venue,asset,since,until,available_ns,version"
SYMBOL = re.compile(r"(?=.{1,24}\Z)[A-Z][A-Z0-9-]*(?:\.[A-Z0-9][A-Z0-9-]*)*")
NY = ZoneInfo("America/New_York")


def day(value):
    try:
        check(isinstance(value, str), "market_range")
        result = date.fromisoformat(value)
        check(result.isoformat() == value, "market_range")
        return result
    except (ValueError, TypeError):
        raise Refused("market_range") from None


def definitions(text):
    check(isinstance(text, str) and len(text) <= 32768, "market_range")
    result = []
    seen = set()
    for line in text.splitlines():
        if not line.strip() or (line == HEADER and not result):
            continue
        fields = line.split(",")
        check(len(fields) == 7, "market_range")
        symbol, venue, asset, since, until, stamp, version = fields
        check(
            SYMBOL.fullmatch(symbol)
            and not re.fullmatch(r"D?U[0-9]+", symbol)
            and symbol not in ("SPX", "XSP", "NDX", "RUT", "VIX", "VVIX", "INDU")
            and not re.fullmatch(r"(?:TICK|TRIN|AD|VOL)-(?:NYSE|NASD)", symbol)
            and not re.fullmatch(r"(?:VX|VXM|ES|NQ|RTY|SOFR|YM|ZN|ZB|GC|CL)-.*", symbol)
            and re.fullmatch("[A-Z][A-Z0-9]{0,15}", venue)
            and asset in ("stock", "etf")
            and day(since) <= (day(until) if until else date.max)
            and re.fullmatch("[0-9]{1,19}", stamp)
            and 0 < int(stamp) <= time.time_ns()
            and re.fullmatch("[A-Za-z0-9][A-Za-z0-9_.@-]{0,159}", version)
            and (symbol, since, int(stamp)) not in seen,
            "market_range",
        )
        seen.add((symbol, since, int(stamp)))
        result.append(fields)
    return result


def selected(cfg):
    return [name for name in PRODUCTS if cfg["eq_" + name]]


def validate(cfg):
    check(re.fullmatch("[a-z0-9][a-z0-9_.-]{0,63}", cfg["databento_license"]), "license")
    rows = definitions(cfg["eq_definitions"])
    check(not cfg["eq_l1"] or cfg["eq_live"], "license")
    check(not cfg["eq_live"] or cfg["eq_mini"], "license")
    check(not cfg["eq_hosted_colab"] or cfg["eq_cross_device"], "license")
    check(not cfg["eq_cross_device"] or cfg["databento"], "license")
    if cfg["databento"]:
        check(cfg["eq_archive"] and selected(cfg), "market_grant")
        check(rows, "market_range")
        if cfg["eq_start"] or cfg["eq_summary"] or cfg["eq_daily"] or not cfg["eq_live"]:
            check(cfg["eq_unmetered"] and cfg["eq_start"], "market_grant")
            first = day(cfg["eq_start"])
            check(
                min(day(PRODUCTS[a][2]) for a in selected(cfg)) <= first <= datetime.now(NY).date(),
                "market_range",
            )


def market_day():
    return datetime.now(NY).date()


def visible_definitions(rows, as_of_ns=None):
    """Resolve each listing's revision before testing the requested date or venue."""
    cutoff = time.time_ns() if as_of_ns is None else as_of_ns
    latest = {}
    for row in rows:
        key = row[0], row[3]
        if int(row[5]) <= cutoff and (key not in latest or int(row[5]) > int(latest[key][5])):
            latest[key] = row
    return list(latest.values())


def live_symbols(rows):
    today = str(market_day())
    return sorted(
        {r[0] for r in visible_definitions(rows) if r[3] <= today and (not r[4] or today <= r[4])}
    )


def series(cfg, alias):
    product, channel, _ = PRODUCTS[alias]
    return dict(
        source="databento",
        product=product,
        channel=channel,
        license=cfg["databento_license"],
        version="v1",
        basis="raw_unadjusted",
    )


def feed_id(cfg, alias):
    e = series(cfg, alias)
    parts = [
        "xnys-history-v1",
        *(e[k] for k in ("source", "product", "channel", "license", "version", "basis")),
    ]
    return sha256(json.dumps(parts, separators=(",", ":")).encode()).hexdigest()


def materialize(cfg, private, key, save):
    settings = private / "equities.json"
    roster = private / "definitions.csv"
    if not cfg["databento"]:
        settings.unlink(missing_ok=True)
        roster.unlink(missing_ok=True)
        return
    rows = definitions(cfg["eq_definitions"])
    save(roster, (HEADER + "\n" + "".join(",".join(row) + "\n" for row in rows)).encode())
    data: dict = dict(
        version=1,
        history=str(private / "history.json"),
        definitions=str(roster),
        series=selected(cfg),
        credential=str(key),
    )
    if cfg["eq_live"] and live_symbols(rows):
        data["live"] = dict(
            series="mini",
            symbols=live_symbols(rows),
            schemas=["ohlcv-1m", "mbp-1"] if cfg["eq_l1"] else ["ohlcv-1m"],
        )
    if cfg["eq_start"]:
        data["unmetered_only"] = True
        data["history_start"] = {a: max(cfg["eq_start"], PRODUCTS[a][2]) for a in selected(cfg)}
    save(settings, json.dumps(data, sort_keys=True).encode())


def supported(release):
    module = release / "finance/python/fertile_finance/data_layer/databento.py"
    return module.is_file() and not module.is_symlink()


def schedule(owner, cfg, private):
    if not cfg["databento"] or not owner.config.databento.exists():
        return "unconfigured"
    if not supported(owner.release):
        return "version"
    try:
        read(owner.config.databento, 4096)
        if (
            cfg["eq_live"]
            and not live_symbols(definitions(cfg["eq_definitions"]))
            and not cfg["eq_start"]
        ):
            return "scope_changed"
        # Finance history uses all prior approved definitions. Never reuse a
        # broader roster silently after the holder narrows or changes scope.
        if cfg["eq_start"] and (owner.ledger / "databento-v1.sqlite").is_file():
            from production_status import _connect_readonly

            allowed = {
                (r[0], r[1], r[2], r[3], r[4] or "9999-12-31", int(r[5]), r[6])
                for r in definitions(cfg["eq_definitions"])
            }
            with closing(_connect_readonly(owner.ledger / "databento-v1.sqlite")) as db:
                if any(
                    tuple(record) not in allowed
                    for record in db.execute(
                        "SELECT symbol,venue,asset,since,until_day,available,version FROM definitions"
                    )
                ):
                    return "scope_changed"
        env = {
            key: owner.env[key]
            for key in (
                "HOME",
                "PATH",
                "LANG",
                "FINANCE_PYTHON",
                "LD_LIBRARY_PATH",
                "FINANCE_SOURCE_OBSERVATIONS",
            )
            if key in owner.env
        }
        if owner.unified:
            env["FINANCE_BACKFILL_HEALTH"] = str(owner.backfill.path)
        return owner.job(
            "equities",
            [
                owner.bin / "finance-ingest",
                "--data-root",
                owner.data,
                "databento",
                "--config",
                private / "equities.json",
                "--follow",
                "--parent-pid",
                str(os.getpid()),
            ],
            env=env,
        )
    except (OSError, ValueError, sqlite3.Error):
        return "attention"


def evidence(ledger, cfg, kind, symbol, start, end):
    """A day containing rows is evidence of receipt, never proof of full range coverage."""
    from production_status import _connect_readonly
    from production_references import settlement, sparse_fields

    if kind in PRODUCTS:
        path = ledger / "databento-v1.sqlite"
        query = "SELECT day,actual,expected,archive FROM received WHERE feed=? AND symbol=? AND day BETWEEN ? AND ? ORDER BY day DESC"
        args = (feed_id(cfg, kind), symbol, start, end)
    elif kind == "chain":
        path = ledger / "option-days-v1.sqlite"
        query = "SELECT day,chain_count,chain_ns,NULL FROM snapshots WHERE root=? AND day BETWEEN ? AND ? ORDER BY day DESC"
        args = (symbol, start, end)
    else:
        path = ledger / "minutes-v1.sqlite"
        query = None
        args = (symbol, start, end)
    if not path.exists():
        return "no_ledger", None
    try:
        with closing(_connect_readonly(path)) as db:
            if query is None:
                query = f"""SELECT day,actual,expected,cause,{sparse_fields(db)} FROM jobs
                    WHERE source='ibkr' AND symbol=? AND day BETWEEN ? AND ? ORDER BY day DESC"""
            rows = db.execute(query, args).fetchall()
    except (OSError, sqlite3.Error, ValueError):
        return "unknown", None
    latest = next((row[0] for row in rows if row[1]), None)
    if kind not in PRODUCTS and any(
        r[3] in ("not_entitled", "NotEntitled", "denied", "permission") for r in rows
    ):
        return "not_entitled", latest
    if kind == "reference":
        partial = False
        remaining = []
        for row in rows:
            status = settlement(symbol, *row[4:])
            if status == "settled_sparse":
                partial = True
            elif status != "no_trade":
                if row[3] == "no_trade_confirmed" and row[1] != 0:
                    return "unknown", latest
                remaining.append(row)
        if remaining and any(row[1] != row[2] for row in remaining):
            return "missing", latest
        if partial:
            return "settled_sparse", latest
        if rows and not remaining:
            return ("no_trade" if start == end else "quiet_days"), None
        rows = remaining
    if kind == "chain":
        complete = all(r[1] and r[2] for r in rows)
    else:
        complete = all(r[1] == r[2] for r in rows)
    if not rows or not complete or not latest:
        return "missing", latest
    return "observed", latest


def availability(owner, symbol, start, end, asset, use):
    check(
        isinstance(symbol, str)
        and (SYMBOL.fullmatch(symbol) or re.fullmatch(r"6E-[0-9]{8}", symbol))
        and not re.fullmatch("D?U[0-9]+", symbol),
        "market_range",
    )
    check(
        asset in ("equity", "reference", "option")
        and use in ("history", "live", "snapshot", "replay"),
        "market_range",
    )
    check(0 <= (day(end) - day(start)).days <= 366, "market_range")
    from production_policy import current

    cfg = current(owner.config)
    today = str(market_day())
    states = getattr(owner, "source_states", {})
    rows = visible_definitions(definitions(cfg["eq_definitions"]))
    items = []

    def assess(key, kind, label, source, credential, permitted, in_scope, usable=True):
        state = states.get(key, "unknown")
        last = None
        if not usable:
            reason = "unsupported"
        elif not getattr(owner.config, key).exists():
            reason = "unconfigured"
        elif not permitted:
            reason = "not_entitled"
        elif not in_scope:
            reason = "outside_scope"
        elif state == "version":
            reason = "version"
        elif state == "scope_changed":
            reason = "scope_changed"
        elif kind in ("summary", "daily") and end >= today:
            reason = "unpublished"
        elif use == "live" and state != "running":
            reason = "unknown" if state == "unknown" else "offline"
        else:
            reason, last = evidence(owner.ledger, cfg, kind, symbol, start, end)
            if reason in ("no_ledger", "missing") and state != "running":
                reason = "offline"
            elif use == "snapshot" and reason == "observed":
                reason = snapshot_evidence(owner, cfg, kind, symbol, start, end)
            elif use == "live" and reason == "observed":
                reason = "observed_only"
        items.append(
            dict(
                kind=label,
                source=source,
                credential=credential,
                reason=reason,
                state=state,
                latest=last,
            )
        )

    if asset == "equity":
        for alias in PRODUCTS:
            mini = alias == "mini"
            permitted = cfg["databento"] and cfg["eq_" + alias]
            if use == "snapshot":
                permitted = permitted and cfg["eq_cross_device"] and cfg["research_snapshot"]
            if use == "live":
                permitted = permitted and cfg["eq_live"]
            in_scope = any(
                r[0] == symbol and r[3] <= start and (not r[4] or r[4] >= end) for r in rows
            )
            if use == "history":
                in_scope = (
                    in_scope
                    and bool(cfg["eq_start"])
                    and start >= max(cfg["eq_start"], PRODUCTS[alias][2])
                )
            assess(
                "databento",
                alias,
                {"mini": "盘中分钟线", "summary": "综合量分钟线", "daily": "综合量日线"}[alias],
                "Databento " + PRODUCTS[alias][0].upper(),
                "Databento API Key",
                permitted,
                in_scope,
                (use != "live" or mini) and (use != "snapshot" or alias != "daily"),
            )
    if asset in ("equity", "option"):
        assess(
            "theta",
            "chain",
            "关联期权链",
            "ThetaData Options Pro",
            "ThetaData API Key",
            cfg["theta"] == "pro"
            and (use != "snapshot" or (cfg["theta_cross_device"] and cfg["research_snapshot"])),
            True,
            use != "snapshot",
        )
    if asset == "reference":
        names = set(cfg["indexes"]) | set(cfg.get("ib_futures", []))
        if cfg["vx"] and (owner.run / "vx.json").is_file():
            from host_config import decode

            names.update(decode(read(owner.run / "vx.json")))
        if use == "live" and re.search("-[0-9]{8}$", symbol):
            if symbol[-8:] <= today.replace("-", ""):
                names.discard(symbol)
        assess(
            "ib",
            "reference",
            "参考合约",
            "IBKR L1",
            "IBKR 只读网关",
            cfg["ib"]
            and (use != "snapshot" or (cfg["research_snapshot"] and cfg["ib_cross_device"])),
            symbol in names,
            use != "snapshot"
            and not (use != "live" and symbol.startswith(("AD-", "VOL-", "TICK-", "TRIN-"))),
        )
    return items


def publication_stamp(state, marker):
    return state / ("equity-" + sha256(marker.encode()).hexdigest() + ".json")


def snapshot_evidence(owner, cfg, kind, symbol, start, end):
    from production_status import _connect_readonly
    from production_policy import cache_directory
    from host_config import decode

    try:
        state = cache_directory(owner.config, cfg) / "research-snapshot"
        with closing(_connect_readonly(owner.ledger / "databento-v1.sqlite")) as db:
            markers = db.execute(
                """SELECT archive FROM received WHERE feed=? AND symbol=? AND day BETWEEN ? AND ?
                   AND actual=expected AND archive IS NOT NULL ORDER BY day DESC""",
                (feed_id(cfg, kind), symbol, start, end),
            ).fetchall()
        for (marker,) in markers:
            stamp = publication_stamp(state, marker)
            if stamp.is_file() and decode(read(stamp)).get("published_at"):
                return "published"
        return "unpublished"
    except (OSError, sqlite3.Error, ValueError):
        return "unknown"


def publish_minutes(private, ledger, state, policy, now, binding, publish):
    """Bound each pass. Read only current, approved EQUS minute partitions."""
    from importlib import import_module
    from production_status import _connect_readonly
    from host_config import decode, write

    path = ledger / "databento-v1.sqlite"
    if not path.is_file():
        return
    base = "fertile_finance.data_layer."
    source = import_module(base + "source_plan")
    archive = import_module(base + "ingest_archive")
    projection = import_module(base + "ingest_projection")
    history = import_module(base + "history_archive").History(private / "history.json")
    asset_kind = import_module("fertile_finance.core.market_protocol").AssetKind
    scope = visible_definitions(definitions(read(private / "definitions.csv").decode()), now)
    feeds = {}
    for alias, feed in (("mini", source.MINI), ("summary", source.SUMMARY)):
        if alias in history.series:
            entry = history.series[alias]
            check(
                entry.license == policy.license_id
                and entry.product == PRODUCTS[alias][0]
                and entry.channel == "bars.1m"
                and entry.source == "databento",
                "license",
            )
            feeds[entry.identity] = (alias, feed)
    if not feeds:
        return
    cursor = state / "equity-cursor.json"
    after = decode(read(cursor))["after"] if cursor.exists() else ["", "", ""]
    with closing(_connect_readonly(path)) as db:
        batch = db.execute(
            """SELECT feed, day, symbol, venue, asset, archive, bound_ns FROM received
               WHERE (feed,day,symbol) > (?,?,?) AND archive IS NOT NULL AND expected=actual
               ORDER BY feed,day,symbol LIMIT 64""",
            after,
        ).fetchall()
    if not batch:
        write(cursor, b'{"after":["","",""]}')
        return
    count = 0
    journal = private / "data-only-journal"
    owner = reserved = None
    if os.path.lexists(journal):
        owner = import_module("fertile_finance.runtime.research.storage").Local(
            journal, create=False
        )
        reserved = import_module("fertile_finance.runtime.research.market_quality").reserved
    for identity, session, symbol, venue, asset, marker, received in batch:
        after = [identity, session, symbol]
        if identity not in feeds or not any(
            r[:3] == [symbol, venue, asset] and r[3] <= session and (not r[4] or session <= r[4])
            for r in scope
        ):
            continue
        if reserved is not None and reserved(owner, identity, session, symbol, received):
            # A preassigned development partition must never enter ordinary holdout,
            # including after the operator turns data_only off.
            continue
        stamp = publication_stamp(state, marker)
        if stamp.exists() and decode(read(stamp)).get("binding") == binding:
            continue
        alias, feed = feeds[identity]
        key = symbol + "." + venue
        when = day(session)
        (part,) = history.window(alias, key, when, when)
        gap = state / ("retry-" + stamp.name)
        try:
            history.verify_copies(part, marker)
            with history.lease(part, as_of=now):
                pass
        except (ValueError, FileNotFoundError) as exc:
            # Retry on the next cursor cycle. Never turn a failed check into a receipt.
            # Permission, publisher and shared storage failures still abort the pass.
            write(
                gap,
                json.dumps(
                    dict(
                        partition=after, binding=binding, checked_ns=now, reason=type(exc).__name__
                    )
                ).encode(),
            )
            continue
        access = [source.Access(feed, policy, True)]
        request = source.Request(
            key, asset_kind(asset), when, when, now, feed=feed, basis="raw_unadjusted"
        )
        plan = archive.plan_minutes(ledger, history, request, access=access, checked_ns=now)
        ((item, records),) = projection.project_minutes(ledger, history, plan, access)
        check(item.receipt == marker, "snapshot")
        publish(
            "databento",
            "dataset_bars",
            f"feeds/databento/{item.job_key[:32]}/{item.job_key[32:]}",
            records,
            stamp=stamp,
            binding=binding,
            dependencies=(item.ref,),
            topics=("minute_history", item.series.basis),
            frequency="1m",
        )
        gap.unlink(missing_ok=True)
        count += 1
        if count == 16:
            break
    else:
        if len(batch) < 64:
            after = ["", "", ""]
    write(cursor, json.dumps({"after": after}).encode())
