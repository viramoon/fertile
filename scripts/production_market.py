"""Private market configuration and evidence queries. No provider I/O on a lookup."""

from contextlib import closing
from datetime import date, datetime, timedelta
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
    eq_mini_mode="off",
    eq_mini_start="",
    eq_mini_end="",
    eq_mini_end_mode="continuous",
    eq_daily=False,
    eq_daily_start="",
    eq_daily_end="",
    eq_daily_end_mode="continuous",
    eq_live=False,
    eq_l1=False,
    eq_tick_trades_mode="off",
    eq_tick_mbp1_mode="off",
    eq_unmetered=False,
    eq_start="",
    eq_definitions="",
    eq_official=False,
    eq_cross_device=False,
    eq_hosted_colab=False,
    references_only=False,
)
MINI_MODES = ("off", "live_only", "history_only", "live_and_history")
END_MODES = ("continuous", "fixed")
TICK_MODES = ("off", "live", "history", "live_and_history")
SUPPORTED_TICK_MODES = ("off", "live")
UNSUPPORTED_HISTORY_TICK_MODES = ("history", "live_and_history")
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


def effective_mini_mode(cfg) -> str:
    """Resolve MINI 4-way mode from explicit field or v1.1.1 legacy booleans."""
    if cfg.get("eq_mini_live_only") and cfg.get("eq_mini", True):
        return "live_only"
    raw = cfg.get("eq_mini_mode", "")
    if isinstance(raw, str) and raw in MINI_MODES and (raw != "off" or not cfg.get("eq_mini")):
        return raw
    if not cfg.get("eq_mini"):
        return "off"
    if cfg.get("eq_live"):
        start = cfg.get("eq_mini_start") or cfg.get("eq_start")
        return "live_and_history" if start else "live_only"
    return "history_only"


def upgrade_equity_fields(cfg: dict) -> dict:
    """Smoothly migrate v1.1.1 shared eq_start and booleans without inventing end dates or Tick."""
    out = dict(cfg)
    mode = out.get("eq_mini_mode", "")
    if out.get("eq_mini_live_only") and not out.get("eq_live"):
        # Preserve invalid legacy combo so validate() explicitly rejects it.
        return out
    if out.get("eq_mini_live_only") and out.get("eq_mini"):
        out["eq_mini_mode"] = "live_only"
        mode = "live_only"
    elif mode in MINI_MODES and (mode != "off" or not out.get("eq_mini")):
        out["eq_mini"] = mode != "off"
        out["eq_live"] = mode in ("live_only", "live_and_history")
        out["eq_mini_live_only"] = mode == "live_only"
    else:
        mode = effective_mini_mode(out)
        out["eq_mini_mode"] = mode

    # Migrate legacy shared eq_start only for products that actually have history enabled.
    legacy_start = out.get("eq_start", "")
    if (
        isinstance(legacy_start, str)
        and legacy_start
        and not out.get("eq_mini_start")
        and mode in ("history_only", "live_and_history")
    ):
        # When shared with SUMMARY daily (e.g. 2018-01-01), clamp MINI start to MINI earliest (2023-03-28);
        # when MINI-only, keep raw date so explicit pre-2023-03-28 invalid submissions are still rejected!
        if out.get("eq_daily") and legacy_start < PRODUCTS["mini"][2]:
            out["eq_mini_start"] = PRODUCTS["mini"][2]
        else:
            out["eq_mini_start"] = legacy_start
    if (
        isinstance(legacy_start, str)
        and legacy_start
        and not out.get("eq_daily_start")
        and out.get("eq_daily")
    ):
        out["eq_daily_start"] = legacy_start

    # Migrate legacy eq_l1 to MBP-1 live without enabling Trades or inventing history ticks.
    out.setdefault("eq_tick_trades_mode", "off")
    mbp1 = out.get("eq_tick_mbp1_mode", "off")
    if mbp1 == "off" and out.get("eq_l1") and "eq_tick_mbp1_mode" not in cfg:
        out["eq_tick_mbp1_mode"] = "live"
        mbp1 = "live"
    elif mbp1 in ("live", "live_and_history"):
        out["eq_l1"] = True
    elif mbp1 in ("off", "history") and "eq_tick_mbp1_mode" in cfg:
        out["eq_l1"] = False
    out.setdefault("eq_tick_mbp1_mode", mbp1)

    if not out.get("eq_mini_end"):
        out.setdefault("eq_mini_end_mode", "continuous")
    if not out.get("eq_daily_end"):
        out.setdefault("eq_daily_end_mode", "continuous")
    return out


def selected(cfg):
    mode = effective_mini_mode(cfg)
    trades_mode = cfg.get("eq_tick_trades_mode", "off")
    mbp1_mode = cfg.get("eq_tick_mbp1_mode", "live" if cfg.get("eq_l1") else "off")
    result = []
    if mode != "off" or trades_mode != "off" or mbp1_mode != "off" or cfg.get("eq_l1"):
        result.append("mini")
    if cfg.get("eq_daily"):
        result.append("daily")
    return result


def history_ranges(cfg) -> dict[str, dict[str, str | None]]:
    """Per-product effective history windows (never mutates user-configured start/end dates)."""
    ranges: dict[str, dict[str, str | None]] = {}
    mode = effective_mini_mode(cfg)
    if mode in ("history_only", "live_and_history"):
        user_start = cfg.get("eq_mini_start") or cfg.get("eq_start") or ""
        if user_start:
            end_mode = cfg.get("eq_mini_end_mode", "continuous")
            user_end = cfg.get("eq_mini_end", "") if end_mode == "fixed" else ""
            ranges["mini"] = {
                "user_start": user_start,
                "effective_start": max(user_start, PRODUCTS["mini"][2]),
                "end_mode": end_mode,
                "user_end": user_end or None,
                "effective_end": user_end or None,
            }
    if cfg.get("eq_daily"):
        user_start = cfg.get("eq_daily_start") or cfg.get("eq_start") or ""
        if user_start:
            end_mode = cfg.get("eq_daily_end_mode", "continuous")
            user_end = cfg.get("eq_daily_end", "") if end_mode == "fixed" else ""
            ranges["daily"] = {
                "user_start": user_start,
                "effective_start": max(user_start, PRODUCTS["daily"][2]),
                "end_mode": end_mode,
                "user_end": user_end or None,
                "effective_end": user_end or None,
            }
    return ranges


def history_starts(cfg):
    """Historical grants are narrower than the set of locally archived feeds."""
    return {alias: info["effective_start"] for alias, info in history_ranges(cfg).items()}


def detect_legacy_history_ticks(raw_cfg: object) -> list[dict[str, str]]:
    """Detect unsupported legacy historical Trades/MBP-1 modes so migration surfaces explicit notices."""
    if not isinstance(raw_cfg, dict):
        return []
    notices: list[dict[str, str]] = []
    for key, label in (
        ("eq_tick_trades_mode", "逐笔成交（Trades）"),
        ("eq_tick_mbp1_mode", "事件级一档盘口（MBP-1）"),
    ):
        val = raw_cfg.get(key)
        if val in UNSUPPORTED_HISTORY_TICK_MODES:
            downgraded = "live" if val == "live_and_history" else "off"
            notices.append(
                {
                    "field": key,
                    "label": label,
                    "previous_mode": str(val),
                    "effective_mode": downgraded,
                    "reason": (
                        f"旧配置中的 {label} 模式「{val}」包含历史逐笔/盘口回补，"
                        f"当前适配器暂不支持历史逐笔/盘口回补，已安全降级为「{downgraded}」。"
                    ),
                }
            )
    return notices


def downgrade_legacy_history_ticks(cfg: dict) -> dict:
    """Safely downgrade persisted legacy historical Tick modes without silently discarding live streams."""
    out = dict(cfg)
    changed = False
    for key in ("eq_tick_trades_mode", "eq_tick_mbp1_mode"):
        val = out.get(key)
        if val == "history":
            out[key] = "off"
            changed = True
        elif val == "live_and_history":
            out[key] = "live"
            changed = True
    if changed:
        out["eq_l1"] = out.get("eq_tick_mbp1_mode") == "live"
    profiles = out.get("source_profiles")
    if isinstance(profiles, dict):
        eq_prof = profiles.get("equity")
        if isinstance(eq_prof, dict):
            db_prof = eq_prof.get("databento")
            if isinstance(db_prof, dict) and isinstance(db_prof.get("ticks"), dict):
                ticks = dict(db_prof["ticks"])
                for tk in ("trades", "mbp1"):
                    if ticks.get(tk) == "history":
                        ticks[tk] = "off"
                    elif ticks.get(tk) == "live_and_history":
                        ticks[tk] = "live"
                db_prof = {**db_prof, "ticks": ticks}
                eq_prof = {**eq_prof, "databento": db_prof}
                out["source_profiles"] = {**profiles, "equity": eq_prof}
    return out


def equity_collection_plan(
    cfg,
    ledger: Path | None = None,
    *,
    cost_estimator=None,
    legacy_tick_notices: list[dict[str, str]] | None = None,
) -> dict:
    """Compute pre-save & runtime equity collection plan without mutating user settings."""
    mode = effective_mini_mode(cfg)
    today = str(market_day())
    ranges = history_ranges(cfg)
    ingested: dict[str, str | None] = {"mini": None, "daily": None}
    if ledger is not None and (ledger / "databento-v1.sqlite").is_file():
        from production_status import _connect_readonly

        try:
            with closing(_connect_readonly(ledger / "databento-v1.sqlite")) as db:
                for alias in ("mini", "daily"):
                    row = db.execute(
                        "SELECT max(day) FROM received WHERE feed=? AND actual>0",
                        (feed_id(cfg, alias),),
                    ).fetchone()
                    if row and row[0]:
                        ingested[alias] = str(row[0])
        except (OSError, sqlite3.Error, ValueError):
            pass

    def _cost_check(alias: str, has_history: bool) -> dict:
        if not has_history:
            return {"required": False, "status": "not_applicable", "backfill_blocked": False}
        if cost_estimator is None:
            return {
                "required": True,
                "status": "verified_zero_required_at_runtime",
                "backfill_blocked": False,
                "live_affected": False,
                "note": "回补前自动核验零费用（unmetered_only）；估价非零或无法核实时仅阻止该产品历史回补，不影响实时流。",
            }
        try:
            est = cost_estimator(alias, ranges[alias])
        except Exception:
            return {
                "required": True,
                "status": "unverifiable",
                "backfill_blocked": True,
                "live_affected": False,
                "reason": "费用无法核实，已阻止该产品历史回补（实时流不受影响）。",
            }
        if est is None or not isinstance(est, dict) or est.get("verifiable") is False:
            return {
                "required": True,
                "status": "unverifiable",
                "backfill_blocked": True,
                "live_affected": False,
                "reason": "费用无法核实，已阻止该产品历史回补（实时流不受影响）。",
            }
        cost_val = est.get("estimated_cost_usd", 0)
        if cost_val != 0:
            return {
                "required": True,
                "status": "nonzero_cost",
                "estimated_cost_usd": str(cost_val),
                "backfill_blocked": True,
                "live_affected": False,
                "reason": "估价非零，已阻止该产品历史回补（不替用户接受费用，实时流不受影响）。",
            }
        return {
            "required": True,
            "status": "zero_cost_verified",
            "estimated_cost_usd": "0",
            "backfill_blocked": False,
            "live_affected": False,
        }

    mini_hist = "mini" in ranges
    daily_hist = "daily" in ranges
    mini_live = mode in ("live_only", "live_and_history")
    trades_mode = cfg.get("eq_tick_trades_mode", "off")
    mbp1_mode = cfg.get("eq_tick_mbp1_mode", "live" if cfg.get("eq_l1") else "off")
    trades_live = trades_mode == "live"
    mbp1_live = mbp1_mode == "live"
    live_schemas: list[str] = []
    if mini_live:
        live_schemas.append("ohlcv-1m")
    if mbp1_live:
        live_schemas.append("mbp-1")
    if trades_live:
        live_schemas.append("trades")
    return {
        "enabled": bool(cfg.get("databento")),
        "live_schemas": live_schemas,
        "history_schemas": [
            *(["ohlcv-1m"] if mini_hist else []),
            *(["ohlcv-1d"] if daily_hist else []),
        ],
        "mini": {
            "mode": mode,
            "live": mini_live,
            "history": mini_hist,
            "user_start": cfg.get("eq_mini_start") or (cfg.get("eq_start") if mini_hist else ""),
            "user_end_mode": cfg.get("eq_mini_end_mode", "continuous"),
            "user_end": cfg.get("eq_mini_end", ""),
            "requestable_start": ranges["mini"]["effective_start"] if mini_hist else None,
            "requestable_end": (ranges["mini"]["effective_end"] or today) if mini_hist else None,
            "ingested_latest_day": ingested["mini"],
            "cost_check": _cost_check("mini", mini_hist),
        },
        "daily": {
            "enabled": bool(cfg.get("eq_daily")),
            "history": daily_hist,
            "user_start": cfg.get("eq_daily_start") or (cfg.get("eq_start") if daily_hist else ""),
            "user_end_mode": cfg.get("eq_daily_end_mode", "continuous"),
            "user_end": cfg.get("eq_daily_end", ""),
            "requestable_start": ranges["daily"]["effective_start"] if daily_hist else None,
            "requestable_end": (ranges["daily"]["effective_end"] or today) if daily_hist else None,
            "ingested_latest_day": ingested["daily"],
            "cost_check": _cost_check("daily", daily_hist),
        },
        "ticks": {
            "trades": {
                "mode": trades_mode,
                "data_type": "trades",
                "label": "逐笔成交（Trades）",
                "live_supported": True,
                "history_supported": False,
                "supported_modes": list(SUPPORTED_TICK_MODES),
                "unsupported_modes": list(UNSUPPORTED_HISTORY_TICK_MODES),
                "supported_by_adapter": trades_mode in SUPPORTED_TICK_MODES,
                "substitutable_by_mbp1": False,
                "status": (
                    "live_available"
                    if trades_mode == "live"
                    else ("off" if trades_mode == "off" else "history_unsupported")
                ),
                "note": "实时逐笔成交（Trades）可用，独立于 MBP-1 且互不替代；当前适配器暂不支持历史逐笔/盘口回补。",
            },
            "mbp1": {
                "mode": mbp1_mode,
                "data_type": "mbp-1",
                "label": "事件级一档盘口（MBP-1）",
                "live_supported": True,
                "history_supported": False,
                "supported_modes": list(SUPPORTED_TICK_MODES),
                "unsupported_modes": list(UNSUPPORTED_HISTORY_TICK_MODES),
                "supported_by_adapter": mbp1_mode in SUPPORTED_TICK_MODES,
                "requires_mini_live": mbp1_live,
                "dependency_met": (not mbp1_live) or mini_live,
                "status": (
                    "live_available"
                    if mbp1_mode == "live"
                    else ("off" if mbp1_mode == "off" else "history_unsupported")
                ),
                "note": "实时一档盘口（MBP-1）可用（依赖 MINI 实时分钟流）；当前适配器暂不支持历史逐笔/盘口回补。",
            },
            "legacy_history_tick_notices": list(legacy_tick_notices or []),
        },
    }


def validate(cfg):
    check(
        not cfg["eq_summary"],
        "market_grant",
        field="eq_daily",
        label="允许 SUMMARY 日线",
        reason="旧版 EQUS.SUMMARY 标志已停用。",
        suggestion="请使用新版「SUMMARY 日线」选项。",
    )
    raw_mode = cfg.get("eq_mini_mode", "")
    check(
        isinstance(raw_mode, str) and raw_mode in ("", *MINI_MODES),
        "market_grant",
        field="eq_mini_mode",
        label="MINI 分钟线模式",
        reason="MINI 分钟线模式无效。",
        suggestion="请选择关闭、仅实时、仅历史或实时及历史。",
    )
    for key, label in (
        ("eq_mini_end_mode", "MINI 历史截止方式"),
        ("eq_daily_end_mode", "SUMMARY 历史截止方式"),
    ):
        check(
            cfg.get(key, "continuous") in END_MODES,
            "market_range",
            field=key,
            label=label,
            reason=f"{label}无效。",
            suggestion="请选择固定截止日或持续更新至最新可用日。",
        )
    for key, label in (
        ("eq_tick_trades_mode", "逐笔成交（Trades）"),
        ("eq_tick_mbp1_mode", "事件级一档盘口（MBP-1）"),
    ):
        tick_val = cfg.get(key, "off")
        check(
            tick_val not in UNSUPPORTED_HISTORY_TICK_MODES,
            "market_grant",
            field=key,
            label=label,
            reason=f"{label}当前适配器暂不支持历史逐笔/盘口回补（历史计划仅支持 OHLCV）。",
            suggestion="请选择「关闭」或「仅实时」。",
        )
        check(
            tick_val in SUPPORTED_TICK_MODES,
            "market_grant",
            field=key,
            label=label,
            reason=f"{label}模式无效。",
            suggestion="请选择「关闭」或「仅实时」。",
        )
    mode = effective_mini_mode(cfg)
    mini_live = mode in ("live_only", "live_and_history")
    check(
        not cfg["eq_mini_live_only"] or cfg["eq_live"] or mode == "live_only",
        "market_grant",
        field="eq_mini_mode",
        label="MINI 分钟线模式",
        reason="仅积累实时分钟需要先开启 MINI 实时分钟线。",
        suggestion="请将 MINI 分钟线设为「仅实时」或「实时及历史」。",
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
        definitions(cfg["eq_definitions"])
    except Refused as exc:
        if not exc.details:
            raise Refused(
                str(exc),
                details=[
                    dict(
                        field="eq_definitions",
                        label="名录 CSV",
                        reason="名录 CSV 格式、标的、市场、资产类型、起止日期、可用时间或版本字段无效。",
                        suggestion="请按 symbol,venue,asset,since,until,available_ns,version 逐行核对。",
                    )
                ],
            ) from None
        raise
    mbp1_mode = cfg.get("eq_tick_mbp1_mode", "off")
    mbp1_live = bool(cfg["eq_l1"] or mbp1_mode in ("live", "live_and_history"))
    check(
        not mbp1_live or mini_live,
        "license",
        field="eq_tick_mbp1_mode" if "eq_tick_mbp1_mode" in cfg and mbp1_mode != "off" else "eq_l1",
        label="事件级一档盘口（MBP-1）",
        reason="启用实时 MBP-1 一档盘口前须先开启 MINI 实时分钟线。",
        suggestion="请将 MINI 分钟线设为「仅实时」或「实时及历史」，或关闭实时 MBP-1。",
    )
    check(
        not cfg["eq_live"] or cfg["eq_mini"] or mode != "off",
        "license",
        field="eq_mini_mode",
        label="MINI 分钟线模式",
        reason="订阅实时分钟前须启用 MINI 分钟线。",
        suggestion="请将 MINI 分钟线设为「仅实时」或「实时及历史」。",
    )
    if cfg.get("eq_mini_live_only"):
        check(
            cfg["eq_mini"] and cfg["eq_live"],
            "mini_live_only",
            field="eq_mini_live_only",
            label="MINI 仅实时模式",
            reason="启用「MINI 只积累实时分钟」前须启用 MINI 分钟线及实时分钟订阅。",
            suggestion="请将 MINI 分钟线设为「仅实时」并开启实时订阅。",
        )

    def _validate_product_dates(alias, start_field, end_field, end_mode_field, label):
        start_val = cfg.get(start_field) or cfg.get("eq_start") or ""
        check(
            bool(start_val),
            "market_grant",
            field=start_field if cfg.get("eq_mini_mode") else "eq_start",
            label=f"{label}历史起点",
            reason=f"启用 {label} 历史回补时须填写历史起点日期。",
            suggestion="请填写有效历史起点日期（YYYY-MM-DD）。",
        )
        try:
            first = day(start_val)
        except Refused:
            raise Refused(
                "market_range",
                details=[
                    dict(
                        field=start_field,
                        label=f"{label}历史起点",
                        reason="历史起点日期格式无效。",
                        suggestion="请使用 YYYY-MM-DD 格式填写历史起点。",
                    )
                ],
            ) from None
        today = datetime.now(NY).date()
        # Allow a shared legacy eq_start >= min floor across enabled products, or per-product floor.
        floor = day(PRODUCTS[alias][2])
        if not cfg.get(start_field) and cfg.get("eq_start") and len(history_starts(cfg)) > 1:
            floor = min(day(PRODUCTS[a][2]) for a in history_starts(cfg))
        check(
            floor <= first <= today,
            "market_range",
            field=start_field if cfg.get(start_field) else "eq_start",
            label=f"{label}历史起点",
            reason=f"{label}历史起点超出该产品可用范围（最早 {floor}）或晚于当前美东日期。",
            suggestion=f"请将{label}历史起点调整至 {floor} 至 {today} 之间。",
        )
        if cfg.get(end_mode_field, "continuous") == "fixed":
            end_val = cfg.get(end_field, "")
            check(
                bool(end_val),
                "market_range",
                field=end_field,
                label=f"{label}历史截止日",
                reason=f"选择固定截止日时须填写 {label} 历史截止日期。",
                suggestion="请填写不早于历史起点的截止日期（含当天），或切换为持续更新。",
            )
            try:
                last = day(end_val)
            except Refused:
                raise Refused(
                    "market_range",
                    details=[
                        dict(
                            field=end_field,
                            label=f"{label}历史截止日",
                            reason="历史截止日期格式无效。",
                            suggestion="请使用 YYYY-MM-DD 格式填写历史截止日期。",
                        )
                    ],
                ) from None
            check(
                first <= last <= today,
                "market_range",
                field=end_field,
                label=f"{label}历史截止日",
                reason=f"{label}历史截止日不能早于起点或晚于当前美东日期。",
                suggestion="请调整截止日期，或改为持续更新至最新可用日。",
            )

    if cfg["databento"]:
        check(
            selected(cfg),
            "market_grant",
            field="eq_mini_mode",
            label="MINI 分钟线 / SUMMARY 日线",
            reason="启用 Databento 时至少须启用 MINI 分钟线或 SUMMARY 日线之一。",
            suggestion="请为 MINI 选择采集模式或启用 SUMMARY 日线，或停用 Databento。",
        )
        if mode in ("history_only", "live_and_history"):
            _validate_product_dates(
                "mini", "eq_mini_start", "eq_mini_end", "eq_mini_end_mode", "MINI 分钟线"
            )
            if cfg.get("eq_start") and not cfg.get("eq_daily"):
                check(
                    day(cfg["eq_start"]) >= day(PRODUCTS["mini"][2]),
                    "market_range",
                    field="eq_start",
                    label="MINI 分钟线历史起点",
                    reason=f"MINI 分钟线历史起点不能早于 {PRODUCTS['mini'][2]}。",
                    suggestion=f"请将起点调整为 {PRODUCTS['mini'][2]} 或之后。",
                )
        if cfg.get("eq_daily"):
            _validate_product_dates(
                "daily", "eq_daily_start", "eq_daily_end", "eq_daily_end_mode", "SUMMARY 日线"
            )


def market_day():
    return datetime.now(NY).date()


def _observed_nyse_holiday(target: date) -> date:
    if target.weekday() == 5:
        return target - timedelta(days=1)
    if target.weekday() == 6:
        return target + timedelta(days=1)
    return target


def _nth_weekday(year: int, month: int, weekday: int, nth: int) -> date:
    first = date(year, month, 1)
    offset = (weekday - first.weekday()) % 7
    return first + timedelta(days=offset + (nth - 1) * 7)


def _last_weekday(year: int, month: int, weekday: int) -> date:
    next_month = date(year + 1, 1, 1) if month == 12 else date(year, month + 1, 1)
    last = next_month - timedelta(days=1)
    offset = (last.weekday() - weekday) % 7
    return last - timedelta(days=offset)


def _good_friday(year: int) -> date:
    """Compute Good Friday using the anonymous Gregorian Easter algorithm."""
    a = year % 19
    b = year // 100
    c = year % 100
    d = b // 4
    e = b % 4
    f = (b + 8) // 25
    g = (b - f + 1) // 3
    h = (19 * a + b - d - g + 15) % 30
    i = c // 4
    k = c % 4
    el = (32 + 2 * e + 2 * i - h - k) % 7
    m = (a + 11 * h + 22 * el) // 451
    month = (h + el - 7 * m + 114) // 31
    day_num = ((h + el - 7 * m + 114) % 31) + 1
    return date(year, month, day_num) - timedelta(days=2)


def _nyse_holidays(year: int) -> set[date]:
    holidays = {
        _observed_nyse_holiday(date(year, 1, 1)),
        _nth_weekday(year, 1, 0, 3),  # MLK Day
        _nth_weekday(year, 2, 0, 3),  # Presidents' Day
        _good_friday(year),
        _last_weekday(year, 5, 0),  # Memorial Day
        _observed_nyse_holiday(date(year, 7, 4)),  # Independence Day
        _nth_weekday(year, 9, 0, 1),  # Labor Day
        _nth_weekday(year, 11, 3, 4),  # Thanksgiving
        _observed_nyse_holiday(date(year, 12, 25)),  # Christmas
    }
    if year >= 2022:
        holidays.add(_observed_nyse_holiday(date(year, 6, 19)))  # Juneteenth
    # If next year's Jan 1 falls on Saturday, NYSE observes it on Dec 31 of this year.
    next_new_year = _observed_nyse_holiday(date(year + 1, 1, 1))
    if next_new_year.year == year:
        holidays.add(next_new_year)
    return holidays


def is_us_trading_day(target: date) -> bool:
    return target.weekday() < 5 and target not in _nyse_holidays(target.year)


def previous_us_trading_day(target: date) -> date:
    cur = target - timedelta(days=1)
    while not is_us_trading_day(cur):
        cur -= timedelta(days=1)
    return cur


def last_completed_trading_day(now: datetime | None = None) -> dict:
    """Return the most recent completed US equity trading day in America/New_York with explanation."""
    current = datetime.now(NY) if now is None else now.astimezone(NY)
    ny_date = current.date()
    ny_time = current.strftime("%H:%M")
    if ny_date.weekday() >= 5:
        day_val = previous_us_trading_day(ny_date)
        reason_code = "weekend"
        market_closed = True
        reason = (
            f"当前为美股周末休市（美东 {ny_date.isoformat()} {ny_time}），"
            f"默认起止日期已自动选择上一个已结束交易日 {day_val.isoformat()}（America/New_York）。"
        )
    elif ny_date in _nyse_holidays(ny_date.year):
        day_val = previous_us_trading_day(ny_date)
        reason_code = "holiday"
        market_closed = True
        reason = (
            f"今日为美股休市日（美东 {ny_date.isoformat()}），"
            f"默认起止日期已自动选择上一个已结束交易日 {day_val.isoformat()}（America/New_York）。"
        )
    elif (current.hour, current.minute) < (9, 30):
        day_val = previous_us_trading_day(ny_date)
        reason_code = "pre_market"
        market_closed = True
        reason = (
            f"美股当日盘前尚未开盘（美东 {ny_time}，16:00 收盘），"
            f"默认起止日期已自动回退至上一个已结束交易日 {day_val.isoformat()}（America/New_York）。"
        )
    elif (current.hour, current.minute) < (16, 0):
        day_val = previous_us_trading_day(ny_date)
        reason_code = "intraday"
        market_closed = True
        reason = (
            f"美股当日盘中尚未收盘（美东 {ny_time}，16:00 收盘），"
            f"默认起止日期已自动回退至上一个已结束交易日 {day_val.isoformat()}（America/New_York）。"
        )
    else:
        day_val = ny_date
        reason_code = "completed_today"
        market_closed = False
        reason = (
            f"今日美股常规时段已收盘（美东 {ny_time}），"
            f"默认选择最近已结束交易日 {day_val.isoformat()}（America/New_York）。"
        )
    return {
        "day": day_val.isoformat(),
        "ny_date": ny_date.isoformat(),
        "ny_time": ny_time,
        "timezone": "America/New_York",
        "market_closed": market_closed,
        "reason_code": reason_code,
        "reason": reason,
    }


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
    rows = []
    unified_db = private.parents[1] / "data/universe/catalog-v1.sqlite"
    used_unified = False
    unified_active_symbols: set[str] | None = None
    if unified_db.is_file():
        from production_catalog import UnifiedEquityCatalog

        catalog = UnifiedEquityCatalog(private.parents[1])
        cat_sum = catalog.summary()
        if cat_sum["total_count"] > 0:
            text = catalog.export_definitions_csv()
            rows = definitions(text, verified=True)
            save(roster, text.encode("utf-8"))
            used_unified = True
            unified_active_symbols = set(cat_sum["active_symbols"])
    if not used_unified:
        if cfg.get("eq_official"):
            from production_listings import published

            try:
                roster, text, _ = published(private.parents[1], cfg)
                rows = definitions(text, verified=True)
            except (ValueError, KeyError, OSError):
                settings.unlink(missing_ok=True)
                return
        elif cfg.get("eq_definitions"):
            rows = definitions(cfg["eq_definitions"])
            save(roster, (HEADER + "\n" + "".join(",".join(row) + "\n" for row in rows)).encode())
        else:
            save(roster, (HEADER + "\n").encode("utf-8"))

    mode = effective_mini_mode(cfg)
    mini_live = mode in ("live_only", "live_and_history")
    trades_mode = cfg.get("eq_tick_trades_mode", "off")
    mbp1_mode = cfg.get("eq_tick_mbp1_mode", "live" if cfg.get("eq_l1") else "off")
    trades_live = trades_mode in ("live", "live_and_history")
    mbp1_live = bool(cfg.get("eq_l1") or mbp1_mode in ("live", "live_and_history"))
    live_schemas: list[str] = []
    if mini_live:
        live_schemas.append("ohlcv-1m")
    if mbp1_live:
        live_schemas.append("mbp-1")
    if trades_live:
        live_schemas.append("trades")
    data: dict = dict(
        version=1,
        history=str(private / "history.json"),
        definitions=str(roster),
        series=selected(cfg),
        credential=str(key),
    )
    active_syms = live_symbols(rows)
    if unified_active_symbols is not None:
        active_syms = [s for s in active_syms if s in unified_active_symbols]
    if live_schemas and active_syms:
        data["live"] = dict(
            series="mini",
            symbols=active_syms,
            schemas=live_schemas,
        )
    ranges = history_ranges(cfg)
    fixed_ends: dict[str, str] = {}
    if ranges:
        data["unmetered_only"] = True
        data["history_start"] = {alias: info["effective_start"] for alias, info in ranges.items()}
        fixed_ends = {
            alias: info["effective_end"]
            for alias, info in ranges.items()
            if info["effective_end"] is not None
        }
        if fixed_ends:
            data["history_end"] = fixed_ends
            data["history_end_mode"] = {
                alias: ("fixed" if info["effective_end"] is not None else "continuous")
                for alias, info in ranges.items()
            }
    has_extended_ticks = (
        trades_mode != "off"
        or mbp1_mode in ("history", "live_and_history")
        or (mbp1_live and not mini_live)
    )
    if has_extended_ticks or fixed_ends:
        data["mini_mode"] = mode
        data["ticks"] = {
            "trades": trades_mode,
            "mbp1": mbp1_mode,
        }
    save(settings, json.dumps(data, sort_keys=True).encode())


def supported(release):
    module = release / "finance/python/fertile_finance/data_layer/databento.py"
    return module.is_file() and not module.is_symlink()


def supports_extended_options(release):
    module = release / "finance/python/fertile_finance/data_layer/databento.py"
    if not module.is_file() or module.is_symlink():
        return False
    try:
        text = module.read_text(encoding="utf-8")
    except OSError:
        return False
    return "history_end" in text and "request_plan" in text


def schedule(owner, cfg, private):
    if not cfg["databento"] or not owner.config.databento.exists():
        return "unconfigured"
    if not supported(owner.release):
        return "version"
    try:
        read(owner.config.databento, 4096)
        from production_policy import save

        unified_db = owner.root / "data/universe/catalog-v1.sqlite"
        used_unified = False
        scope = []
        if unified_db.is_file():
            from production_catalog import UnifiedEquityCatalog

            catalog = UnifiedEquityCatalog(owner.root)
            cat_summary = catalog.summary()
            if cat_summary["total_count"] > 0:
                cat_sig = (
                    cat_summary["remote_revision"],
                    tuple(cat_summary["active_symbols"]),
                    tuple(cat_summary["delisted_symbols"]),
                )
                if (
                    getattr(owner, "unified_catalog_signature", None) != cat_sig
                    or not (private / "equities.json").exists()
                ):
                    owner.stop("equities")
                    materialize(cfg, private, owner.config.databento, save)
                    owner.unified_catalog_signature = cat_sig
                scope = definitions(catalog.export_definitions_csv(), verified=True)
                used_unified = True
        if not used_unified:
            if cfg.get("eq_official"):
                from production_listings import published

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
            elif cfg.get("eq_definitions"):
                scope = definitions(cfg["eq_definitions"])
            else:
                scope = []
        eq_path = private / "equities.json"
        if eq_path.is_file():
            eq_cfg = json.loads(read(eq_path, 1024 * 1024))
            needs_extended = bool(
                eq_cfg.get("history_end")
                or eq_cfg.get("ticks")
                or eq_cfg.get("mini_mode")
                or "trades" in (eq_cfg.get("live") or {}).get("schemas", [])
            )
            if needs_extended and not supports_extended_options(owner.release):
                return "version"
        mode = effective_mini_mode(cfg)
        mini_live = mode in ("live_only", "live_and_history")
        trades_live = cfg.get("eq_tick_trades_mode", "off") in ("live", "live_and_history")
        mbp1_live = bool(
            cfg.get("eq_l1") or cfg.get("eq_tick_mbp1_mode", "off") in ("live", "live_and_history")
        )
        if (
            (mini_live or trades_live or mbp1_live)
            and not live_symbols(scope)
            and not history_starts(cfg)
        ):
            return "scope_changed"
        # Finance history uses all prior approved definitions. Never reuse a
        # broader roster silently after the holder narrows or changes scope.
        if history_starts(cfg) and (owner.ledger / "databento-v1.sqlite").is_file():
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


GAP_STATE_LABELS = {
    "no_local_record": "本机无记录",
    "remote_unverified": "远端尚未核验",
    "confirmed_gap": "确认缺口",
}


def classify_gap_state(reason: str, *, has_rows: bool = False) -> tuple[str, str]:
    """Classify local lookup into three explicit states without ever falsely reporting no-gap."""
    if reason in (
        "confirmed_live",
        "observed",
        "observed_only",
        "archived",
        "published",
        "no_trade",
        "settled_sparse",
        "quiet_days",
    ):
        code = "remote_unverified"
    elif reason == "delayed" or (reason in ("missing", "offline") and has_rows):
        code = "confirmed_gap"
    else:
        code = "no_local_record"
    return code, GAP_STATE_LABELS[code]


def _evidence_detail(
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
        return "no_ledger", None, False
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
        return "unknown", None, False
    has_rows = bool(rows)
    latest = next((row[0] for row in rows if row[1]), None)
    if kind not in PRODUCTS and any(
        r[3] in ("not_entitled", "NotEntitled", "denied", "permission") for r in rows
    ):
        return "not_entitled", latest, has_rows
    if kind == "reference":
        partial = False
        remaining = []
        for row in rows:
            status = settlement(symbol, *row[5:])
            if status == "settled_sparse":
                partial = True
            elif status != "no_trade":
                if row[3] == "no_trade_confirmed" and row[1] != 0:
                    return "unknown", latest, has_rows
                remaining.append(row)
        if remaining and any(row[1] != row[2] for row in remaining):
            return "missing", latest, True
        if partial:
            return "settled_sparse", latest, has_rows
        if rows and not remaining:
            return ("no_trade" if start == end else "quiet_days"), None, has_rows
        rows = remaining
    if kind == "chain":
        complete = all(r[1] and r[2] for r in rows)
    else:
        complete = all(r[1] == r[2] for r in rows)
    if not rows or not complete or not latest:
        return "missing", latest, bool(rows)
    if snapshot is not None and kind in PRODUCTS and listing is not None:
        return (
            snapshot_evidence(snapshot, cfg, feed_id(cfg, kind), symbol, listing[0], rows),
            latest,
            True,
        )
    return "observed", latest, True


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
    reason, latest, _ = _evidence_detail(
        ledger,
        cfg,
        kind,
        symbol,
        start,
        end,
        contract_id=contract_id,
        listing=listing,
        allow_counts=allow_counts,
        snapshot=snapshot,
    )
    return reason, latest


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
        has_rows = False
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
            has_rows = last is not None
        elif kind == "reference" and isinstance(reference, str):
            reason = reference
        else:
            reason, last, has_rows = _evidence_detail(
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
        gap_state, gap_label = classify_gap_state(reason, has_rows=has_rows)
        items.append(
            dict(
                kind=label,
                source=source,
                source_key=key,
                credential=credential,
                reason=reason,
                gap_state=gap_state,
                gap_label=gap_label,
                state=state,
                latest=last,
            )
        )

    if asset == "equity":
        if cfg.get("eq_official"):
            roster = getattr(owner, "official_definitions", [])
        elif cfg.get("eq_definitions"):
            roster = definitions(cfg["eq_definitions"])
        elif (owner.root / "data/universe/catalog-v1.sqlite").is_file():
            from production_catalog import UnifiedEquityCatalog

            roster = definitions(
                UnifiedEquityCatalog(owner.root).export_definitions_csv(), verified=True
            )
        else:
            roster = []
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
        mode = effective_mini_mode(cfg)
        ranges = history_ranges(cfg)
        for alias in PRODUCTS:
            mini = alias == "mini"
            permitted = cfg["databento"] and (mode != "off" if mini else bool(cfg["eq_daily"]))
            if use == "snapshot":
                permitted = permitted and cfg["research_snapshot"]
            if use == "live":
                permitted = permitted and mode in ("live_only", "live_and_history")
            in_scope = covered
            if use == "history":
                rinfo = ranges.get(alias)
                in_scope = (
                    in_scope
                    and rinfo is not None
                    and start >= str(rinfo["effective_start"])
                    and (rinfo["effective_end"] is None or end <= str(rinfo["effective_end"]))
                )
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
                cfg["theta"] == "pro" and cfg["archive_theta"] and cfg["research_snapshot"],
                True,
            )
    elif asset in ("equity", "option"):
        assess(
            "theta",
            "chain",
            "关联期权链",
            "ThetaData Options Pro",
            "ThetaData API Key",
            cfg["theta"] == "pro" and (use != "snapshot" or cfg["research_snapshot"]),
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
                or (cfg["references_only"] and cfg["archive_ib"] and cfg["research_snapshot"])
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

    # Match the publisher's effective policy for old and newly written specs.
    # Retired switches must not cause republishing or invalidate a receipt.
    source = dict(source, cross_device=True, hosted_colab=True)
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
        and source["derive_allowed"] is True
        and int(source["expires_at_ns"]) > time.time_ns()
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
