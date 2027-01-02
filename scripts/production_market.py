"""Private market configuration and evidence queries. No provider I/O on a lookup."""

from contextlib import closing
from datetime import date, datetime
from hashlib import sha256
from pathlib import Path
import json
import os
import re
import sqlite3
import time
from zoneinfo import ZoneInfo

from host_config import Refused, check, read
from production_references import cash_candidate

DEFAULTS = dict(
    databento=False,
    databento_license="private-equities",
    eq_archive=False,
    eq_mini=False,
    eq_summary=False,  # retired, never grant a replacement product
    eq_mini_live_only=False,
    eq_daily=False,
    eq_live=False,
    eq_l1=False,
    eq_unmetered=False,
    eq_start="",
    eq_definitions="",
    eq_official=False,
    eq_cross_device=False,
    eq_hosted_colab=False,
    references_only=False,
)
PRODUCTS = {
    "mini": ("equs.mini", "bars.1m", "2023-03-28"),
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


def definitions(text, *, verified=False):
    check(
        isinstance(text, str) and len(text) <= (64 * 1024 * 1024 if verified else 32768),
        "market_range",
    )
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
            and cash_candidate(symbol)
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


def history_starts(cfg):
    """Historical grants are narrower than the set of locally archived feeds."""
    if not cfg["eq_start"]:
        return {}
    return {
        alias: max(cfg["eq_start"], PRODUCTS[alias][2])
        for alias in selected(cfg)
        if alias != "mini" or not cfg.get("eq_mini_live_only")
    }


def validate(cfg):
    check(
        not cfg["eq_summary"],
        "market_grant",
        field="eq_daily",
        label="允许 SUMMARY 日线",
        reason="旧版 EQUS.SUMMARY 标志已停用。",
        suggestion="请使用新版「允许 SUMMARY 日线」选项。",
    )
    check(
        not cfg["eq_mini_live_only"] or cfg["eq_live"],
        "market_grant",
        field="eq_mini_live_only",
        label="MINI 只积累实时分钟，不回补历史",
        reason="仅积累实时分钟需要先开启「订阅 MINI 实时分钟线」。",
        suggestion="请勾选「订阅 MINI 实时分钟线」，或取消勾选此项。",
    )
    check(
        re.fullmatch("[a-z0-9][a-z0-9_.-]{0,63}", cfg["databento_license"]),
        "license",
        field="databento_license",
        label="Databento 许可标识",
        reason="许可标识格式无效，仅允许小写字母、数字及 . _ -。",
        suggestion="请核对并填写有效的 Databento 许可标识。",
    )
    try:
        rows = definitions(cfg["eq_definitions"])
    except Refused as exc:
        if not exc.details:
            raise Refused(
                str(exc),
                details=[
                    dict(
                        field="eq_definitions",
                        label="手填名录 CSV",
                        reason="名录 CSV 格式、标的、市场、资产类型、起止日期、可用时间或版本字段无效。",
                        suggestion="请按 symbol,venue,asset,since,until,available_ns,version 逐行核对。",
                    )
                ],
            ) from None
        raise
    check(
        not cfg["eq_l1"] or cfg["eq_live"],
        "license",
        field="eq_l1",
        label="另行授权 MINI 实时一档 mbp-1",
        reason="启用实时一档前须先勾选「订阅 MINI 实时分钟线」。",
        suggestion="请勾选「订阅 MINI 实时分钟线」，或取消勾选实时一档。",
    )
    check(
        not cfg["eq_live"] or cfg["eq_mini"],
        "license",
        field="eq_live",
        label="订阅 MINI 实时分钟线",
        reason="订阅实时分钟前须先勾选「允许 MINI 分钟线」。",
        suggestion="请勾选「允许 MINI 分钟线」，或取消勾选实时订阅。",
    )
    check(
        not cfg["eq_hosted_colab"] or cfg["eq_cross_device"],
        "license",
        field="eq_hosted_colab",
        label="Databento 另行允许托管计算",
        reason="允许托管计算前须先勾选「另行允许跨机发布已核验的分钟研究快照」。",
        suggestion="请先勾选跨机发布，或取消勾选托管计算。",
    )
    if cfg["databento"]:
        check(
            cfg["eq_archive"],
            "market_grant",
            field="eq_archive",
            label="允许本机记录、显示、非展示计算及个人 Drive 双副本加密归档",
            reason="启用 Databento 时必须勾选个人双副本归档许可。",
            suggestion="请勾选此归档许可，或先停用 Databento。",
        )
        check(
            selected(cfg),
            "market_grant",
            field="eq_mini",
            label="允许 MINI 分钟线 / 允许 SUMMARY 日线",
            reason="启用 Databento 时至少须勾选 MINI 分钟线或 SUMMARY 日线之一。",
            suggestion="请至少勾选一种 Databento 产品，或停用 Databento。",
        )
        check(
            rows or cfg.get("eq_official"),
            "market_range",
            field="eq_definitions",
            label="手填名录 CSV / 官方时点名录",
            reason="启用 Databento 时须提供有效手填名录或勾选官方时点名录。",
            suggestion="请填写手填名录 CSV 或勾选「使用经过授权的官方时点名录」。",
        )
        if cfg["eq_start"] or cfg["eq_daily"] or not cfg["eq_live"]:
            check(
                cfg["eq_unmetered"],
                "market_grant",
                field="eq_unmetered",
                label="已核对历史授权、免计量范围与费用限制",
                reason="启用历史回补或 SUMMARY 日线时必须确认免计量历史授权。",
                suggestion="请核对并勾选免计量授权，或改为仅实时分钟并留空历史起点。",
            )
            check(
                cfg["eq_start"],
                "market_grant",
                field="eq_start",
                label="历史起点",
                reason="启用历史回补或 SUMMARY 日线时必须填写历史起点日期。",
                suggestion="请填写有效历史起点日期（YYYY-MM-DD）。",
            )
            try:
                first = day(cfg["eq_start"])
            except Refused:
                raise Refused(
                    "market_range",
                    details=[
                        dict(
                            field="eq_start",
                            label="历史起点",
                            reason="历史起点日期格式无效。",
                            suggestion="请使用 YYYY-MM-DD 格式填写历史起点。",
                        )
                    ],
                ) from None
            starts = history_starts(cfg)
            check(
                starts
                and min(day(PRODUCTS[a][2]) for a in starts) <= first <= datetime.now(NY).date(),
                "market_range",
                field="eq_start",
                label="历史起点",
                reason="历史起点超出所选产品的可用历史范围，或晚于当前美东日期。",
                suggestion="请调整历史起点至所选产品有效覆盖区间内。",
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
    if cfg.get("eq_official"):
        from production_listings import published

        try:
            roster, text, _ = published(private.parents[1], cfg)
            rows = definitions(text, verified=True)
        except (ValueError, KeyError, OSError):
            settings.unlink(missing_ok=True)
            return
    else:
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
    if starts := history_starts(cfg):
        data["unmetered_only"] = True
        data["history_start"] = starts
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
        if cfg.get("eq_official"):
            from production_listings import published
            from production_policy import save

            if not (
                owner.release / "finance/python/fertile_finance/data_layer/listing_directory.py"
            ).is_file():
                return "version"
            owner.job(
                "listing-directory",
                [
                    owner.env["FINANCE_PYTHON"],
                    "-I",
                    "-B",
                    owner.scripts / "production_listings.py",
                    owner.root,
                ],
                21600,
            )
            info = (owner.data / "universe/head.json").stat()
            grant = (owner.config.directory / "universe-policy.json").stat()
            signature = (info.st_ctime_ns, grant.st_ctime_ns)
            if (
                getattr(owner, "equity_signature", None) != signature
                or not (private / "equities.json").exists()
            ):
                _, text, head = published(owner.root, cfg)
                owner.stop("equities")
                materialize(cfg, private, owner.config.databento, save)
                owner.official_definitions = definitions(text, verified=True)
                owner.equity_signature = signature
            from production_listings import permission

            permission(owner.config, cfg)
            scope = owner.official_definitions
        else:
            scope = definitions(cfg["eq_definitions"])
        if cfg["eq_live"] and not live_symbols(scope) and not cfg["eq_start"]:
            return "scope_changed"
        # Finance history uses all prior approved definitions. Never reuse a
        # broader roster silently after the holder narrows or changes scope.
        if cfg["eq_start"] and (owner.ledger / "databento-v1.sqlite").is_file():
            from production_status import _connect_readonly

            allowed = {
                (r[0], r[1], r[2], r[3], r[4] or "9999-12-31", int(r[5]), r[6]) for r in scope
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


def _days(start, end):
    """Bind each calendar date so SQLite can use the entire (feed, day, symbol) key."""
    first, last = day(start).toordinal(), day(end).toordinal()
    check(0 <= last - first <= 366, "market_range")
    return tuple(date.fromordinal(n).isoformat() for n in range(first, last + 1))


def _equity_rows(db, feed, symbol, days, listing, allow_counts):
    columns = {r[1].lower() for r in db.execute("PRAGMA table_info(received)")}
    identity = {"venue", "asset", "definition"}
    extra = ",venue,asset,definition" if identity <= columns else ""
    rows = db.execute(
        f"""SELECT day,actual,expected,archive{extra} FROM received
            WHERE feed=? AND symbol=? AND day IN ({",".join("?" for _ in days)})
            ORDER BY day DESC""",
        (feed, symbol, *days),
    ).fetchall()
    if rows:
        check(listing is not None)
        if extra:
            check(all(row[4:] == listing for row in rows))
        else:
            # A partially populated identity must never take the count-only fallback.
            check(allow_counts and not columns & identity)
    return rows


def evidence(
    ledger,
    cfg,
    kind,
    symbol,
    start,
    end,
    *,
    contract_id=None,
    listing=None,
    allow_counts=False,
    snapshot=None,
):
    """A day containing rows is evidence of receipt, never proof of full range coverage."""
    from production_status import _connect_readonly
    from production_references import settlement, sparse_fields

    days = _days(start, end)
    if kind in PRODUCTS:
        path = ledger / "databento-v1.sqlite"
    elif kind == "chain":
        path = ledger / "option-days-v1.sqlite"
    else:
        path = ledger / "minutes-v1.sqlite"
    if not path.exists():
        return "no_ledger", None
    try:
        with closing(_connect_readonly(path)) as db:
            db.execute("BEGIN")
            if kind in PRODUCTS:
                rows = _equity_rows(db, feed_id(cfg, kind), symbol, days, listing, allow_counts)
            else:
                params = ",".join("?" for _ in days)
                if kind == "chain":
                    query = f"""SELECT day,chain_count,chain_ns,NULL FROM snapshots
                        WHERE root=? AND day IN ({params}) ORDER BY day DESC"""
                else:
                    # A second read could observe receipts from a different contract.
                    contract = "con_id" if contract_id is not None else "NULL"
                    query = f"""SELECT day,actual,expected,cause,{contract},{sparse_fields(db)}
                        FROM jobs WHERE source='ibkr' AND symbol=? AND day IN ({params})
                        ORDER BY day DESC"""
                rows = db.execute(query, (symbol, *days)).fetchall()
                if kind == "reference" and contract_id is not None:
                    check(type(contract_id) is int and 0 < contract_id < 2**31)
                    check(all(type(r[4]) is int and r[4] == contract_id for r in rows))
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
            status = settlement(symbol, *row[5:])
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
    if snapshot is not None and kind in PRODUCTS and listing is not None:
        return snapshot_evidence(
            snapshot, cfg, feed_id(cfg, kind), symbol, listing[0], rows
        ), latest
    return "observed", latest


def availability(owner, symbol, start, end, asset, use):
    check(
        isinstance(symbol, str)
        and (SYMBOL.fullmatch(symbol) or re.fullmatch(r"[0-9][A-Z0-9]{1,5}-[0-9]{8}", symbol))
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
    listing = None
    allow_counts = False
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
        elif kind == "daily" and end >= today:
            reason = "unpublished"
        elif use == "live" and state != "running":
            reason = "unknown" if state == "unknown" else "offline"
        elif use == "snapshot" and kind not in PRODUCTS:
            from production_contracts import receipt

            reason, last = receipt(owner, cfg, kind, symbol, start, end)
        elif kind == "reference" and isinstance(reference, str):
            reason = reference
        else:
            reason, last = evidence(
                owner.ledger,
                cfg,
                kind,
                symbol,
                start,
                end,
                contract_id=reference if kind == "reference" else None,
                listing=listing,
                allow_counts=allow_counts,
                snapshot=owner.config if use == "snapshot" else None,
            )
            if reason in ("no_ledger", "missing") and state != "running":
                reason = "offline"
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
        roster = (
            getattr(owner, "official_definitions", [])
            if cfg.get("eq_official")
            else definitions(cfg["eq_definitions"])
        )
        matches = [r for r in roster if r[0] == symbol]
        rows = [
            r for r in visible_definitions(matches) if r[3] <= end and (not r[4] or r[4] >= start)
        ]
        covered = any(r[3] <= start and (not r[4] or r[4] >= end) for r in rows)
        if covered and len(rows) == 1:
            row = rows[0]
            listing = (row[1], row[2], row[6])
            # Count-only ledgers cannot distinguish revisions with a different identity.
            allow_counts = all(
                (r[1], r[2], r[6]) == listing
                for r in matches
                if r[3] <= end and (not r[4] or r[4] >= start)
            )
        for alias in PRODUCTS:
            mini = alias == "mini"
            permitted = cfg["databento"] and cfg["eq_" + alias]
            if use == "snapshot":
                permitted = permitted and cfg["eq_cross_device"] and cfg["research_snapshot"]
            if use == "live":
                permitted = permitted and cfg["eq_live"]
            in_scope = covered
            if use == "history":
                starts = history_starts(cfg)
                in_scope = in_scope and alias in starts and start >= starts[alias]
            assess(
                "databento",
                alias,
                "盘中分钟线" if mini else "综合量日线",
                "Databento " + PRODUCTS[alias][0].upper(),
                "Databento API Key",
                permitted,
                in_scope,
                (use != "live" or mini) and (use != "snapshot" or alias != "daily"),
            )
    contract_snapshot = bool(
        getattr(owner, "intent", None)
        and (owner.config.directory / "contract-archive.json").is_file()
    )
    if asset in ("equity", "option") and use == "snapshot" and contract_snapshot:
        for dataset, label in (
            ("options_chain", "日链"),
            ("options_oi", "持仓量"),
            ("options_prints", "逐笔"),
            ("options_paired_quotes", "成交配对报价"),
            ("options_1m", "分钟"),
        ):
            assess(
                "theta",
                dataset,
                label,
                "ThetaData Options Pro",
                "ThetaData API Key",
                cfg["theta"] == "pro"
                and cfg["archive_theta"]
                and cfg["theta_cross_device"]
                and cfg["research_snapshot"],
                True,
            )
    elif asset in ("equity", "option"):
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
        from production_references import dated_record, managed_evidence

        reference = None
        if use == "snapshot" and contract_snapshot:
            names = {symbol}
        elif getattr(owner, "managed_references", False):
            names = {symbol}
            reference = managed_evidence(owner, symbol, use, start, end, time.time_ns())
        elif use == "live" and re.search("-[0-9]{8}$", symbol):
            if symbol[-8:] <= today.replace("-", ""):
                names.discard(symbol)
        assess(
            "ib",
            ("futures_1m" if dated_record(symbol) else "indexes_1m")
            if use == "snapshot"
            else "reference",
            "参考合约",
            "IBKR L1",
            "IBKR 只读网关",
            cfg["ib"]
            and (
                use != "snapshot"
                or (
                    cfg["references_only"]
                    and cfg["archive_ib"]
                    and cfg["research_snapshot"]
                    and cfg["ib_cross_device"]
                )
            ),
            symbol in names,
            (use != "snapshot" or contract_snapshot)
            and not (use != "live" and symbol.startswith(("AD-", "VOL-", "TICK-", "TRIN-"))),
        )
    return items


def publication_stamp(state, marker):
    return state / ("equity-" + sha256(marker.encode()).hexdigest() + ".json")


def publication_binding(source, cutoff, dev, holdout):
    from production_policy import encode

    return sha256(encode([source, cutoff, dev, holdout])).hexdigest()


def _current_binding(config, cfg):
    from host_config import decode

    private = config.directory / "production"
    spec = decode(read(private / "research-snapshot.json"))
    check(spec.get("schema") == "production-research-snapshot.v1")
    cutoff = decode(read(private / "research-cutoff.json"))["dev_cutoff_ns"]
    check(
        type(cutoff) is int
        and 0 < cutoff <= time.time_ns()
        and spec.get("dev_cutoff_ns", cutoff) == cutoff
    )
    source = spec["sources"]["databento"]
    check(
        source["license_id"] == cfg["databento_license"]
        and source["cross_device"] is True
        and source["hosted_colab"] is cfg["eq_hosted_colab"]
        and spec["dev_folder_id"] == cfg["research_dev"]
        and spec["holdout_folder_id"] == cfg["research_holdout"]
    )
    # Match Finance's target_identity() locally. A lookup never opens either target.
    if "local_dev_dir" in spec and "local_holdout_dir" in spec:
        dev = f"local:{spec['local_dev_dir']}"
        holdout = f"local:{spec['local_holdout_dir']}"
    else:
        dev = f"rclone:{spec['dev_remote']}:{spec['dev_folder_id']}"
        holdout = f"rclone:{spec['holdout_remote']}:{spec['holdout_folder_id']}"
    return publication_binding(source, cutoff, dev, holdout)


def snapshot_evidence(config, cfg, feed, symbol, venue, rows):
    from production_policy import cache_directory, encode
    from production_status import _parse_valid_rfc3339
    from host_config import decode

    try:
        state = cache_directory(config, cfg) / "research-snapshot"
        binding = None
        for row in rows:
            marker = row[3]
            if marker is None:
                continue
            # Partition.key includes the exact feed, venue-qualified instrument and session.
            key = sha256(encode([feed, symbol + "." + venue, row[0]])).hexdigest()
            check(isinstance(marker, str))
            partition, _, digest = marker.partition(":")
            check(partition == key and re.fullmatch("[0-9a-f]{64}", digest))
            stamp = publication_stamp(state, marker)
            if not stamp.is_file():
                continue
            proof = decode(read(stamp))
            if proof.get("published_at") is None:
                continue
            if binding is None:
                binding = _current_binding(config, cfg)
            if proof.get("binding") == binding and _parse_valid_rfc3339(
                proof["published_at"], time.time()
            ):
                return "published"
        return "unpublished"
    except (OSError, ValueError, KeyError, TypeError):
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
    data = (
        decode(read(private / "equities.json", 1024 * 1024))
        if (private / "equities.json").is_file()
        else {}
    )
    roster = Path(data.get("definitions", private / "definitions.csv"))
    scope = visible_definitions(
        definitions(read(roster, 64 * 1024 * 1024).decode(), verified=True), now
    )
    if "mini" not in history.series:
        return
    entry = history.series["mini"]
    check(
        entry.license == policy.license_id
        and entry.product == PRODUCTS["mini"][0]
        and entry.channel == "bars.1m"
        and entry.source == "databento",
        "license",
    )
    feed = source.MINI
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
        if identity != entry.identity or not any(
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
        key = symbol + "." + venue
        when = day(session)
        (part,) = history.window("mini", key, when, when)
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
