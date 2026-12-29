"""Aggregate the release's daily radar evidence and local Paper ledgers."""

from collections import Counter, defaultdict
from datetime import date, datetime, time, timedelta
from decimal import Decimal
import hashlib
import json
import re
import subprocess

from paper_trial import (
    NS,
    NY,
    OPEN,
    IDLE_GRACE,
    halt_category,
    identity,
    one,
    readers,
    scanner_requirement,
)

RULES = {
    "rsi1m": "1 分钟 RSI",
    "rsi5m": "5 分钟 RSI",
    "breakout": "放量突破",
    "vwap_reclaim": "重回 VWAP 上方",
}
PRINTS = {
    "block": "期权大单",
    "sweep": "扫单",
    "cluster": "同向成交聚集",
    "complex": "复杂单",
    "auction": "竞价",
    "unclassified": "未分类",
}
RULE_FIELDS = ("live_checks", "emitted", "replay_checks", "detected", "captured")
TRIAL_FIELDS = (
    "trades",
    "eligible_trades",
    "fresh_books",
    "signed_trades",
    "zero_volume",
    "backfilled",
    "backfill_errors",
    "invalid",
    "corrections",
)
MINUTES = (
    "observed",
    "ib",
    "live",
    "ready",
    "selected_slots",
    "live_slots",
    "ready_slots",
    "core_slots",
    "live_core_slots",
    "blocked",
    "overflow",
    "theta",
    "flow_fresh",
    "expiring",
    "directory",
    "history",
    "daily_ready",
    "daily_ready_slots",
    "universe_slots",
    "positions",
)
REVIEW = ("universe", "complete", "partial", "unknown", "via_scanner", "via_flow", "via_premarket")
BUY_BLOCKS = ("position_value_limit", "session_buy_count", "session_buy_budget")
OUTCOMES = (
    "unchanged",
    "not_sent",
    "risk_blocked",
    "full",
    "partial",
    "cancelled",
    "pending",
    "invalid",
)


def require(valid):
    if not valid:
        raise ValueError("inconsistent trial evidence")


def count(n):
    require(type(n) is int and n >= 0)
    return n


def counts(row, keys):
    return {k: count(row[k]) for k in keys}


def epoch_ns(at):
    return int(at.timestamp()) * NS + at.microsecond * 1000


def window(day, closing):
    start = datetime.combine(date.fromisoformat(day), time(0), NY)
    return start + timedelta(minutes=OPEN), start + timedelta(minutes=closing)


def load_radar(root, data, profile, start, end):
    release = (root / "current").resolve(strict=True)
    require(re.fullmatch("[0-9a-f]{40}", release.name) is not None)
    # No inherited brokerage credentials, and never launch serve mode.
    env = {
        "FERTILE_PROFILE": profile,
        "FERTILE_MARKET_SOURCE": "ib",
        "FERTILE_DATA_ROOT": str(data),
        "FINANCE_CONFIG_DIR": str(release / "finance/config"),
        "FINANCE_MARKET_RADAR_FILE": str(root / "secrets/market-radar.yaml"),
    }
    first = start.astimezone(NY).date().isoformat()
    last = end.astimezone(NY).date().isoformat()
    proc = subprocess.run(
        [release / "bin/finance-api", "radar-evidence", first, last],
        env=env,
        stdin=subprocess.DEVNULL,
        stdout=subprocess.PIPE,
        stderr=subprocess.DEVNULL,
        check=True,
        timeout=20,
    )
    report = json.loads(proc.stdout)
    require(report["version"] == 1 and report["from"] == first and report["through"] == last)
    return report, release.name


def status(checked, fired):
    if not checked:
        return "no_input"
    return "observed" if fired else "quiet"


def radar_summary(report, start, end, conf, failed, unknown):
    boards = report["boards"]
    static = report.get("references_only", False)
    require(type(static) is bool)
    if report.get("mixed_modes", False) is not False:
        failed.add("configuration_changed")
    if static and (boards or report["history"] or report["positions"]):
        failed.add("radar_configuration")
    require(
        isinstance(boards, list)
        and len(set(boards)) == len(boards) <= 10
        and all(re.fullmatch("[A-Z][A-Z0-9_]{1,48}", k) for k in boards)
    )
    for key in ("ib", "theta", "history", "positions"):
        require(type(report[key]) is bool)
    if (
        not report["ib"]
        or len(boards) < scanner_requirement(conf, static)
        or (conf["paper_theta"] and not report["theta"])
    ):
        failed.add("radar_configuration")
    board_counts = {key: Counter(active=0, nonempty=0, live=0) for key in boards}
    rules: dict[str, Counter[str]] = {key: Counter(dict.fromkeys(RULE_FIELDS, 0)) for key in RULES}
    prints = Counter(dict.fromkeys(PRINTS, 0))
    totals: Counter[str] = Counter(
        dict.fromkeys(
            MINUTES
            + REVIEW
            + TRIAL_FIELDS
            + ("expected", "interruptions", "late", "measured", "up", "down"),
            0,
        )
    )
    calendar = {}
    days = []
    for item in report["sessions"]:
        day = item["day"]
        closing = count(item["close_minute"])
        require(
            OPEN < closing <= 960
            and day not in calendar
            and start.astimezone(NY).date().isoformat()
            <= day
            <= end.astimezone(NY).date().isoformat()
        )
        opened, closed = window(day, closing)
        calendar[day] = closing
        if opened < start or closed > end:
            continue
        expected = closing - OPEN
        totals["expected"] += expected
        row = {
            "day": day,
            "expected": expected,
            "observed": 0,
            "live_slots": 0,
            "selected_slots": 0,
            "core_slots": 0,
            "live_core_slots": 0,
            "gap": expected,
            "reviewed": False,
            "emitted": 0,
            "missed": 0,
            "ready": 0,
            "flow_fresh": 0,
            "input": 0,
            "orders": 0,
            "provisional": end < closed.replace(hour=20, minute=5),
        }
        days.append(row)
        data = item["evidence"]
        if data is None:
            unknown.add("missing_session")
            continue
        if item["same_config"] is not True or (item.get("references_only") is True) != static:
            failed.add("configuration_changed")
            continue
        minutes = data["minutes"]
        m = counts(minutes, MINUTES)
        require(
            0 <= m["ready"] <= m["live"] <= m["ib"] <= m["observed"] <= expected
            and m["ready_slots"] <= m["live_slots"] <= m["selected_slots"]
            and m["live_core_slots"] <= m["core_slots"]
            and m["flow_fresh"] <= m["theta"] <= m["observed"]
            and m["daily_ready_slots"] <= m["universe_slots"]
        )
        last = minutes["last"]
        require(
            (last is None and m["observed"] == 0)
            or (
                last is not None
                and OPEN <= count(last) < closing
                and 1 <= m["observed"] <= last - OPEN + 1
            )
        )
        gap = max(
            count(minutes["largest_gap"]), closing - last - 1 if last is not None else expected
        )
        require(gap <= expected - m["observed"])
        row.update(
            {
                k: m[k]
                for k in (
                    "observed",
                    "live_slots",
                    "selected_slots",
                    "core_slots",
                    "live_core_slots",
                    "ready",
                    "flow_fresh",
                )
            }
        )
        row["gap"] = gap
        totals.update(m)
        totals.update(counts(minutes["motion"], ("measured", "up", "down")))
        totals.update(counts(data, TRIAL_FIELDS))
        totals.update(counts(data["coverage"], ("interruptions", "late")))
        require(
            data["signed_trades"]
            <= data["fresh_books"]
            <= data["eligible_trades"]
            <= data["trades"]
        )
        if m["observed"] < expected:
            unknown.add("radar_gaps")
        if (
            m["ib"] < expected - 5
            or m["live"] < expected - 5
            or not m["selected_slots"]
            or m["blocked"]
            or m["overflow"]
        ):
            failed.add("underlying")
        for whole, part in (("selected_slots", "live_slots"), ("core_slots", "live_core_slots")):
            if m[part] * 100 < conf["paper_min_live_pct"] * m[whole]:
                failed.add("line_coverage")
        if not static and (
            m["ready"] < max(1, expected - 20)
            or m["ready_slots"] * 100 < conf["paper_min_ready_pct"] * m["live_slots"]
        ):
            failed.add("indicators")
        if report["theta"]:
            if m["flow_fresh"] < expected - 5 or m["theta"] < expected - 5:
                failed.add("theta_coverage")
            if not data["eligible_trades"] or not data["fresh_books"] or not data["signed_trades"]:
                unknown.add("trade_direction")
            if m["directory"] < expected - 5 or not m["expiring"]:
                unknown.add("expiry_directory")
        if report["history"] and (
            not m["history"]
            or not m["daily_ready"]
            or not m["daily_ready_slots"]
            or m["daily_ready_slots"] * 100 < m["universe_slots"] * conf["paper_min_daily_pct"]
        ):
            unknown.add("daily_history")
        if report["positions"] and m["positions"] < expected - 5:
            failed.add("holdings")
        if data["backfill_errors"] and not row["provisional"]:
            unknown.add("backfill")
        if not static and row["provisional"]:
            unknown.add("provisional_review")
        for name in boards:
            b = minutes["boards"].get(name)
            if b is None:
                unknown.add("board_missing")
                continue
            c = counts(b, ("active", "nonempty", "live"))
            require(c["live"] <= c["nonempty"] <= c["active"] <= m["observed"])
            if c["active"] < expected - 5:
                failed.add("scanner_coverage")
            board_counts[name].update(c)
        require(set(item["prints"]) <= PRINTS.keys() and set(data["rules"]) <= RULES.keys())
        prints.update(counts(item["prints"], item["prints"].keys()))
        if data["review"] is None:
            if not static:
                unknown.add("missing_review")
        else:
            row["reviewed"] = True
            r = counts(data["review"], REVIEW)
            require(r["complete"] + r["partial"] + r["unknown"] == r["universe"])
            totals.update(r)
        for name, entry in data["rules"].items():
            stats = counts(entry, RULE_FIELDS)
            require(
                stats["captured"] <= min(stats["emitted"], stats["detected"])
                and stats["detected"] <= stats["replay_checks"]
                and stats["emitted"] <= stats["live_checks"]
            )
            row["emitted"] += stats["emitted"]
            if not row["reviewed"]:
                rules[name].update(
                    live_checks=stats["live_checks"],
                    emitted=stats["emitted"],
                    unchecked_replay=stats["emitted"],
                )
                continue
            row["missed"] += stats["detected"] - stats["captured"]
            rules[name].update(stats)
    if not days:
        unknown.add("no_sessions")
    for v in rules.values():
        v["missed"] = v["detected"] - v["captured"]
        v["unchecked_replay"] += 0
        v["revised"] = v["emitted"] - v["unchecked_replay"] - v["captured"]
    if not static and (any(not v["live_checks"] for v in rules.values()) or not totals["measured"]):
        unknown.add("rule_input")
    if not static and any(
        not v["replay_checks"] or (v["emitted"] and not v["captured"]) for v in rules.values()
    ):
        unknown.add("replay_unconfirmed")
    if any(b["nonempty"] and not b["live"] for b in board_counts.values()):
        unknown.add("scanner_no_live")
    if any(not b["nonempty"] for b in board_counts.values()):
        unknown.add("scanner_quiet")
    if report["theta"] and not totals["zero_volume"]:
        unknown.add("zero_dte")
    result = {
        "references_only": static,
        "totals": dict(totals),
        "days": days,
        "boards": board_counts,
        "rules": rules,
        "prints": dict(prints),
        "theta": report["theta"],
        "history": report["history"],
        "positions": report["positions"],
    }
    return result, calendar


def ref_for(plan, symbol, signal):
    return "ft-" + hashlib.sha256(f"{plan}/{symbol}/{signal}".encode()).hexdigest()[:28]


def outcome(row):
    if any(type(row[field]) is not int for field in ("target", "previous", "delta")):
        return "invalid"
    amount = abs(row["delta"])
    status, filled = row["status"], row["filled"]
    if (
        row["target"] - row["previous"] != row["delta"]
        or ref_for(row["plan"], row["instrument"], row["signal_ns"]) != row["ref"]
        or type(row["con_id"]) is not int
        or row["con_id"] <= 0
        or min(row["target"], row["previous"]) < 0
    ):
        return "invalid"
    if status == "unchanged" and type(filled) is int and amount == filled == 0:
        return "unchanged"
    if not amount:
        return "invalid"
    if status == "pending" and filled is None:
        return "pending"
    if status in BUY_BLOCKS:
        # The executor journals the checked limit even when it sends nothing.
        # Match the producer's positive, plain DecimalText without exposing it.
        price = row["price"]
        if (
            row["delta"] > 0
            and type(filled) is int
            and filled == 0
            and isinstance(price, str)
            and len(price) - ("." in price) <= 28
            and re.fullmatch(r"(0|[1-9][0-9]*)(\.[0-9]+)?", price)
            and Decimal(price) > 0
        ):
            return "risk_blocked"
        return "invalid"
    if status == "not_sent" and filled == 0:
        return "not_sent"
    if (
        status in ("Filled", "Cancelled", "ApiCancelled")
        and type(filled) is int
        and 0 <= filled <= amount
    ):
        if filled == amount:
            return "full"
        if status != "Filled":
            return "partial" if filled else "cancelled"
    return "invalid"


def confirmed_holding(row, kind):
    if kind in ("full", "unchanged"):
        return row["con_id"], row["target"]
    if kind == "risk_blocked":
        # A terminal no-send preserves the actual pre-check inventory.
        return row["con_id"], row["previous"]
    return None


class MinuteSignals:
    """Match the executor's stable minute keys to the decision snapshot."""

    def __init__(self, broker, source, plan, end_ns):
        self.offsets = {}
        self.links = {}
        self.closed = set()
        if not broker.execute(
            "SELECT 1 FROM sqlite_schema WHERE type='table' AND name='minute_attempts'"
        ).fetchone():
            return
        traces = {}
        for offset, signal in source.execute(
            """SELECT replay_offset,event_ns FROM trial_frames
            WHERE plan_sha256=? AND input_kind='ib_strategy' AND event_ns IS NOT NULL""",
            (plan,),
        ):
            trace = hashlib.sha256(f"decision\0{plan}\0{signal}".encode()).hexdigest()[:32]
            traces[trace] = self.offsets[signal] = offset
        if not traces:
            return
        # Finance writes both receipts in one transaction at the same instant.
        # An explicit foreign or ambiguous trace cannot confirm this signal,
        # even if a rebuilt file has reused the old byte offset.
        for at, result, trace, probe in broker.execute(
            """SELECT at_ns,result,trace,probe FROM minute_attempts
            WHERE result IN ('checked','closed_skip') AND at_ns<=?""",
            (end_ns,),
        ):
            key = (at, result)
            offset = traces.get(trace) if probe == 0 else None
            if offset is not None and result == "closed_skip":
                self.closed.add(offset)
            if self.links.setdefault(key, offset) != offset:
                self.links[key] = None

    def attempt(self, row):
        # Old ledgers and SMA decisions have no minute receipt.
        return self.links.get((row["at_ns"], row["result"]), row["replay_offset"])

    def order(self, row):
        return self.offsets.get(row["signal_ns"], row["replay_offset"])


def block_receipts(broker, plan, end_ns, signals):
    """Look up no-send evidence through the cutoff, independently of window counts."""
    blocked = {
        signals.order(row)
        for row in broker.execute(
            """SELECT replay_offset,signal_ns FROM executions
            WHERE plan=? AND status IN (?,?,?)""",
            (plan, *BUY_BLOCKS),
        )
    }
    checks = defaultdict(list)
    skipped = signals.closed.copy()
    if blocked:
        # A later retry cannot replace an earlier or inconsistent receipt.
        for row in broker.execute(
            """SELECT replay_offset,at_ns,result,targets,submitted,policy
            FROM trial_attempts WHERE plan_sha256=? AND at_ns<=?
            AND result IN ('checked','closed_skip')""",
            (plan, end_ns),
        ):
            offset = signals.attempt(row)
            if offset in blocked:
                if row["result"] == "closed_skip":
                    skipped.add(offset)
                else:
                    checks[offset].append(row)
    return checks, skipped


def ledger_summary(data, start, end, conf, days, calendar, failed, unknown):
    start_ns, end_ns = epoch_ns(start), epoch_ns(end)
    frames = Counter()
    attempts = Counter()
    halts = Counter()
    orders: Counter[str] = Counter(dict.fromkeys(OUTCOMES, 0))
    by_day = {row["day"]: row for row in days}
    live_inputs = defaultdict(set)
    seen, handled, matched = set(), set(), set()
    checked, skipped, receipts, skipped_at = {}, {}, {}, {}
    blocked = {}
    previous = {}
    live_refs = set()
    idle_from = None
    hours = [tuple(map(epoch_ns, window(day, close))) for day, close in calendar.items()]

    def in_session(first, last):
        return any(first < close and last >= opened for opened, close in hours)

    def check_block(row):
        # A blocked order can sit on either side of the report boundary.
        # Always use its original decision, including after replay deduplication.
        offset = signals.order(row)
        frame = source.execute(
            "SELECT * FROM trial_frames WHERE replay_offset=?", (offset,)
        ).fetchone()
        if (
            not frame
            or frame["plan_sha256"] != row["plan"]
            or frame["event_ns"] != row["signal_ns"]
        ):
            failed.add("target_mismatch")
            return
        minute = conf["paper_input"] == "minute"
        strategy = frame["input_kind"] == "ib_strategy"
        live_minute = frame["following"] == 1 and frame["input_kind"] in (
            "ib_minutes",
            "ib_strategy",
        )
        if (
            (minute and not live_minute)
            or (not minute and frame["input_kind"] != "session")
            or (row["status"] == "position_value_limit" and not strategy)
            or offset in closed_offsets
        ):
            failed.add("target_mismatch")
        n = count(frame["targets"])
        targets = source.execute(
            """SELECT plan_sha256,instrument_id,signal_ns,shares FROM execution_targets
            WHERE replay_offset=?""",
            (offset,),
        ).fetchall()
        expected = (row["plan"], row["instrument"], row["signal_ns"], str(row["target"]))
        if (
            n != len(targets)
            or (strategy and n != 1)
            or not any(tuple(target) == expected for target in targets)
        ):
            failed.add("target_mismatch")
        if not all(
            isinstance(raw, str) and re.fullmatch(r"[1-9][0-9]{0,18}", raw)
            for raw in (row["signal_ns"], row["created_ns"])
        ):
            failed.add("order_time")
            return
        signal, created = int(row["signal_ns"]), int(row["created_ns"])
        if (
            not signal <= count(frame["at_ns"]) <= created
            or (minute and signal % (60 * NS) != 0)
            or created - signal > (180 if minute else 96 * 3600) * NS
            or (start_ns <= created <= end_ns and calendar and not in_session(created, created))
        ):
            failed.add("order_time")
        checks = block_checks.get(offset, ())
        if not checks:
            unknown.add("missing_execution_receipt")
        for receipt in checks:
            # The verification interval may change between trials. Check
            # historical evidence against its plan. In-window attempts
            # are also checked against the current policy below.
            receipt_policy = receipt["policy"]
            if (
                not isinstance(receipt_policy, str)
                or not re.fullmatch("[a-f0-9]{64}", receipt_policy)
                or (created >= start_ns and receipt_policy != policy)
            ):
                failed.add("plan_mismatch")
            if created > count(receipt["at_ns"]):
                failed.add("order_time")
            # Multi-asset frames may submit other orders. A single-target
            # minute strategy must have exactly one target and zero submissions.
            if count(receipt["targets"]) != n or count(receipt["submitted"]) >= n:
                failed.add("target_mismatch")

    with readers(data, history=True) as (broker, source):
        digest, decision, executor = identity(broker, source, conf)
        plan = decision["plan_sha256"]
        policy = one(broker, "SELECT policy FROM trial_identity WHERE id=1")[0]
        if plan != executor["plan_sha256"]:
            failed.add("plan_mismatch")
        # Pending rows block even if reserved before the observation window.
        pending = one(broker, "SELECT count(*) FROM executions WHERE status='pending'")[0]
        if pending:
            failed.add("unconfirmed")
        faults = one(
            source,
            "SELECT count(*) FROM trial_lifecycle WHERE state='halted' AND at_ns BETWEEN ? AND ?",
            (start_ns, end_ns),
        )[0]
        if faults:
            failed.add("decision_halted")
        frames["halted"] = faults
        signals = MinuteSignals(broker, source, plan, end_ns)
        block_checks, closed_offsets = block_receipts(broker, plan, end_ns, signals)
        for row in broker.execute(
            "SELECT * FROM trial_attempts WHERE at_ns BETWEEN ? AND ? ORDER BY rowid",
            (start_ns, end_ns),
        ):
            if row["plan_sha256"] != plan or row["policy"] != policy:
                failed.add("plan_mismatch")
            linked = signals.attempt(row)
            if linked is None:
                failed.add("target_mismatch")
                continue
            offset = count(linked)
            result = row["result"]
            if result == "checked":
                n = count(row["targets"])
                require(count(row["submitted"]) <= n)
                if offset in checked and checked[offset] != n:
                    failed.add("target_mismatch")
                checked[offset] = n
                if row["submitted"]:
                    receipts[offset] = max(receipts.get(offset, 0), row["at_ns"])
                attempts["checked"] += 1
                attempts["submitted"] += row["submitted"]
                attempts["idle"] += int(n == 0)
            elif result in ("verified", "closed", "closed_skip", "probe_offline"):
                require(row["submitted"] == 0)
                attempts[result] += 1
                if result == "closed_skip":
                    size = count(row["targets"])
                    skipped_at.setdefault(offset, row["at_ns"])
                    if conf["paper_input"] != "minute" or skipped.setdefault(offset, size) != size:
                        failed.add("target_mismatch")
                if result == "probe_offline" and idle_from is None:
                    idle_from = row["at_ns"]
                if result == "verified" and idle_from is not None:
                    recovered = row["at_ns"]
                    if (
                        not calendar
                        or not 0 <= recovered - idle_from <= IDLE_GRACE * NS
                        or in_session(idle_from, recovered)
                    ):
                        failed.add("probe_offline")
                    else:
                        attempts["overnight_recovered"] += 1
                    idle_from = None
            else:
                attempts["halted"] += 1
                halts[halt_category(result)] += 1
                failed.add("execution_halted")
        if idle_from is not None:
            failed.add("probe_offline")
        if skipped.keys() & checked.keys():
            failed.add("target_mismatch")
        attempts["unique_frames"] = len(checked)
        if not attempts["checked"] and not attempts["verified"]:
            unknown.add("no_account_checks")
        for frame in source.execute(
            "SELECT * FROM trial_frames WHERE at_ns BETWEEN ? AND ? ORDER BY replay_offset",
            (start_ns, end_ns),
        ):
            offset = count(frame["replay_offset"])
            if frame["plan_sha256"] != plan:
                failed.add("plan_mismatch")
            frames["committed"] += 1
            live = False
            valid_skip = False
            if frame["event_ns"] is not None:
                event = int(frame["event_ns"])
                moment = datetime.fromtimestamp(event // NS, NY)
                key = moment.date().isoformat()
                lag = frame["at_ns"] - event
                minute = moment.hour * 60 + moment.minute
                timely = (
                    frame["input_kind"] in ("ib_minutes", "ib_strategy")
                    and conf["paper_input"] == "minute"
                    and event % (60 * NS) == 0
                    and 0 <= lag <= 180 * NS
                )
                daily = (
                    frame["input_kind"] == "session"
                    and conf["paper_input"] == "session"
                    and event % (60 * NS) == 0
                    and 0 <= lag <= 900 * NS
                )
                close = calendar.get(key, 0)
                live = frame["following"] == 1 and (
                    (timely and OPEN < minute <= close) or (daily and minute == close)
                )
                if live:
                    if offset in skipped:
                        close_ns = epoch_ns(window(key, close)[1])
                        valid_skip = (
                            frame["at_ns"] <= skipped_at[offset]
                            and close_ns <= skipped_at[offset] <= event + 180 * NS
                        )
                    frames["timely"] += 1
                    if key in by_day:
                        live_inputs[key].add(minute)
                else:
                    frames["delayed_or_offline"] += 1
            else:
                frames["control"] += 1
            n = count(frame["targets"])
            frames["no_target"] += int(not n)
            frames["target_frames"] += int(n > 0)
            frames["targets"] += n
            frames["live_target_frames"] += int(live and n > 0)
            if checked.get(offset, n) != n or skipped.get(offset, n) != n:
                failed.add("target_mismatch")
            waiting = False
            if n and offset not in checked:
                if offset in skipped:
                    if not valid_skip:
                        failed.add("unexpected_skip")
                    frames["closed_skip"] += 1
                elif executor["replay_offset"] == offset and executor["state"] == "waiting_session":
                    frames["waiting"] += 1
                    waiting = (
                        live
                        and conf["paper_input"] == "session"
                        and not in_session(frame["at_ns"], end_ns)
                    )
                    if not waiting:
                        unknown.add("waiting_session")
                elif offset < executor["replay_offset"]:
                    frames["superseded"] += 1
                else:
                    frames["unprocessed"] += 1
                    unknown.add("unprocessed")
            received = 0
            for target in source.execute(
                """SELECT instrument_id,signal_ns,shares,plan_sha256 FROM execution_targets
                WHERE replay_offset=?""",
                (offset,),
            ):
                symbol, signal, shares, actual_plan = target
                received += 1
                if actual_plan != plan or signal != frame["event_ns"]:
                    failed.add("target_mismatch")
                shares = count(int(shares))
                if symbol not in previous:
                    prior = source.execute(
                        """SELECT shares FROM execution_targets WHERE instrument_id=?
                        AND plan_sha256=? AND replay_offset<? ORDER BY replay_offset DESC LIMIT 1""",
                        (symbol, plan, offset),
                    ).fetchone()
                    previous[symbol] = int(prior[0]) if prior else None
                    if frame["input_kind"] == "ib_strategy":
                        # A rebuilt feed can reuse the previous order's offset.
                        # Compare economic signals across the two snapshots.
                        last_order = broker.execute(
                            """SELECT previous,ref,status FROM executions WHERE instrument=?
                            AND plan=? AND CAST(signal_ns AS INTEGER)<?
                            ORDER BY CAST(signal_ns AS INTEGER) DESC LIMIT 1""",
                            (symbol, plan, int(signal)),
                        ).fetchone()
                    else:
                        last_order = broker.execute(
                            """SELECT previous,ref,status FROM executions WHERE instrument=?
                            AND plan=? AND replay_offset<? ORDER BY replay_offset DESC LIMIT 1""",
                            (symbol, plan, offset),
                        ).fetchone()
                    if last_order and last_order["status"] in BUY_BLOCKS:
                        blocked[symbol] = (last_order["previous"], last_order["ref"])
                prior = previous[symbol]
                change = (
                    "initial"
                    if prior is None
                    else "increase"
                    if shares > prior
                    else "decrease"
                    if shares < prior
                    else "repeat"
                )
                frames[change] += 1
                previous[symbol] = shares
                ref = ref_for(plan, symbol, signal)
                seen.add(ref)
                if offset not in checked:
                    # A repeated model target after a blocked buy still
                    # requires a fresh inventory check on each new signal.
                    held, blocked_ref = blocked.get(symbol, (shares, None))
                    unsatisfied = shares != held and ref != blocked_ref
                    if (change != "repeat" or unsatisfied) and not valid_skip and not waiting:
                        frames["unchecked_changes"] += 1
                        unknown.add("unchecked_change")
                    continue
                handled.add(ref)
                item = broker.execute("SELECT * FROM executions WHERE ref=?", (ref,)).fetchone()
                if (
                    item is None
                    or item["target"] != shares
                    or item["instrument"] != symbol
                    or item["plan"] != plan
                    or item["signal_ns"] != signal
                    or outcome(item) == "invalid"
                ):
                    failed.add("target_mismatch")
                    continue
                matched.add(ref)
                if item["status"] in BUY_BLOCKS:
                    blocked[symbol] = (item["previous"], ref)
                    check_block(item)
                    continue
                blocked.pop(symbol, None)
                if (
                    live
                    and signals.order(item) == offset
                    and frame["at_ns"] <= int(item["created_ns"]) <= receipts.get(offset, 0)
                ):
                    live_refs.add(ref)
            if received != n:
                failed.add("target_mismatch")
        frames.update(
            unique_targets=len(seen), checked_targets=len(handled), reconciled=len(matched)
        )
        # Reservation time is not fill time. Count terminal quantities once per stable reference.
        positions = {}
        for row in broker.execute(
            """SELECT * FROM executions WHERE CAST(created_ns AS INTEGER) BETWEEN ? AND ?
            ORDER BY CAST(created_ns AS INTEGER), replay_offset""",
            (start_ns, end_ns),
        ):
            kind = outcome(row)
            orders[kind] += 1
            # A dedicated Paper account should show the previous confirmed
            # target as inventory on the next observation of this instrument.
            symbol = row["instrument"]
            if symbol not in positions:
                # A shorter window must not make a previously blocked buy
                # look like a fill. Use creation time for the same cutoff
                # as this report, including orders for earlier signals.
                before = broker.execute(
                    """SELECT * FROM executions WHERE instrument=?
                    AND CAST(created_ns AS INTEGER) < ?
                    ORDER BY CAST(created_ns AS INTEGER) DESC, replay_offset DESC LIMIT 1""",
                    (symbol, start_ns),
                ).fetchone()
                if before and before["plan"] == plan:
                    before_kind = outcome(before)
                    if before_kind == "risk_blocked":
                        check_block(before)
                    elif before["status"] in BUY_BLOCKS:
                        failed.add("order_outcome")
                    positions[symbol] = confirmed_holding(before, before_kind)
            prior_holding = positions.get(symbol)
            if prior_holding is not None and prior_holding != (row["con_id"], row["previous"]):
                orders["position_changes"] += 1
                failed.add("holding_changed")
            positions[symbol] = confirmed_holding(row, kind)
            if kind == "risk_blocked":
                orders[row["status"]] += 1
            if row["plan"] != plan:
                failed.add("plan_mismatch")
            if kind in ("invalid", "not_sent", "partial", "cancelled", "pending"):
                failed.add("order_outcome")
            order_offset = signals.order(row)
            crossing = False
            if row["ref"] not in matched:
                if kind == "risk_blocked":
                    check_block(row)
                # Targets committed before the left boundary may execute on the next open.
                target = source.execute(
                    """SELECT shares,plan_sha256,signal_ns FROM execution_targets
                    WHERE replay_offset=? AND instrument_id=?""",
                    (order_offset, row["instrument"]),
                ).fetchone()
                if not (
                    target
                    and int(target[0]) == row["target"]
                    and target[1] == plan
                    and target[2] == row["signal_ns"]
                ):
                    failed.add("target_mismatch")
                elif order_offset not in checked:
                    unknown.add("missing_execution_receipt")
                else:
                    prior_frame = source.execute(
                        "SELECT * FROM trial_frames WHERE replay_offset=?", (order_offset,)
                    ).fetchone()
                    if prior_frame is not None and kind == "full":
                        daily = conf["paper_input"] == "session"
                        event_ns = int(row["signal_ns"])
                        crossing = (
                            prior_frame["at_ns"] < start_ns
                            and prior_frame["event_ns"] == row["signal_ns"]
                            and prior_frame["following"] == 1
                            and prior_frame["plan_sha256"] == plan
                            and prior_frame["input_kind"]
                            in (("session",) if daily else ("ib_minutes", "ib_strategy"))
                            and 0 <= prior_frame["at_ns"] - event_ns <= (900 if daily else 180) * NS
                            and prior_frame["at_ns"]
                            <= int(row["created_ns"])
                            <= receipts.get(order_offset, 0)
                        )
            if order_offset in skipped:
                failed.add("target_mismatch")
            created = int(row["created_ns"])
            signal = int(row["signal_ns"])
            if kind in ("full", "partial", "cancelled") and (
                created < signal
                or (calendar and not in_session(created, created))
                or created - signal > (180 if conf["paper_input"] == "minute" else 96 * 3600) * NS
            ):
                failed.add("order_time")
            if kind == "full":
                when = datetime.fromtimestamp(created // NS, NY)
                key = when.date().isoformat()
                if key in by_day:
                    by_day[key]["orders"] += 1
                side = "buy" if row["delta"] > 0 else "sell"
                orders[side] += 1
                if crossing:
                    orders["prior_window"] += 1
                elif row["ref"] in live_refs:
                    orders["verified_" + side] += 1
                else:
                    orders["unverified_fills"] += 1
        if orders["full"] != attempts["submitted"]:
            unknown.add("submission_counts")
        orders["unresolved_all_time"] = pending
        # The account collector reconciles all nonzero reservations, including
        # those before the reporting window. Compare the same ledger cutoff.
        orders["account_expected"] = one(
            broker,
            "SELECT count(*) FROM executions WHERE delta!=0 AND CAST(created_ns AS INTEGER)<=?",
            (end_ns,),
        )[0]
    for key, row in by_day.items():
        expected = row["expected"] if conf["paper_input"] == "minute" else 1
        row["input"] = len(live_inputs[key])
        row["input_expected"] = expected
        if row["input"] < expected:
            unknown.add("input_gaps")
    if not frames["live_target_frames"]:
        unknown.add("no_live_targets")
    if orders["unverified_fills"]:
        unknown.add("unverified_fills")
    if not orders["verified_buy"] and not orders["verified_sell"]:
        unknown.add("no_fills")
    elif not orders["verified_buy"] or not orders["verified_sell"]:
        unknown.add("one_side")
    return {
        "frames": dict(frames),
        "attempts": dict(attempts),
        "orders": dict(orders),
        "halts": dict(halts),
    }, digest
