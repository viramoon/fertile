"""Local, read-only Paper deployment probes. Never import the broker SDK."""

from contextlib import contextmanager, closing
from datetime import datetime, timezone
import hashlib
import json
import os
from pathlib import Path
import re
import sqlite3
import time
from urllib.parse import urlsplit
from zoneinfo import ZoneInfo

from runtime_root import market_data, read_settings
from ibkr_config import AUTO_RESTART_TIME, gateway_settings

NY = ZoneInfo("America/New_York")
NS = 1_000_000_000
OPEN = 570
IDLE_GRACE = 180
BACKFILL_CAP = 5400
DEFAULTS = {
    "paper_trial": False,
    "paper_input": "minute",
    "paper_theta": True,
    "paper_scanners": "auto",
    "paper_min_live_pct": 80,
    "paper_min_daily_pct": 50,
    "paper_min_ready_pct": 50,
    "paper_probe_max_age_seconds": 420,
}
# Only fixed diagnostics can reach the alert journal or webhook.
PROBES = ("decision", "executor", "account", "pending", "binding")
RADAR = ("radar", "lines", "factors", "scanners", "theta", "input")
ERRORS = (
    OSError,
    ArithmeticError,
    ValueError,
    TypeError,
    KeyError,
    AttributeError,
    IndexError,
    sqlite3.Error,
    RuntimeError,
)


def validate(conf):
    if any(type(conf[k]) is not bool for k in ("paper_trial", "paper_theta")) or conf[
        "paper_input"
    ] not in ("minute", "session"):
        raise ValueError("invalid paper trial options")
    for key, low, high in (
        ("paper_scanners", 0, 10),
        ("paper_min_live_pct", 1, 100),
        ("paper_min_daily_pct", 1, 100),
        ("paper_min_ready_pct", 1, 100),
        ("paper_probe_max_age_seconds", 90, 3900),
    ):
        if key == "paper_scanners" and conf[key] == "auto":
            continue
        if type(conf[key]) is not int or not low <= conf[key] <= high:
            raise ValueError("invalid paper trial threshold")
    if conf["paper_trial"] and conf["interval_seconds"] > 60:
        raise ValueError("Paper trials require health samples at most 60 seconds apart")


def location(root):
    settings = read_settings(root / "config/runtime.env")
    settings.update(
        {
            k: os.environ[k]
            for k in ("FERTILE_DATA_ROOT", "FERTILE_MARKET_SOURCE", "FERTILE_PROFILE")
            if k in os.environ
        }
    )
    source, data = market_data(root, settings)
    profile = settings.get("FERTILE_PROFILE", "cloudbox")
    if source != "ib" or profile not in ("cloudbox", "stable") or data.resolve(strict=True) != data:
        raise ValueError("invalid Paper runtime")
    return data, profile


def check(ok, good, bad, **values):
    return {"state": "ok" if ok else "failed", "detail": good if ok else bad, **values}


def skipped(why):
    return {"state": "skipped", "detail": why}


def storage_check(root):
    # A feed grant cannot exclude catalog or decisions from a separate
    # whole-instance backup. Check persisted settings as well as overrides.
    try:
        private_drive = any(
            v.get("FERTILE_BACKUP_REMOTE")
            for v in (
                os.environ,
                read_settings(root / "config/backup.conf"),
                read_settings(root / "config/runtime.env"),
            )
        )
        return check(
            not private_drive, "no configured Drive target", "private Drive target configured"
        )
    except ERRORS:
        return check(False, "", "backup scope unavailable")


# Never forward a provider message, ticker, user-defined exception or account.
HALTS = {
    "connection": (
        "网关连接或客户端冲突",
        "gateway_timeout gateway_unavailable disconnected client_id_in_use client_id_conflict",
    ),
    "identity": (
        "账户或模拟环境不符",
        "account_mismatch paper_account_required paper_endpoint_required",
    ),
    "contract": (
        "合约、最小变动或时段",
        "ambiguous_contract contract_mismatch invalid_contract invalid_increment missing_market_rule session_changed unknown_session unknown_timezone outside_regular_session",
    ),
    "permissions": ("行情权限或延时报价", "quote_permission non_realtime_quote"),
    "quotes": (
        "报价过期、变动或无效",
        "empty_quote invalid_quote invalid_snapshot stale_quote quote_changed wrong_quote_source",
    ),
    "signal": (
        "信号过期或决策不可用",
        "stale_signal signal_unavailable inactive_decision live_minute_required superseded no_checkpoint",
    ),
    "strategy": (
        "计划、目标或断点不一致",
        "checkpoint_regressed inconsistent_minute invalid_paper_strategy minute_policy_required strategy_not_verified inconsistent_bundle_frame inconsistent_target_count inconsistent_target_time plan_changed target_changed unapproved_target route_mismatch",
    ),
    "risk": (
        "价格、金额或仓位限制",
        "order_limit position_limit price_deviation unsupported_precision unsupported_quantity unsupported_position",
    ),
    "position": ("持仓变化或存在未结订单", "invalid_position open_orders position_changed"),
    "rejected": ("券商拒单或订单号冲突", "order_rejected duplicate_order_id invalid_order_id"),
    "fill": ("部分成交、撤销或减仓未完成", "incomplete_fill incomplete_reduction"),
    "uncertain": (
        "订单回报不明或冲突",
        "inconsistent_fill inconsistent_ledger ledger_clock invalid_open_order order_unconfirmed order_mismatch unknown_fill",
    ),
    "other": ("其他拦截，需在本机核对", ""),
}
_HALT_LOOKUP = {code: category for category, (_, codes) in HALTS.items() for code in codes.split()}


def halt_category(value):
    return _HALT_LOOKUP.get(value, "other")


def check_file(path):
    info = path.stat()
    if (
        not path.is_absolute()
        or path.resolve(strict=True) != path
        or not path.is_file()
        or info.st_nlink != 1
        or info.st_uid != os.getuid()
    ):
        raise ValueError("unsafe trial file")
    return path


def _reader(path, *, history=False):
    for suffix in ("-wal", "-shm", "-journal"):
        side = Path(str(path) + suffix)
        if side.is_symlink():
            raise ValueError("unsafe ledger")
    conn = sqlite3.connect(check_file(path).as_uri() + "?mode=ro", uri=True, timeout=1)
    try:
        conn.execute("PRAGMA query_only=ON")
        conn.execute("PRAGMA trusted_schema=OFF")
        if history and conn.execute("PRAGMA journal_mode").fetchone()[0] != "wal":
            # A long read transaction on a rollback journal can block a
            # decision commit. Snapshot in bounded steps before comparing rows.
            started = time.monotonic()

            def budget(_status, _remaining, pages):
                if time.monotonic() - started > 8 or pages * page_size > 256 * 1024 * 1024:
                    raise ValueError("decision snapshot exceeds local budget")

            page_size = conn.execute("PRAGMA page_size").fetchone()[0]
            budget(None, None, conn.execute("PRAGMA page_count").fetchone()[0])
            copy = sqlite3.connect(":memory:")
            try:
                conn.backup(copy, pages=128, progress=budget, sleep=0.02)
            except BaseException:
                copy.close()
                raise
            conn.close()
            conn = copy
            conn.execute("PRAGMA query_only=ON")
            conn.execute("PRAGMA trusted_schema=OFF")
        conn.row_factory = sqlite3.Row
        conn.execute("BEGIN")
        return conn
    except BaseException:
        conn.close()
        raise


@contextmanager
def readers(data, *, history=False):
    folder = data / "finance-state/decisions"
    if folder.resolve(strict=True) != folder:
        raise ValueError("unsafe decisions directory")
    files = list(folder.glob("paper-*.sqlite3"))
    if len(files) != 1 or not re.fullmatch(r"paper-[0-9a-f]{24}\.sqlite3", files[0].name):
        raise ValueError("expected one Paper ledger")
    # Snapshot the consumer first, then its committed input. Never block an
    # active writer for a month-long history scan on a rollback-mode database.
    with (
        closing(_reader(files[0], history=history)) as orders,
        closing(_reader(folder / "decisions.sqlite3", history=history)) as decisions,
    ):
        orders.execute("SELECT 1 FROM trial_identity").fetchone()
        yield orders, decisions


def one(db, sql, values=()):
    row = db.execute(sql, values).fetchone()
    if row is None:
        raise ValueError("trial evidence missing")
    return row


def identity(orders, decisions, conf):
    policy = one(orders, "SELECT nonce,policy FROM trial_identity WHERE id=1")
    origin = one(decisions, "SELECT nonce FROM trial_identity WHERE id=1")
    decision = one(decisions, "SELECT * FROM trial_heartbeat WHERE id=1")
    execution = one(orders, "SELECT * FROM trial_heartbeat WHERE id=1")
    plan = decision["plan_sha256"]
    for value, size in (
        (policy["nonce"], 32),
        (origin["nonce"], 32),
        (policy["policy"], 64),
        (plan, 64),
    ):
        if not re.fullmatch(r"[a-f0-9]{" + str(size) + "}", value):
            raise ValueError("invalid trial identity")
    digest = hashlib.sha256(
        json.dumps(
            [
                *policy,
                *origin,
                plan,
                conf.get("_paper_restart_utc", "23:45"),
                # Preserve the original ten-board default for historical ledgers.
                # Static mode is independently checked against every sample and day.
                *[
                    scanner_requirement(conf, False) if k == "paper_scanners" else conf[k]
                    for k in DEFAULTS
                ],
            ],
            separators=(",", ":"),
        ).encode()
    ).hexdigest()
    return digest, decision, execution


def age(now_ns, stamp):
    return (now_ns - stamp) // NS if type(stamp) is int else -1


def _worker(row, allowed, stamp):
    seconds = age(stamp, row["at_ns"])
    state = row["state"]
    allowed_states = (
        *allowed,
        "halted",
        "stopped",
        "finished",
        "reconnecting",
        "rebuilding",
        "partial_input",
    )
    label = state if state in allowed_states else "unknown"
    ok = row["following"] == 1 and 0 <= seconds <= 75 and state in allowed
    return check(
        ok,
        label,
        ("stale heartbeat" if seconds > 75 else "worker unavailable: " + label),
        age_seconds=seconds,
    )


def ledger_checks(data, conf, stamp=None):
    with readers(data) as (orders, decisions):
        digest, d, e = identity(orders, decisions, conf)
        if stamp is None:
            stamp = time.time_ns()
        cp = one(decisions, "SELECT replay_offset FROM decision_checkpoint WHERE id=1")[0]
        frame = decisions.execute(
            "SELECT replay_offset,plan_sha256 FROM trial_frames ORDER BY replay_offset DESC LIMIT 1"
        ).fetchone()
        binding = (
            d["plan_sha256"] == e["plan_sha256"]
            and 0 <= e["replay_offset"] <= cp
            and 0 <= d["replay_offset"] <= cp
            and (
                (frame is None and cp == 0)
                or (frame is not None and cp == frame[0] and frame[1] == d["plan_sha256"])
            )
        )
        overdue = decisions.execute(
            "SELECT at_ns FROM trial_frames WHERE replay_offset>? ORDER BY replay_offset LIMIT 1",
            (e["replay_offset"],),
        ).fetchone()
        lag = 0 if overdue is None else age(stamp, overdue[0])
        first = orders.execute(
            "SELECT count(*),min(CAST(created_ns AS INTEGER)) FROM executions WHERE status='pending'"
        ).fetchone()
        pending = first[0]
        seconds = age(stamp, first[1]) if pending else 0
        verified = age(stamp, e["verified_ns"])
        last = decisions.execute("""SELECT at_ns,event_ns,input_kind,following FROM trial_frames
            WHERE event_ns IS NOT NULL ORDER BY replay_offset DESC LIMIT 1""").fetchone()
        runtime = _worker(e, ("following", "checking", "waiting_session", "verifying"), stamp)
        if e["state"] == "halted":
            reason = orders.execute(
                "SELECT result FROM trial_attempts ORDER BY rowid DESC LIMIT 1"
            ).fetchone()
            if reason:
                runtime["detail"] = "Paper halted: " + halt_category(reason[0])
        if not 0 <= lag <= 90:
            runtime = check(False, "", "unprocessed decisions", lag_seconds=lag)
        checks = {
            "decision": _worker(d, ("following", "awaiting_time"), stamp),
            "executor": runtime,
            "account": check(
                0 <= verified <= conf["paper_probe_max_age_seconds"]
                and e["state"] not in ("halted", "reconnecting"),
                "account verified",
                "account verification missing",
                age_seconds=verified,
            ),
            "pending": check(
                not pending or (0 <= seconds <= 30 and e["state"] == "checking"),
                "in flight" if pending else "clear",
                "unconfirmed order",
                count=pending,
                age_seconds=seconds,
            ),
            "binding": check(binding, "bound", "strategy or checkpoint mismatch", trial=digest),
        }
        if (
            e["state"] in ("verifying", "reconnecting")
            and e["following"] == 1
            and 0 <= age(stamp, e["at_ns"]) <= 75
            and not pending
            and binding
            and overdue is None
            and 0 <= verified <= conf["paper_probe_max_age_seconds"] + IDLE_GRACE
        ):
            since = one(
                orders,
                """SELECT min(at_ns) FROM trial_attempts
                WHERE result='probe_offline' AND at_ns>?""",
                (e["verified_ns"],),
            )[0]
            if 0 <= age(stamp, since) <= IDLE_GRACE:
                runtime["idle_retry_seconds"] = age(stamp, since)
        return checks, last


def _count(n):
    if type(n) is not int or n < 0:
        raise ValueError("invalid counter")
    return n


def _get(fetch, base, path, timeout):
    deadline = time.monotonic() + timeout
    status, body = fetch(base + path, timeout, local=True)
    # The alert reader uses a nonblocking SQLite lock shared with the UI.
    if path.startswith("/alerts?"):
        for wait in (0.05, 0.15):
            if status != 503 or time.monotonic() + wait >= deadline:
                break
            time.sleep(wait)
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                break
            status, body = fetch(base + path, remaining, local=True)
    if status != 200 or not isinstance(body, dict):
        raise ValueError("radar endpoint unavailable")
    return body


def scanner_requirement(conf, references_only):
    expected = conf["paper_scanners"]
    return (0 if references_only else 10) if expected == "auto" else expected


def reference_mode(radar):
    # Existing Finance snapshots encode static ownership in the effective
    # budget. An absent scanner, an empty board or zero ready lines is not proof.
    budget = radar.get("budget") or {}
    return (
        radar.get("scanner") is None
        and radar.get("positions") == radar.get("history") == "disabled"
        and budget.get("scanner") is None
        and all(
            type(budget.get(k)) is int and budget[k] == 0
            for k in (
                "locked",
                "premarket",
                "expiring",
                "flow",
                "hold_minutes",
                "replacement_margin",
            )
        )
        and _count(budget["core"]) == _count(budget["lines"]) - _count(budget["reserve"]) > 0
    )


def radar_checks(report, conf, instant, last, fetch):
    service = report["services"]["finance-api"]
    url = urlsplit(service["ready_url"])
    if (
        not service["enabled"]
        or service["state"] != "RUNNING"
        or url.scheme != "http"
        or url.hostname != "127.0.0.1"
        or not url.port
        or url.netloc != f"127.0.0.1:{url.port}"
    ):
        raise ValueError("expected finance loopback")
    base = f"http://127.0.0.1:{url.port}/api/v1/market/radar"
    timeout = conf["timeout_seconds"]
    radar = _get(fetch, base, "?limit=1", timeout)
    generated = datetime.fromisoformat(radar["generated_at"])
    minute = _count(radar["minute"])
    end = _count(radar["close_minute"])
    when = generated.astimezone(NY)
    day = when.date().isoformat()
    if (
        generated.tzinfo is None
        or not -timeout - 1 <= (instant - generated).total_seconds() <= 45
        or radar["session"] != day
        or minute != when.hour * 60 + when.minute
        or (end and not OPEN < end <= 960)
        or radar["regular"] is not (OPEN <= minute < end)
    ):
        raise ValueError("stale or inconsistent exchange clock")
    regular = radar["regular"]
    static = reference_mode(radar)
    scanners = scanner_requirement(conf, static)
    checks = {key: skipped("outside RTH") for key in RADAR}
    checks["radar"] = check(
        True,
        "session clock",
        "",
        regular=regular,
        close=end,
        asof=int(generated.timestamp()),
        references_only=static,
    )
    elapsed = minute - OPEN
    active = regular and elapsed >= 5
    if active:
        totals = radar["totals"]
        selected, live, ready = (_count(totals[k]) for k in ("selected", "live", "ready"))
        blocked = _count(totals["blocked"])
        overflow = _count(totals["protected_overflow"])
        ok = (
            radar["ib"] == "connected"
            and 0 < live <= selected
            and live * 100 >= selected * conf["paper_min_live_pct"]
            and blocked == 0
            and overflow == 0
        )
        checks["lines"] = check(
            ok,
            "quotes current",
            "quotes, capacity or entitlement",
            selected=selected,
            live=live,
            blocked=blocked,
            protected_overflow=overflow,
        )
        if static:
            checks["factors"] = skipped("static references only")
        elif elapsed >= 20:
            measured = _count(radar["motion"]["measured"])
            checks["factors"] = check(
                0 < ready <= live
                and 0 < measured <= live
                and ready * 100 >= live * conf["paper_min_ready_pct"],
                "indicators warmed",
                "indicators stalled",
                ready=ready,
                measured=measured,
            )
        else:
            checks["factors"] = skipped("indicator warmup")
        boards = (radar.get("scanner") or {}).get("boards", [])
        if not isinstance(boards, list) or len(boards) > 10:
            raise ValueError("invalid scanner response")
        if static and scanners:
            checks["scanners"] = check(
                False, "", "scanner requirement incompatible with static references"
            )
        elif scanners or boards:
            active_boards = len(
                {
                    b["code"]
                    for b in boards
                    if b["state"] == "active" and re.fullmatch("[A-Z][A-Z0-9_]{1,48}", b["code"])
                }
            )
            checks["scanners"] = check(
                active_boards == len(boards) and active_boards >= scanners,
                "boards active",
                "missing, stale or refused boards",
                active=active_boards,
                total=len(boards),
            )
        else:
            checks["scanners"] = skipped("disabled")
        if conf["paper_theta"] or radar["theta"] != "disabled":
            try:
                coverage = _get(fetch, base, "/alerts?session_date=" + day, timeout)
                ms = _count(coverage["coverage"]["last_ms"])
                delta = (minute * 60 + when.second) * 1000 - ms
                ok = (
                    coverage["session"] == day
                    and radar["theta"] == "connected"
                    and -5000 <= delta <= 90_000
                )
                checks["theta"] = check(ok, "flow current", "trade stream stale")
            except ERRORS:
                checks["theta"] = check(False, "", "trade coverage unavailable")
        else:
            checks["theta"] = skipped("disabled")
    elif regular:
        for key in ("lines", "factors", "scanners", "theta"):
            checks[key] = skipped("opening warmup")
    if conf["paper_input"] == "minute" and active:
        current = int(instant.timestamp()) * NS
        delay = age(current, int(last["event_ns"])) if last else -1
        valid = (
            last is not None
            and last["following"] == 1
            and last["input_kind"] in ("ib_minutes", "ib_strategy")
            and 0 <= delay <= 180
            and -1 <= age(current, last["at_ns"]) <= 180
        )
        checks["input"] = check(
            valid, "closed minute current", "minute decisions stalled", age_seconds=delay
        )
    if conf["paper_input"] == "session" and end and minute >= end + 15:
        good = (
            last is not None
            and last["input_kind"] == "session"
            and last["following"] == 1
            and datetime.fromtimestamp(int(last["event_ns"]) // NS, NY)
            == when.replace(hour=end // 60, minute=end % 60, second=0, microsecond=0)
        )
        checks["input"] = check(good, "session consumed", "closing session missing")
    return checks


def observe(root, conf, report, instant, fetch):
    last = None
    try:
        data, profile = location(root)
        checks, last = ledger_checks(data, conf)
        deployment = (report or {}).get("deployment") or {}
        if deployment.get("profile") != profile or deployment.get("market_source") != "ib":
            checks["binding"] = check(False, "", "unexpected deployment")
    except ERRORS:
        checks = {k: check(False, "", "ledger unavailable") for k in PROBES}
    try:
        checks.update(radar_checks(report, conf, instant, last, fetch))
    except ERRORS:
        checks.update({k: check(False, "", "radar unavailable") for k in RADAR})
    if (
        checks["radar"].get("regular") is False
        and checks["radar"]["state"] == "ok"
        and "idle_retry_seconds" in checks["executor"]
    ):
        for key in ("executor", "account"):
            checks[key].update(state="ok", detail="off-hours idle verification retry")
    checks["storage"] = storage_check(root)
    return {"paper:" + k: v for k, v in checks.items()}


def gateway_restart(root):
    value = gateway_settings(root).get(AUTO_RESTART_TIME, "23:45")
    if not re.fullmatch("(?:[01][0-9]|2[0-3]):[0-5][0-9]", value):
        raise ValueError("invalid restart clock")
    return value


def restart_age(instant, conf):
    hour, minute = map(int, conf.get("_paper_restart_utc", "23:45").split(":"))
    utc = instant.astimezone(timezone.utc)
    seconds = (utc.hour * 60 + utc.minute - hour * 60 - minute) * 60 + utc.second
    return seconds % 86400


def _backfill_budget(items):
    # One paced request every 16s for each hourly page, even an empty one.
    # Reserve 20s per old page, bounded independently of the Paper probe.
    if not 1 <= len(items) <= 3 or any(type(i.get("age_seconds")) is not int for i in items):
        return IDLE_GRACE
    pages = sum(
        (max(0, i["age_seconds"]) + 3599) // 3600 for i in items if i["age_seconds"] >= 3 * 3600
    )
    return min(IDLE_GRACE + pages * 20, BACKFILL_CAP)


def closed_market(checks, report, conf, fetch):
    """Confirm stale bars or a bounded reset against the collector itself."""
    # Cleared on the first normal, missing, or unscheduled probe. This state
    # never authorizes a grace period for orders or a real disconnect.
    previous = conf.pop("_collector_reset", None)
    radar = checks.get("paper:radar", {})
    market = checks.get("market:fresh", {})
    asof = radar.get("asof")
    if type(asof) is not int:
        return
    when = datetime.fromtimestamp(asof, NY)
    warming = radar.get("regular") is True and OPEN <= when.hour * 60 + when.minute < OPEN + 2
    elapsed = restart_age(when, conf)
    start = asof - elapsed
    budget = IDLE_GRACE
    if (
        previous
        and previous[0] == start
        and 0 <= asof - previous[1] <= conf["interval_seconds"] * 1.5
    ):
        budget = previous[2]
    scheduled = (
        radar.get("regular") is False
        and market.get("detail") == "recovering"
        and elapsed < budget
        and checks.get("service:ib-gateway:ib-key", {}).get("state") != "failed"
    )
    if (
        radar.get("state") != "ok"
        or (radar.get("regular") is not False and not warming)
        or market.get("state") != "failed"
        or (not scheduled and (market.get("detail") != "degraded" or not market.get("stale_count")))
        or market.get("source") != "ib-realtime"
        or checks.get("service:finance-collector:live", {}).get("state") != "ok"
        or checks.get("service:finance-collector:process", {}).get("state") != "ok"
    ):
        return
    try:
        service = report["services"]["finance-collector"]
        url = urlsplit(service["ready_url"])
        if (
            service["ready"] != 503
            or url.scheme != "http"
            or url.hostname != "127.0.0.1"
            or not url.port
            or url.netloc != f"127.0.0.1:{url.port}"
        ):
            return
        status = _get(fetch, f"http://127.0.0.1:{url.port}", "/status", conf["timeout_seconds"])
        if status["state"] != market["detail"] or status["source"] != "ib-realtime":
            return
        values = {c["name"]: c["ok"] for c in status["checks"]}
        if scheduled:
            if values.get("catalog_writable") is True and values.get("backfill_complete") is False:
                if elapsed < IDLE_GRACE:
                    budget = max(budget, _backfill_budget(status["instruments"]))
                elif values.get("source_connected") is not True:
                    return
                conf["_collector_reset"] = (start, asof, budget)
                for key in ("market:fresh", "service:finance-collector:ready"):
                    checks[key] = {
                        **checks[key],
                        **skipped("scheduled IB reset in progress"),
                        "scheduled_restart": True,
                        "restart_budget": budget,
                        "source_connected": values.get("source_connected") is True,
                    }
            return
        items = status["instruments"]
        required = {"source_connected", "backfill_complete", "catalog_writable"}
        fresh = {"fresh:" + i["instrument"] for i in items}
        # An expired bar also closes the published readiness window.
        # The separate API probe distinguishes stale bars from an expired heartbeat.
        if (
            len(values) != len(status["checks"])
            or set(values) != required | fresh | {"heartbeat_published"}
            or not all(values[k] is True for k in required)
            or len(items) != len(fresh)
            or len(items) != market["instrument_count"]
            or not any(values[k] is False for k in fresh)
        ):
            return
        for item in items:
            _count(item["age_seconds"])
            if type(item["stale"]) is not bool or values["fresh:" + item["instrument"]] is not (
                not item["stale"]
            ):
                return
        checks["market:fresh"] = {
            **market,
            **skipped("waiting for first bar" if warming else "no regular-session bar expected"),
            "bar_pause": True,
        }
        checks["service:finance-collector:ready"] = skipped("only previous-session bars stale")
    except ERRORS:
        # Do not mask any original probe failure if corroboration is unavailable.
        return
