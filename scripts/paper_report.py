#!/usr/bin/env python3
"""Validate a trailing IBKR Paper trial against the current time, locally."""

import argparse
from collections import Counter
from datetime import datetime, timedelta, timezone
from html import escape
import json
import os
import re
import subprocess
import sys

import healthwatch
from paper_analysis import (
    RULES,
    PRINTS,
    epoch_ns,
    ledger_summary,
    load_radar,
    radar_summary,
    status,
)
from paper_trial import (
    ERRORS,
    HALTS,
    NY,
    OPEN,
    PROBES,
    IDLE_GRACE,
    check_file,
    ledger_checks,
    location,
    restart_age,
    scanner_requirement,
    storage_check,
    BACKFILL_CAP,
)
from runtime_root import read_settings, resolve_root
from soak_report import iso, read_samples, summarize

CORE = (
    "healthwatch:runtime",
    "supervisor:process",
    "disk:free",
    "service:postgres:process",
    "service:finance-api:process",
    "service:finance-api:ready",
    "service:finance-api:live",
    "service:web:process",
    "service:web:ready",
    "service:web:live",
    "service:finance-collector:process",
    "service:finance-collector:live",
    *("paper:" + k for k in PROBES),
    "paper:radar",
    "paper:storage",
)
MESSAGES = {
    "observer_failure": "账户、期权采集或诊断检查持续失败，或失败样本超过 1%",
    "observer_missing": "账户、期权采集或诊断检查缺失、未恢复，或未观察到真实业务日志",
    "no_account_receipts": "期末账户回执未完整覆盖同一 Paper 账本的非零委托",
    "no_archive_receipts": "已启用日志同步，但窗口内没有密文回读证据",
    "storage": "配置了私人 Drive 或无法确认备份范围，先检查实例数据授权",
    "trial_disabled": "未开启 Paper 巡检",
    "radar_unavailable": "无法从本机版本读取雷达日汇总",
    "ledger_unavailable": "决策或 Paper 账本不可读，或账户账本不唯一",
    "samples_unavailable": "巡检记录缺失、损坏或乱序",
    "sample_gaps": "观察窗口内存在断档或采样已停止",
    "sample_rate": "巡检间隔与当前配置不一致",
    "identity": "版本、数据来源、策略或账本标识不一致",
    "required_failures": "必要巡检项出现失败",
    "required_missing": "必要巡检项缺失或在应检查时跳过",
    "clock": "盘中状态与交易日历不一致",
    "current": "当前决策、执行、账户核验或待处理订单异常",
    "radar_configuration": "雷达配置未覆盖预期数据源或扫描榜",
    "missing_session": "完整交易日缺少雷达记录",
    "configuration_changed": "雷达配置有变化，无法合并评估",
    "radar_gaps": "盘中分钟观测有缺口",
    "underlying": "IB 连接、实时行情或受保护容量异常",
    "line_coverage": "选中标的或核心标的实时报价覆盖率低于阈值",
    "indicators": "预热后仍有指标中断",
    "theta_coverage": "ThetaData 成交覆盖不足",
    "trade_direction": "部分交易日缺少可判断成交方向的有效报价",
    "expiry_directory": "到期目录或当日到期标的不足",
    "daily_history": "盘前日线来源或候选池日线 RSI 覆盖不足",
    "replay_unconfirmed": "部分规则无复盘计算或盘中信号未获任何复盘印证",
    "scanner_no_live": "扫描榜有候选但未观察到实时行情",
    "order_time": "委托或阻断时间与信号、决策、核验回执、有效期或交易时段不符",
    "unexpected_skip": "收盘前或超时跳过目标，需核对交易时段",
    "collector_restart": "采集器重启超出计划时段或缺少成功恢复记录",
    "unverified_fills": "部分成交缺少同时段的实时目标或执行回执",
    "holdings": "保护持仓清单中断",
    "backfill": "闭盘补录仍有缺口",
    "provisional_review": "当日盘后补录窗口尚未结束，复盘数据可能修订",
    "board_missing": "缺少扫描榜记录",
    "scanner_coverage": "扫描榜有效分钟不足",
    "missing_review": "缺少盘后复盘",
    "no_sessions": "窗口内没有完整交易时段",
    "rule_input": "至少一种规则没有可计算输入",
    "scanner_quiet": "至少一张扫描榜未出现候选标的",
    "zero_dte": "未观察到可用的 0DTE 成交",
    "plan_mismatch": "计划或执行配置不一致",
    "unconfirmed": "存在未确认订单，暂停并先对账",
    "decision_halted": "决策进程曾因异常停止",
    "execution_halted": "Paper 执行曾被拦截或发生异常",
    "probe_offline": "账户只读探测曾断连",
    "target_mismatch": "目标、策略与执行账本不一致",
    "no_account_checks": "没有成功的账户核验记录",
    "waiting_session": "有目标正等待开盘",
    "unprocessed": "存在未完成处理的目标帧",
    "unchecked_change": "首次、变仓或买入受阻后仍未达仓位的新信号缺少执行确认",
    "holding_changed": "相邻两个目标之间，合约或券商实际持仓与上次确认结果不一致",
    "order_outcome": "存在未发出、部分成交、撤销、未决或异常订单",
    "missing_execution_receipt": "账本记录缺少对应的执行回执",
    "submission_counts": "窗口内完整成交数和成功提交数不一致，需核对边界与恢复记录",
    "input_gaps": "应有决策输入未按时到达",
    "no_live_targets": "缺少实时决策或有效目标",
    "no_fills": "尚无完整 Paper 成交样本",
    "one_side": "只验证了单侧完整成交",
    "quiet_rules": "部分规则在本窗口内尚无自然触发样本",
    "webhook": "告警投递发生错误",
}
LABELS = {
    "passed": "通过",
    "failed": "失败",
    "insufficient": "证据不足",
    "observed": "已触发",
    "quiet": "已计算，未触发",
    "no_input": "无有效输入",
}


ACCOUNT_PROBES = ("service:finance-accounts:process", "accounts:fresh", "accounts:reconciliation")
OPTION_PROBES = ("service:finance-options:process", "options:collection")
LOG_PROBES = ("service:diagnostics:process", "diagnostics:recording", "diagnostics:sync")
PRODUCER = "diagnostics:finance"


class ObservationCoverage:
    """Track opt-in checks without treating a single pending receipt as a month-long outage."""

    def __init__(self, root, start):
        from diagnostic_events import load

        settings = load(root)
        self.accounts = settings.accounts
        switches = read_settings(root / "config/runtime.env")
        self.options = (
            os.environ.get(
                "FERTILE_ENABLE_OPTION_HISTORY", switches.get("FERTILE_ENABLE_OPTION_HISTORY", "0")
            )
            == "1"
        )
        self.samples = 0
        self.logs = settings.enabled
        self.observing = settings.mode != "normal"
        self.remote = bool(settings.remote)
        self.start_ms = int(start.timestamp() * 1000)
        self.confirmed = 0
        self.verified = False
        self.account_evidence = False
        self.paper_evidence = False
        self.rows = {}
        self.since = {}
        self.last_sample = None
        self.interrupted = False

    def record(self, sample, paper_active, restarting):
        checks = sample.checks
        if (
            self.last_sample is not None
            and self.since
            and (sample.at - self.last_sample).total_seconds() > sample.interval * 1.5
        ):
            # Never count an unobserved interval as a continuous failure or a
            # confirmed recovery. The sampler tracks the actual time gaps.
            self.since.clear()
            self.interrupted = True
        self.last_sample = sample.at

        def seen(names):
            return any(checks.get(k, {}).get("state") in ("ok", "failed") for k in names)

        sync = checks.get("diagnostics:sync", {})
        self.accounts |= seen(ACCOUNT_PROBES)
        self.options |= seen(OPTION_PROBES)
        self.logs |= seen(LOG_PROBES) or PRODUCER in checks
        self.observing |= sync.get("mode") in ("observation", "debug") or PRODUCER in checks
        self.remote |= sync.get("encrypted_remote") is True
        required = []
        if self.options:
            required.extend(OPTION_PROBES)
        if self.accounts:
            required.extend(ACCOUNT_PROBES[:1] if restarting else ACCOUNT_PROBES)
            check = checks.get("accounts:reconciliation", {})
            if not restarting:
                self.confirmed = 0
                if (
                    check.get("state") == "ok"
                    and check.get("reconciled") == 1
                    and type(check.get("confirmed")) is int
                    and type(check.get("orders")) is int
                    and check["confirmed"] == check["orders"]
                    and check["confirmed"] > 0
                ):
                    self.confirmed = check["confirmed"]
        if self.logs:
            required.extend(LOG_PROBES)
            verified = sync.get("verified_ms")
            if (
                sync.get("state") == "ok"
                and sync.get("encrypted_remote") is True
                and type(verified) is int
                and self.start_ms <= verified <= int(sample.at.timestamp() * 1000) + 10000
            ):
                self.verified = True
        if self.observing and (self.accounts or paper_active):
            required.append(PRODUCER)
        for inactive in self.since.keys() - set(required):
            # An overnight closure or a planned restart ends this probe's
            # observation window. Do not report the whole closure as downtime.
            del self.since[inactive]
            self.interrupted = True
        for key in required:
            item = checks.get(key, {})
            # Starting the worker halfway through the window cannot supply the
            # first half's missing evidence, even if it was disabled again.
            prior = self.samples if key in OPTION_PROBES else 0
            row = self.rows.setdefault(
                key,
                dict(
                    samples=prior,
                    ok=0,
                    failed=0,
                    missing=prior,
                    recovered=0,
                    longest_seconds=0,
                    warming=0,
                ),
            )
            row["samples"] += 1
            state = item.get("state")
            if state == "ok" and key == "options:collection":
                if any(
                    type(item.get(field)) is not int or not 0 <= item[field] <= maximum
                    for field, maximum in (
                        ("blocked", 0),
                        ("retrying", 0),
                        ("age_seconds", 300),
                        ("pending", 10000),
                        ("due", 10000),
                    )
                ):
                    state = "missing"
            if key == PRODUCER and state == "skipped" and item.get("warming") is True:
                row["warming"] += 1
                if self.since.pop(key, None) is not None:
                    self.interrupted = True
                continue
            if state == "ok" and key == PRODUCER:
                if paper_active and item.get("paper_recorded") is not True:
                    state = "missing"
                if self.accounts and (
                    item.get("account_recorded") is not True
                    or (
                        not restarting
                        and self.confirmed
                        and item.get("reconciliation_recorded") is not True
                    )
                ):
                    state = "missing"
                if state == "ok":
                    self.paper_evidence |= paper_active
                    self.account_evidence |= self.accounts
            if (
                key == "diagnostics:sync"
                and state == "ok"
                and self.remote
                and sync.get("encrypted_remote") is not True
            ):
                state = "missing"
            if state == "ok":
                row["ok"] += 1
            elif state == "failed":
                row["failed"] += 1
                self.since.setdefault(key, sample.at)
            else:
                row["missing"] += 1
                self.since.pop(key, None)
            if key in self.since:
                age = int((sample.at - self.since[key]).total_seconds())
                row["longest_seconds"] = max(row["longest_seconds"], age)
                if state == "ok":
                    row["recovered"] += 1
                    del self.since[key]
        self.samples += 1

    def finish(self, failed, unknown):
        for name, row in self.rows.items():
            if row["longest_seconds"] >= 300 or row["failed"] * 100 > row["samples"]:
                failed.add("observer_failure")
            if row["missing"] or not row["ok"] or name in self.since:
                unknown.add("observer_missing")
        if self.accounts and not self.confirmed:
            unknown.add("no_account_receipts")
        if self.interrupted or (self.options and not self.samples):
            unknown.add("observer_missing")
        if self.remote and not self.verified:
            unknown.add("no_archive_receipts")
        if self.observing and (
            not self.paper_evidence or (self.accounts and not self.account_evidence)
        ):
            unknown.add("observer_missing")
        return dict(
            probes=self.rows,
            confirmed=self.confirmed,
            accounts=self.accounts,
            options=self.options,
            remote=self.remote,
            verified=self.verified,
        )


def sample_summary(
    root, conf, context, trial, calendar, start, end, failed, unknown, references_only=False
):
    path = check_file(root / "logs/healthwatch/samples.jsonl")
    errors = Counter()
    missing = Counter()
    required = Counter()
    sent = set()
    observers = ObservationCoverage(root, start)
    last = None
    peak = 0
    restart_since = None
    restart_budget = IDLE_GRACE
    recoveries = 0
    longest_reset = 0

    def binding(sample):
        if sample.interval != conf["interval_seconds"]:
            failed.add("sample_rate")
        if trial and sample.checks.get("paper:binding", {}).get("trial") != trial:
            failed.add("identity")

    def stream():
        nonlocal last, peak, restart_since, recoveries, restart_budget, longest_reset
        before = None
        for sample in read_samples(path):
            if sample.at < start:
                before = sample
            if start <= sample.at <= end:
                if last is None and sample.at > start:
                    if (sample.at - start).total_seconds() > 1.5 * conf["interval_seconds"]:
                        unknown.add("sample_gaps")
                    if before and (sample.at - before.at).total_seconds() <= 1.5 * before.interval:
                        binding(before)
                binding(sample)
                if last:
                    peak = max(peak, (sample.at - last).total_seconds())
                last = sample.at
                checks = sample.checks
                radar = checks.get("paper:radar", {})
                asof = radar.get("asof")
                local = sample.at.astimezone(NY)
                if radar.get("state") == "ok":
                    if (
                        type(asof) is int
                        and -1 <= int(sample.at.timestamp()) - asof <= 45 + conf["interval_seconds"]
                    ):
                        local = datetime.fromtimestamp(asof, NY)
                    else:
                        failed.add("clock")
                minute = local.hour * 60 + local.minute
                closing = calendar.get(local.date().isoformat(), 0)
                elapsed = minute - OPEN
                session = 0 <= elapsed and minute < closing
                if (
                    calendar
                    and local.date() >= start.astimezone(NY).date()
                    and radar.get("state") == "ok"
                    and (radar.get("regular") is not session or radar.get("close") != closing)
                ):
                    failed.add("clock")
                market = checks.get("market:fresh", {})
                ready = checks.get("service:finance-collector:ready", {})
                if market.get("scheduled_restart") or ready.get("scheduled_restart"):
                    reset_age = restart_age(local, conf)
                    allowed = market.get("restart_budget", IDLE_GRACE)
                    if type(allowed) is not int or not IDLE_GRACE <= allowed <= BACKFILL_CAP:
                        failed.add("collector_restart")
                        allowed = IDLE_GRACE
                    if (
                        session
                        or reset_age >= allowed
                        or (
                            reset_age >= IDLE_GRACE
                            and (
                                market.get("source_connected") is not True
                                or (restart_since and allowed > restart_budget)
                            )
                        )
                        or market.get("source") != "ib-realtime"
                        or not all(
                            item.get("state") == "skipped" and item.get("scheduled_restart") is True
                            for item in (market, ready)
                        )
                    ):
                        failed.add("collector_restart")
                    restart_budget = allowed
                    if restart_since is None:
                        restart_since = local.astimezone(timezone.utc) - timedelta(
                            seconds=reset_age
                        )
                elif restart_since is not None:
                    confirmed = market.get("source") == "ib-realtime" and (
                        market.get("state") == ready.get("state") == "ok"
                        or (
                            market.get("state") == ready.get("state") == "skipped"
                            and market.get("bar_pause") is True
                        )
                    )
                    if (
                        confirmed
                        and (sample.at - restart_since).total_seconds()
                        <= restart_budget + conf["interval_seconds"]
                        and not session
                    ):
                        recoveries += 1
                        longest_reset = max(
                            longest_reset, int((sample.at - restart_since).total_seconds())
                        )
                    else:
                        failed.add("collector_restart")
                    restart_since = None
                keys = list(CORE)
                if session and elapsed >= 6:
                    keys += ["paper:lines", "market:fresh", "service:finance-collector:ready"]
                    if checks.get("market:fresh", {}).get("source") != "ib-realtime":
                        failed.add("identity")
                    if radar.get("references_only", False) is not references_only:
                        failed.add("configuration_changed")
                    if elapsed >= 21 and not references_only:
                        keys.append("paper:factors")
                    if conf["paper_input"] == "minute":
                        keys.append("paper:input")
                    if scanner_requirement(conf, references_only):
                        keys.append("paper:scanners")
                    if conf["paper_theta"]:
                        keys.append("paper:theta")
                if closing and minute >= closing + 16 and conf["paper_input"] == "session":
                    keys.append("paper:input")
                observers.record(
                    sample, "paper:input" in keys, bool(restart_since is not None and not session)
                )
                for key in keys:
                    required[key] += 1
                    state = checks.get(key, {}).get("state")
                    if state == "failed":
                        errors[key] += 1
                    elif state != "ok":
                        missing[key] += 1
                for key in (
                    "market:fresh",
                    "service:finance-collector:ready",
                    "service:ib-gateway:ib-key",
                    "paper:lines",
                    "paper:scanners",
                    "paper:theta",
                    "paper:input",
                    "paper:factors",
                ):
                    if key not in keys and checks.get(key, {}).get("state") == "failed":
                        errors[key] += 1
                for token in checks.get("webhook:delivery", {}).get("acknowledged", []):
                    if re.fullmatch("[a-f0-9]{24}", token):
                        sent.add(token)
            if (
                sample.at > end
                and last
                and last < end
                and (sample.at - last).total_seconds() <= 1.5 * conf["interval_seconds"]
            ):
                binding(sample)
            yield sample

    summary, _, _ = summarize(stream(), start, end)
    threshold = conf["interval_seconds"] * 1.5
    tail = (end - last).total_seconds() if last else (end - start).total_seconds()
    gaps = [
        (a, b) for a, b in summary.missing if not (b == end and a == last and tail <= threshold)
    ]
    if not summary.samples or gaps or tail > threshold:
        unknown.add("sample_gaps")
    if restart_since is not None:
        failed.add("collector_restart")
    if errors:
        failed.add("required_failures")
    if missing:
        unknown.add("required_missing")
    if summary.samples:
        if len(summary.evidence_sources) != 1:
            failed.add("identity")
        else:
            actual = next(iter(summary.evidence_sources))
            if (
                actual[:2] != context[:2]
                or not re.fullmatch("[0-9a-f]{40}", actual[2] or "")
                or (context[2] and actual[2] != context[2])
            ):
                failed.add("identity")
    if summary.counts["webhook:delivery"]["failed"]:
        failed.add("webhook")
    coverage = observers.finish(failed, unknown)
    # Keep only fixed check names. Neither provider text nor raw alerts leave
    # the sampling process through this report.
    return {
        "samples": summary.samples,
        "observation": coverage,
        "scheduled_recoveries": recoveries,
        "longest_restart_seconds": longest_reset,
        "gaps": len(gaps),
        "tail_seconds": round(tail, 1),
        "gap_seconds": int(sum((b - a).total_seconds() for a, b in gaps)),
        "max_interval_seconds": round(peak, 1),
        "errors": dict(errors),
        "missing": dict(missing),
        "required": dict(required),
        "http_acks": len(sent),
        "webhook_samples": summary.counts["webhook:delivery"]["ok"],
        "backup_failures": summary.counts["backup:age"]["failed"],
        "incidents": [
            {"check": name, "since": iso(row.since), "last": iso(row.last), "state": row.outcome}
            for name, row in summary.incidents
            if name in required or name in observers.rows or name == "webhook:delivery"
        ][-30:],
    }


def build(root, conf, days, end=None):
    fixed = end is not None
    end = end or datetime.now(timezone.utc)
    start = end - timedelta(days=days)
    failed = set()
    unknown = set()
    data, profile = location(root)
    calendar = {}
    trial = None
    release = None
    radar = {}
    ledger = {}
    samples = {}
    if storage_check(root)["state"] != "ok":
        failed.add("storage")
    if not conf["paper_trial"]:
        unknown.add("trial_disabled")
    try:
        evidence, release = load_radar(root, data, profile, start, end)
        radar, calendar = radar_summary(evidence, start, end, conf, failed, unknown)
    except (*ERRORS, subprocess.SubprocessError):
        unknown.add("radar_unavailable")
    try:
        current, _ = ledger_checks(data, conf, epoch_ns(end) if fixed else None)
        if any(v["state"] != "ok" for v in current.values()):
            failed.add("current")
        ledger, trial = ledger_summary(
            data, start, end, conf, radar.get("days", []), calendar, failed, unknown
        )
    except ERRORS:
        unknown.add("ledger_unavailable")
    try:
        samples = sample_summary(
            root,
            conf,
            (profile, "ib", release),
            trial,
            calendar,
            start,
            end,
            failed,
            unknown,
            radar.get("references_only", False),
        )
    except ERRORS:
        unknown.add("samples_unavailable")
    if samples and samples["observation"]["accounts"]:
        coverage = samples["observation"]
        expected = ledger.get("orders", {}).get("account_expected")
        coverage["expected"] = expected
        if expected is None or coverage["confirmed"] != expected:
            unknown.add("no_account_receipts")
    if radar:
        quiet = []
        if not radar["references_only"]:
            quiet = [name for name, v in radar["rules"].items() if not v["emitted"]]
            if not radar["totals"]["up"] or not radar["totals"]["down"]:
                quiet.append("rapid")
        if radar["theta"]:
            quiet.extend(
                name for name in ("block", "sweep", "cluster") if not radar["prints"][name]
            )
        if quiet:
            unknown.add("quiet_rules")
    stability_reasons = unknown - {
        "no_fills",
        "no_account_receipts",
        "one_side",
        "quiet_rules",
        "scanner_quiet",
        "zero_dte",
        "no_live_targets",
        "waiting_session",
    }

    def verdict(lacking):
        return "failed" if failed else "insufficient" if lacking else "passed"

    return {
        "version": 1,
        "days": days,
        "from": iso(start),
        "through": iso(end),
        "input": conf["paper_input"],
        "result": verdict(unknown),
        "stability": verdict(stability_reasons),
        "failed": sorted(failed),
        "insufficient": sorted(unknown),
        "samples": samples,
        "radar": radar,
        "paper": ledger,
    }


def pct(a, b):
    return f"{100 * a / b:.1f}%" if b else "—"


def panels(report):
    samples = report["samples"]
    p = report["paper"]
    r = report["radar"]
    if samples:
        yield (
            "巡检",
            ["项目", "结果"],
            [
                ("采样数", samples["samples"]),
                ("计划重启后已恢复", samples["scheduled_recoveries"]),
                ("从计划重启到恢复最长耗时", str(samples["longest_restart_seconds"]) + " 秒"),
                ("最长采样间隔", str(samples["max_interval_seconds"]) + " 秒"),
                ("末次采样距窗口终点", str(samples["tail_seconds"]) + " 秒"),
                ("巡检断档", f"{samples['gaps']} 段，共 {samples['gap_seconds']} 秒"),
                ("备份时效异常", str(samples["backup_failures"]) + " 次采样"),
                (
                    "告警 HTTP 成功回执",
                    samples["http_acks"] if samples["webhook_samples"] else "未启用或不可用",
                ),
            ],
        )
        coverage = samples.get("observation", {})
        if coverage.get("probes"):
            yield (
                "账户与诊断覆盖" + ("及期权采集" if coverage.get("options") else ""),
                ["检查", "正常 / 应检", "失败", "缺失", "预热", "已恢复", "最长异常秒数"],
                [
                    (
                        key,
                        f"{row['ok']} / {row['samples']}",
                        row["failed"],
                        row["missing"],
                        row["warming"],
                        row["recovered"],
                        row["longest_seconds"],
                    )
                    for key, row in sorted(coverage["probes"].items())
                ],
            )
            yield (
                "核验证据",
                ["项目", "结果"],
                [
                    (
                        "期末已核验 / 应核验的 Paper 委托",
                        f"{coverage['confirmed']} / {coverage.get('expected') if coverage.get('expected') is not None else '—'}"
                        if coverage["accounts"]
                        else "未启用",
                    ),
                    (
                        "窗口内成功回读日志密文",
                        "已验证"
                        if coverage["verified"]
                        else "缺少回执"
                        if coverage["remote"]
                        else "未启用",
                    ),
                ],
            )
        if samples["errors"] or samples["missing"]:
            yield (
                "异常检查项",
                ["检查", "失败采样", "缺失或跳过"],
                [
                    (k, samples["errors"].get(k, 0), samples["missing"].get(k, 0))
                    for k in sorted(set(samples["errors"]) | set(samples["missing"]))
                ],
            )
    if p:
        frames, attempts, orders = p["frames"], p["attempts"], p["orders"]
        yield (
            "决策与执行",
            ["环节", "次数", "环节", "次数"],
            [
                ("已提交帧", frames.get("committed", 0), "无目标帧", frames.get("no_target", 0)),
                (
                    "实时按时输入",
                    frames.get("timely", 0),
                    "积压或离线输入",
                    frames.get("delayed_or_offline", 0),
                ),
                ("首次目标", frames.get("initial", 0), "重复目标", frames.get("repeat", 0)),
                ("增仓目标", frames.get("increase", 0), "减仓目标", frames.get("decrease", 0)),
                (
                    "已核目标",
                    frames.get("reconciled", 0),
                    "唯一目标",
                    frames.get("unique_targets", 0),
                ),
                (
                    "旧帧已被取代",
                    frames.get("superseded", 0),
                    "未核对的仓位变化",
                    frames.get("unchecked_changes", 0),
                ),
                (
                    "账户空闲复核",
                    attempts.get("verified", 0),
                    "空闲断连",
                    attempts.get("probe_offline", 0),
                ),
                ("休市等待检查", attempts.get("closed", 0), "执行中止", attempts.get("halted", 0)),
                (
                    "盘后短暂断连已恢复",
                    attempts.get("overnight_recovered", 0),
                    "收盘跳过目标帧",
                    frames.get("closed_skip", 0),
                ),
                ("完整买入", orders.get("buy", 0), "完整卖出", orders.get("sell", 0)),
                (
                    "跨窗成交",
                    orders.get("prior_window", 0),
                    "成功提交",
                    attempts.get("submitted", 0),
                ),
                (
                    "已核实时信号买入",
                    orders.get("verified_buy", 0),
                    "已核实时信号卖出",
                    orders.get("verified_sell", 0),
                ),
                (
                    "实时目标帧",
                    frames.get("live_target_frames", 0),
                    "未核成交",
                    orders.get("unverified_fills", 0),
                ),
                ("无需调仓", orders["unchanged"], "保留后未发送", orders["not_sent"]),
                (
                    "买入风控阻断",
                    orders.get("risk_blocked", 0),
                    "持仓金额超限",
                    orders.get("position_value_limit", 0),
                ),
                (
                    "买入次数已满",
                    orders.get("session_buy_count", 0),
                    "买入预算不足",
                    orders.get("session_buy_budget", 0),
                ),
                ("部分成交", orders["partial"], "零成交撤单", orders["cancelled"]),
                ("待确认，含窗口前", orders["unresolved_all_time"], "记录冲突", orders["invalid"]),
            ],
        )
    if p and p["halts"]:
        yield (
            "执行拦截原因",
            ["类别", "次数"],
            [(HALTS[k][0], n) for k, n in sorted(p["halts"].items())],
        )
    if not r:
        return
    static = r.get("references_only", False)
    if static:
        yield (
            "静态参考合约",
            ["停用项目", "验收状态"],
            [("扫描榜、盘中指标和盘后复盘", "未启用，未验证")],
        )
    t = r["totals"]
    yield (
        "数据覆盖",
        ["范围", "有效数", "应有数", "覆盖率"],
        [
            (label, t[key], t[denominator], pct(t[key], t[denominator]))
            for label, key, denominator in [
                ("盘中采样分钟", "observed", "expected"),
                ("IB 连接分钟", "ib", "expected"),
                ("行情池标的分钟", "live_slots", "selected_slots"),
                ("核心标的分钟", "live_core_slots", "core_slots"),
                *(
                    []
                    if static
                    else [
                        ("实时池分钟 RSI 就绪", "ready_slots", "live_slots"),
                        ("具备完整日内数据的标的日", "complete", "universe"),
                    ]
                ),
            ]
            + (
                [
                    ("期权流新鲜分钟", "flow_fresh", "expected"),
                    ("到期目录在线分钟", "directory", "expected"),
                    ("可匹配 1.5 秒盘口的成交", "fresh_books", "eligible_trades"),
                    ("可推断方向的成交", "signed_trades", "eligible_trades"),
                ]
                if r["theta"]
                else []
            )
            + (
                [
                    ("有日线 RSI 的分钟", "daily_ready", "expected"),
                    ("日线 RSI 候选池覆盖", "daily_ready_slots", "universe_slots"),
                ]
                if r["history"]
                else []
            )
        ],
    )
    if not static:
        yield (
            "现货信号",
            [
                "规则",
                "实时可计算",
                "实发",
                "复盘可计算",
                "复盘命中",
                "捕获",
                "漏捕",
                "捕获占比",
                "修订消失",
                "未复盘",
                "证据",
            ],
            [
                (
                    RULES[k],
                    v["live_checks"],
                    v["emitted"],
                    v["replay_checks"],
                    v["detected"],
                    v["captured"],
                    v["missed"],
                    pct(v["captured"], v["detected"]),
                    v["revised"],
                    v["unchecked_replay"],
                    LABELS[status(v["live_checks"], v["emitted"])],
                )
                for k, v in r["rules"].items()
            ],
        )
        yield (
            "三分钟异动",
            ["方向", "可计算标的分钟", "达到阈值的标的分钟", "证据"],
            [
                (label, t["measured"], t[key], LABELS[status(t["measured"], t[key])])
                for key, label in (("up", "上涨至少 1%"), ("down", "下跌至少 1%"))
            ],
        )
    if r["boards"]:
        yield (
            "IBKR 扫描榜",
            ["方向", "在线分钟", "非空分钟", "有实时报价的分钟", "证据"],
            [
                (
                    k,
                    v["active"],
                    v["nonempty"],
                    v["live"],
                    "有候选但无实时行情"
                    if v["nonempty"] and not v["live"]
                    else LABELS[status(v["active"], v["nonempty"])],
                )
                for k, v in r["boards"].items()
            ],
        )
    if r["theta"]:
        yield (
            "期权成交与异动",
            ["类别", "数量", "单位"],
            [
                ("已接收交易", t["trades"], "笔"),
                ("方向估算候选", t["eligible_trades"], "笔"),
                ("可用盘口", t["fresh_books"], "笔"),
                ("可推断方向", t["signed_trades"], "笔"),
                ("可用 0DTE 成交", t["zero_volume"], "张"),
                ("连接中断", t["interruptions"], "次"),
                ("迟到记录", t["late"], "笔"),
            ]
            + [(label, r["prints"][key], "去重告警") for key, label in PRINTS.items()],
        )
    yield (
        "盘后核对",
        ["项目", "数量", "单位"],
        [
            ("有部分数据", t["partial"], "标的日"),
            ("覆盖未知", t["unknown"], "标的日"),
            ("已补齐", t["backfilled"], "标的日"),
            ("补录未完成", t["backfill_errors"], "标的日"),
            ("扫描榜入池后捕获", t["via_scanner"], "次"),
            ("期权流入池后捕获", t["via_flow"], "次"),
            ("盘前筛选入池后捕获", t["via_premarket"], "次"),
        ],
    )
    yield (
        "逐日证据 · 纽约时间",
        [
            "日期",
            "采样分钟",
            "最大缺口",
            "行情覆盖",
            "核心覆盖",
            "按时输入",
            "实发",
            "漏捕",
            "完整成交",
            "复盘",
        ],
        [
            (
                day["day"],
                f"{day['observed']}/{day['expected']}",
                day["gap"],
                pct(day["live_slots"], day["selected_slots"]),
                pct(day["live_core_slots"], day["core_slots"]),
                f"{day['input']}/{day.get('input_expected', '—')}",
                day["emitted"],
                day["missed"],
                day["orders"],
                "停用"
                if static
                else "缺失"
                if not day["reviewed"]
                else "待补录"
                if day["provisional"]
                else "已记录",
            )
            for day in r["days"]
        ],
    )
    if samples and samples["incidents"]:
        yield (
            "最近 30 段异常 · UTC",
            ["检查项", "首次失败", "末次观察", "结果"],
            [(x["check"], x["since"], x["last"], x["state"]) for x in samples["incidents"]],
        )


NOTES = [
    "仅纳入常规交易时段完整落在窗口内的纽约交易日。分钟覆盖按常规时段，期权笔数与异动按采集交易日，可能含盘外记录。标的分钟按标的数逐分钟累加，存在连续命中。漏捕包含事后才补到的数据和行情池外标的。",
    "跨窗成交源自窗口前的目标，单列且不计入本期实时双向验收。触发证据分别取自雷达、决策和专用 Paper 账本。雷达发现不会直接发单。成交统计按本地预约时间归窗，状态取当前对账结果。",
    "HTTP 回执只证明通知端点接受请求。成交方向由盘口推算。此报告无法证明真实做市商仓位、实盘成交质量或策略盈利。",
]


def text_report(report):
    yield f"IBKR Paper 试跑 · {report['days']} 天"
    yield report["from"] + " 至 " + report["through"]
    yield "运行稳定性 " + LABELS[report["stability"]] + "    综合验证 " + LABELS[report["result"]]
    for group, label in (("failed", "失败"), ("insufficient", "待核实")):
        for issue in report[group]:
            yield f"• {label}　{MESSAGES[issue]}"
    for title, headers, rows in panels(report):
        yield "\n" + title
        yield " | ".join(headers)
        for row in rows:
            yield " | ".join(map(str, row))
    yield ""
    yield from NOTES


def html_report(report):
    yield """<!doctype html><html lang="zh-CN"><meta charset="utf-8">
    <meta name="viewport" content="width=device-width, initial-scale=1">
    <meta http-equiv="Content-Security-Policy" content="default-src 'none';style-src 'unsafe-inline'">
    <title>IBKR Paper · 试跑核验</title><style>
    :root{font:15px/1.65 system-ui,sans-serif;color:#183149;background:#f3f6f8;font-variant-numeric:tabular-nums}
    body{max-width:1140px;margin:auto;padding:28px 4vw 52px}header{background:#12344a;color:white;padding:1.6rem 2rem;border-radius:13px}
    h1{font-size:1.85rem;margin:.25rem 0}header small{color:#a5e3da;letter-spacing:.08em}header p{color:#d9e3ee;margin:.15rem 0}
    h2{font-size:1.16rem;margin:1.7rem 0 .5rem}article{display:flex;flex-wrap:wrap;gap:1rem;padding-top:1rem}
    section{flex:1;min-width:130px;padding:1rem 1.2rem;background:white;border:1px solid #dae2ea;border-radius:10px}
    section strong{display:block;font-size:1.65rem}.passed{color:#036647}.failed{color:#ad273d}.insufficient{color:#905109}
    div{background:white;overflow:auto;border-radius:9px;border:1px solid #dae2ea}table{width:100%;border-collapse:collapse;white-space:nowrap}
    th,td{padding:.57rem .88rem;text-align:right}th{background:#e2edf1;color:#214c61;font-size:.91rem}td:first-child,th:first-child{text-align:left}
    tbody tr+tr{border-top:1px solid #ebeff2}tbody tr:hover{background:#f0f7f9}li{padding:.18rem 0}footer{color:#435c6e;margin-top:2rem}
    @media print{body{padding:0}div{overflow:visible}table{font-size:9pt}th,td{padding:3px}tr,section{break-inside:avoid}h2{break-after:avoid}}
    </style><body><header><small>FERTILE　/　IBKR PAPER</small>"""
    yield f"<h1>{report['days']} 天试跑核验</h1><p>{escape(report['from'])} 至 {escape(report['through'])}</p></header><article>"
    for group, label in (("stability", "运行稳定性"), ("result", "综合验证")):
        v = report[group]
        yield f'<section>{label}<strong class="{v}">{LABELS[v]}</strong></section>'
    if report["radar"]:
        values = report["radar"]["totals"]
        yield f"<section>实时报价覆盖<strong>{pct(values['live_slots'], values['selected_slots'])}</strong></section>"
    if report["paper"]:
        yield f"<section>完整 Paper 成交<strong>{report['paper']['orders']['full']}</strong></section>"
    yield "</article>"
    for group, label in (("failed", "需处理"), ("insufficient", "仍需证据")):
        if report[group]:
            yield f'<h2 class="{group}">{label}</h2><ul>'
            for issue in report[group]:
                yield f"<li>{escape(MESSAGES[issue])}</li>"
            yield "</ul>"
    for title, headers, rows in panels(report):
        yield f"<h2>{escape(title)}</h2><div><table><thead><tr>"
        yield "".join(f'<th scope="col">{escape(x)}</th>' for x in headers)
        yield "</tr></thead><tbody>"
        for row in rows:
            yield "<tr>" + "".join(f"<td>{escape(str(v))}</td>" for v in row) + "</tr>"
        yield "</tbody></table></div>"
    yield "<footer>" + "".join(f"<p>{escape(x)}</p>" for x in NOTES) + "</footer></body></html>"


def main():
    parser = argparse.ArgumentParser(
        description="只读核验截至当前时刻的 IBKR Paper 试跑", allow_abbrev=False
    )
    parser.add_argument("--days", type=int, default=30, help="连续自然日数，范围 1 至 60")
    parser.add_argument("--format", choices=("text", "html", "json"), default="text")
    parser.add_argument(
        "--check-storage", action="store_true", help="仅核对当前实例的 Drive 备份设置"
    )
    args = parser.parse_args()
    if not 1 <= args.days <= 60:
        parser.error("天数应在 1 与 60 之间")
    try:
        root = resolve_root()
        if not root.is_absolute():
            raise ValueError("invalid root")
        if args.check_storage:
            if not root.is_dir():
                raise ValueError("missing root")
            ok = storage_check(root)["state"] == "ok"
            if args.format == "json":
                print(json.dumps({"storage": "passed" if ok else "failed"}))
            else:
                print(
                    "未发现已配置的私人 Drive。请另查独立备份任务。" if ok else MESSAGES["storage"]
                )
            return 0 if ok else 1
        report = build(root, healthwatch.settings(root), args.days)
        if args.format == "json":
            print(json.dumps(report, ensure_ascii=False, sort_keys=True))
        else:
            print("\n".join((html_report if args.format == "html" else text_report)(report)))
        return {"passed": 0, "failed": 1, "insufficient": 2}[report["result"]]
    except (ValueError, RuntimeError, OSError, TypeError, KeyError, healthwatch.yaml.YAMLError):
        print("无法读取本机试跑环境，请核对部署路径、IB 来源与巡检配置。", file=sys.stderr)
        return 3


if __name__ == "__main__":
    raise SystemExit(main())
