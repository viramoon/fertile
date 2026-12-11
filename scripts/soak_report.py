#!/usr/bin/env python3
"""Summarize healthwatch JSONL evidence without extrapolating past observed samples."""

import argparse
from collections import Counter, defaultdict
from dataclasses import dataclass, field
from datetime import datetime, timezone
from html import escape
import json
import math
import os
from pathlib import Path
import sys
import tempfile


def timestamp(value):
    at = datetime.fromisoformat(value.replace("Z", "+00:00"))
    if at.tzinfo is None:
        raise ValueError("时间戳必须包含时区")
    return at.astimezone(timezone.utc)


def iso(at):
    return at.isoformat().replace("+00:00", "Z")


def cell(value):
    return escape(" ".join(str(value).splitlines()), quote=False).replace("|", r"\|")


def seconds(value):
    return f"{value:.3f}".rstrip("0").rstrip(".")


def rows(path):
    with path.open(encoding="utf-8") as source:
        for line, raw in enumerate(source, 1):
            try:
                row = json.loads(raw)
                at = timestamp(row["timestamp"])
                if at > datetime.now(timezone.utc):
                    raise ValueError("日志时间在当前 UTC 之后")
                yield at, row
            except (AttributeError, KeyError, ValueError, TypeError) as exc:
                raise ValueError(f"{path} 第 {line} 行有误：{exc}") from exc


@dataclass
class Sample:
    at: datetime
    interval: float
    checks: dict
    context: tuple


def read_samples(path):
    for at, row in rows(path):
        interval = row.get("interval_seconds")
        if type(interval) not in (int, float) or not math.isfinite(interval) or interval <= 0:
            raise ValueError(f"{iso(at)} 的巡检间隔无效")
        checks = row.get("checks")
        if not isinstance(checks, dict) or not checks:
            raise ValueError(f"{iso(at)} 缺少巡检项")
        for name, item in checks.items():
            if not isinstance(item, dict) or item.get("state") not in ("ok", "failed", "skipped"):
                raise ValueError(f"{iso(at)} 的 {name} 状态无效")
        context = tuple(row.get(k) for k in ("profile", "market_source", "release"))
        if any(v is not None and not isinstance(v, str) for v in context):
            raise ValueError(f"{iso(at)} 的运行配置标识无效")
        yield Sample(at, interval, checks, context)


@dataclass
class SourcePeriod:
    context: tuple
    first: datetime
    last: datetime
    count: int = 1


@dataclass
class Incident:
    since: datetime
    last: datetime
    outcome: str


@dataclass
class Summary:
    samples: int = 0
    counts: dict = field(default_factory=lambda: defaultdict(Counter))
    notes: dict = field(default_factory=lambda: defaultdict(set))
    intervals: set = field(default_factory=set)
    sources: list[SourcePeriod] = field(default_factory=list)
    evidence_sources: set = field(default_factory=set)
    boundary_sources: list = field(default_factory=list)
    missing: list = field(default_factory=list)
    incidents: list = field(default_factory=list)
    max_age: tuple | None = None
    age_count: int = 0

    def record_sample(self, sample):
        self.samples += 1
        self.intervals.add(sample.interval)
        self.evidence_sources.add(sample.context)
        if self.sources and self.sources[-1].context == sample.context:
            self.sources[-1].last = sample.at
            self.sources[-1].count += 1
        else:
            self.sources.append(SourcePeriod(sample.context, sample.at, sample.at))
        for name, item in sample.checks.items():
            state = item["state"]
            self.counts[name][state] += 1
            if state == "skipped":
                self.notes[name].add(cell(item.get("detail", "")))
        probe = sample.checks.get("market:fresh", {})
        age = probe.get("max_age_seconds")
        if age is not None and probe.get("state") != "skipped":
            if type(age) not in (int, float) or not math.isfinite(age) or age < 0:
                raise ValueError(f"{iso(sample.at)} 的行情年龄无效")
            self.age_count += 1
            if self.max_age is None or age >= self.max_age[0]:
                self.max_age = (age, sample.at)


def summarize(samples, start, end):
    result = Summary()
    previous = None
    cursor = start
    active = {}
    for sample in samples:
        if start is None:
            start = cursor = sample.at
        if previous is not None:
            if previous.at >= sample.at:
                raise ValueError(f"采样记录重复或时间倒退：{iso(sample.at)}")
            late = (sample.at - previous.at).total_seconds() > 1.5 * previous.interval
            left = max(start, previous.at)
            right = min(end, sample.at) if end is not None else sample.at
            if left < right and not late:
                if cursor < left:
                    result.missing.append((cursor, left))
                cursor = right
                result.evidence_sources.update((previous.context, sample.context))
                if previous.at < start:
                    result.boundary_sources.append((previous.at, previous.context))
                if end is not None and sample.at > end:
                    result.boundary_sources.append((sample.at, sample.context))
            if previous.at < start <= sample.at:
                for name in previous.checks:
                    result.counts.setdefault(name, Counter())
        else:
            late = False

        # The next sample can bracket the end for coverage, but cannot establish recovery.
        if end is not None and sample.at > end:
            break
        if previous is not None:
            for name in list(active):
                state = sample.checks.get(name, {}).get("state")
                if late or state != "failed":
                    since = active.pop(name)
                    if late or state in (None, "skipped"):
                        last, outcome = previous.at, "观测中断，恢复未知"
                    else:
                        last, outcome = sample.at, "已恢复"
                    if last >= start:
                        result.incidents.append((name, Incident(since, last, outcome)))
        for name, item in sample.checks.items():
            if item["state"] == "failed":
                active.setdefault(name, sample.at)
        if sample.at >= start:
            result.record_sample(sample)
        previous = sample

    if previous is not None:
        if end is None:
            end = previous.at
        if previous.at < start:
            for name in previous.checks:
                result.counts.setdefault(name, Counter())
        else:
            for name, since in active.items():
                result.incidents.append((name, Incident(since, previous.at, "末次采样仍失败")))
    if start is None or end is None:
        raise ValueError("零条样本，无法推断观察窗口；可指定 --start 和 --end 输出缺测报告")
    if end < start:
        raise ValueError("观察终点早于起点")
    if cursor < end:
        result.missing.append((cursor, end))
    for tally in result.counts.values():
        tally["missing"] = result.samples - tally.total()
    return result, start, end


def render(summary, alerts, start, end, hours, label, require_single_source):
    missing = summary.missing
    duration = (end - start).total_seconds()
    uncovered = sum((right - left).total_seconds() for left, right in missing)
    observed = duration - uncovered
    counts = summary.counts
    names = sorted(counts)
    valid = any(c["ok"] + c["failed"] for c in counts.values())
    continuous = valid and not missing and all(c["missing"] == 0 for c in counts.values())
    duration_met = continuous and observed >= hours * 3600
    sources = summary.evidence_sources
    if not summary.samples:
        source_status = "窗口内没有样本"
    elif len(sources) != 1:
        source_status = f"覆盖证据来自 {len(sources)} 组运行配置"
    else:
        fields = ("profile", "market_source", "release")
        absent = [
            field
            for field, value in zip(fields, next(iter(sources)))
            if not value or not value.strip()
        ]
        source_status = "未记录 " + "、".join(absent) if absent else ""
    complete = duration_met and (not require_single_source or not source_status)
    periods = sorted(summary.intervals)
    lines = [
        "# 健康巡检观察报告",
        "",
        f"运行环境：{cell(label)}。时间均为 UTC。",
        "",
        f"- 报告窗口：{iso(start)} 至 {iso(end)}。",
        f"- 窗内样本：{summary.samples}。"
        + (
            f"首个 {iso(summary.sources[0].first)}，末个 {iso(summary.sources[-1].last)}。"
            if summary.samples
            else ""
        ),
        f"- 配置采样周期（秒）：{', '.join(seconds(p) for p in periods) or '无样本'}。",
        f"- 相邻实测样本覆盖 {seconds(observed)} 秒，窗口共 {seconds(duration)} 秒。"
        f"缺口 {len(missing)} 段，共 {seconds(uncovered)} 秒。",
        f"- 连续 {hours:g} 小时采样门禁：{'通过' if duration_met else '未达到'}。"
        "已跳过的探针不计作可用。业务是否成功请查看各探针结果。",
    ]
    if require_single_source:
        lines.append(
            f"- 单一部署来源门禁：{f'未达到（{source_status}）' if source_status else '通过'}。"
            "覆盖证据须具有同一组已记录的 profile、行情源和 release，含用于覆盖窗口边缘的相邻样本。"
        )
        for at, context in summary.boundary_sources:
            labels = ("profile", "行情源", "release")
            fields = "，".join(
                f"{key}={cell(value) if value else '未记录'}" for key, value in zip(labels, context)
            )
            lines.append(f"- 参与覆盖的窗外样本：{iso(at)}，{fields}。")
    if hours != 24:
        enough = continuous and observed >= 86400
        lines.append(f"- 24 小时采样覆盖：{'达到' if enough else '未达到'}。")
    lines.extend(
        [
            "",
            "## 采样来源",
            "",
            "下表来自巡检样本记录的 profile、行情源及发布标识。空值表示未记录。",
            "",
        ]
    )
    if summary.sources:
        contexts = {s.context for s in summary.sources}
        if len(contexts) > 1:
            lines.append(
                f"窗口含 {len(contexts)} 组运行配置。各段分别列出，不能作为单版本或单一行情源的连续证据。"
            )
            lines.append("")
        lines.extend(
            [
                "| 首个样本 | 末个样本 | profile | 行情源 | release | 样本数 |",
                "| --- | --- | --- | --- | --- | ---: |",
            ]
        )
        for period in summary.sources:
            fields = " | ".join(cell(v) if v else "未记录" for v in period.context)
            lines.append(
                f"| {iso(period.first)} | {iso(period.last)} | {fields} | {period.count} |"
            )
    else:
        lines.append("没有可标记来源的样本。")
    lines.extend(
        [
            "",
            "## 各巡检项可用率",
            "",
            "按成功样本占实测样本（成功与失败）计算。缺测表示该轮缺少此项，"
            "跳过表示该轮巡检主动标记为 skipped。",
            "",
            "| 巡检项 | 成功 | 失败 | 跳过 | 缺测 | 实测可用率 | 跳过原因 |",
            "| --- | ---: | ---: | ---: | ---: | ---: | --- |",
        ]
    )
    for name in names:
        tally = counts[name]
        measured = tally["ok"] + tally["failed"]
        rate = f"{100 * tally['ok'] / measured:.2f}%" if measured else "无实测"
        notes = sorted(summary.notes.get(name, ()))
        lines.append(
            f"| {cell(name)} | {tally['ok']} | {tally['failed']} | "
            f"{tally['skipped']} | {tally['missing']} | {rate} | {'；'.join(notes)} |"
        )
    if not names:
        lines.append("| 无样本 | 0 | 0 | 0 | 0 | 无实测 | |")

    lines.extend(["", "## 行情新鲜度", ""])
    if summary.max_age is not None:
        age, at = summary.max_age
        lines.append(
            f"最大实测行情年龄 {seconds(age)} 秒，采样时间 {iso(at)}。"
            f"共 {summary.age_count} 轮返回行情年龄。"
        )
    else:
        lines.append("窗口内没有可用的行情年龄样本。")

    lines.extend(
        [
            "",
            "## 断线与恢复",
            "",
            "相邻失败样本归为一次可观测故障段。耗时从首次失败样本算到首次恢复样本。"
            "缺测、跳过或采样断档会切断故障段，不能推出缺口内的恢复时刻。",
            "",
        ]
    )
    incidents = summary.incidents
    lines.append(f"窗口涉及 {len(incidents)} 个探针故障段。")
    if incidents:
        totals = Counter(name for name, _ in incidents)
        lines.append(
            "各项故障段数："
            + "；".join(f"{cell(k)} {n} 次" for k, n in sorted(totals.items()))
            + "。"
        )
        lines.extend(
            [
                "",
                "| 巡检项 | 首次观测失败 | 末次失败或首次恢复 | 结果 | 实测恢复耗时（秒） |",
                "| --- | --- | --- | --- | ---: |",
            ]
        )
        for name, i in sorted(incidents, key=lambda pair: (pair[1].since, pair[0])):
            elapsed = seconds((i.last - i.since).total_seconds()) if i.outcome == "已恢复" else "—"
            prefix = "（窗前已失败）" if i.since < start else ""
            lines.append(
                f"| {cell(name)} | {iso(i.since)}{prefix} | {iso(i.last)} | "
                f"{i.outcome} | {elapsed} |"
            )

    lines.extend(
        [
            "",
            "## 采样缺口",
            "",
            "间隔超过前一轮设定周期的 1.5 倍时，两端之间整段标为缺测。"
            "首个或末个记录以外的时间也计入缺口。",
            "",
        ]
    )
    if missing:
        lines.extend(["| 起点 | 终点 | 秒 |", "| --- | --- | ---: |"])
        for left, right in missing:
            lines.append(
                f"| {iso(left)} | {iso(right)} | {seconds((right - left).total_seconds())} |"
            )
    else:
        lines.append("窗口内没有采样断档。" if summary.samples else "没有采样记录可供判断。")

    lines.extend(["", "## 实际告警", ""])
    has_alerts = False
    for at, row in alerts:
        if not has_alerts:
            lines.extend(["| UTC | 巡检项 | 事件 | 详情 |", "| --- | --- | --- | --- |"])
            has_alerts = True
        lines.append(
            f"| {iso(at)} | {cell(row['check'])} | {cell(row['event'])} | "
            f"{cell(row.get('detail', ''))} |"
        )
    if not has_alerts:
        lines.append("指定告警日志在窗口内没有记录。")
    return "\n".join(lines) + "\n", complete


def main():
    cli = argparse.ArgumentParser(description=__doc__)
    cli.add_argument("--samples", required=True, type=Path)
    cli.add_argument("--alerts", required=True, type=Path)
    cli.add_argument("--output", required=True, type=Path)
    cli.add_argument("--start", type=timestamp)
    cli.add_argument("--end", type=timestamp)
    cli.add_argument(
        "--require-hours",
        type=float,
        help="指定连续采样门限，未达到仍写报告并返回 1（默认只报告 24 小时进度）",
    )
    cli.add_argument(
        "--require-single-source",
        action="store_true",
        help="同一 profile、行情源及发布标识的连续观察；未指定 --require-hours 时要求 24 小时",
    )
    cli.add_argument("--label", default="未指定")
    args = cli.parse_args()
    hours = args.require_hours if args.require_hours is not None else 24
    if not math.isfinite(hours) or hours <= 0:
        cli.error("--require-hours 必须为正有限数")
    try:
        if args.output.resolve() in (args.samples.resolve(), args.alerts.resolve()):
            raise ValueError("报告不能覆盖观测日志")
        summary, start, end = summarize(read_samples(args.samples), args.start, args.end)
        alerts = ((at, row) for at, row in rows(args.alerts) if start <= at <= end)
        report, complete = render(
            summary, alerts, start, end, hours, args.label, args.require_single_source
        )
        args.output.parent.mkdir(parents=True, exist_ok=True)
        with tempfile.NamedTemporaryFile(
            mode="w", encoding="utf-8", dir=args.output.parent, delete=False
        ) as out:
            temp = Path(out.name)
            try:
                out.write(report)
                out.flush()
                os.fsync(out.fileno())
                os.replace(temp, args.output)
            finally:
                temp.unlink(missing_ok=True)
    except (OSError, ValueError, KeyError, TypeError) as exc:
        print(f"观察报告生成失败：{exc}", file=sys.stderr)
        return 2
    gate = "采样与来源门禁" if args.require_single_source else "采样门禁"
    print(f"{args.output} · {hours:g}h {gate}：{'通过' if complete else '未达到'}")
    return int((args.require_hours is not None or args.require_single_source) and not complete)


if __name__ == "__main__":
    sys.exit(main())
