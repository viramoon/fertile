"""Compile host grants into the existing Finance configuration formats."""

from datetime import date, timedelta
import json
import os
from pathlib import Path
import re
import secrets
import subprocess

from host_config import Refused, check, decode, fields, private_dir, read, write
from host_drive import folder_id, profile
import production_market as market
import production_restore as restore

import production_references as references

INDEXES = references.INDEXES
START = {"value": "2020-01-01", "standard": "2016-01-01", "pro": "2012-06-01"}
ASSET_CLASSES = ("option", "indi", "equity", "futures")
SUPPORTED_SOURCES = {
    "option": ("thetadata",),
    "indi": ("ibkr",),
    "equity": ("databento",),
    "futures": ("ibkr",),
}
IB_MIN_SYSTEM_RESERVE = 5
THETA_ITEMS = {
    "chain": {"label": "期权链", "tiers": ("value", "standard", "pro"), "live_only": False},
    "daily_oi": {"label": "每日 OI", "tiers": ("value", "standard", "pro"), "live_only": False},
    "minute_ohlcv": {
        "label": "分钟 OHLCV",
        "tiers": ("value", "standard", "pro"),
        "live_only": False,
    },
    "historical_trade_quote": {
        "label": "历史成交与配对报价",
        "tiers": ("standard", "pro"),
        "live_only": False,
    },
    "eod_greeks": {"label": "日终 Greeks", "tiers": ("standard", "pro"), "live_only": False},
    "minute_greeks": {"label": "分钟 Greeks", "tiers": ("pro",), "live_only": False},
    "live_trades": {"label": "实时逐笔成交", "tiers": ("pro",), "live_only": True},
}
TOKEN = re.compile(r"[a-z0-9][a-z0-9_.-]{0,63}")
FOLDER = re.compile(r"[A-Za-z0-9_-]{10,160}")
LOCAL = dict(record_local=True, display_live=True, derive_non_display=True)
REMOTE = dict(
    record_local=True, derive_non_display=True, backup_personal_drive=True, archive_remote=True
)
GIB = 1024**3
RESEARCH_FOLDERS = ("research_in", "research_data", "research_out")
RESEARCH = dict(
    drive_colab_enabled=False,
    approved_research_data=False,
    research_in="",
    research_data="",
    research_out="",
    colab_account_sha256="",
    colab_env="",
)
LEGACY_DEFAULT = dict(
    ib=False,
    ib_license="private-underlying",
    indexes=[],
    vx=False,
    theta="off",
    theta_license="private-options",
    archive_ib=False,
    archive_theta=False,
    budget_gib=32,
    cache="",
    primary="",
    backup="",
    macro_source="",
    macro_license="",
    macro_until="",
    news_text=False,
)
RESEARCH_SNAPSHOT_DEFAULTS = dict(
    research_snapshot=False,
    research_dev="",
    research_holdout="",
    ib_cross_device=False,
    ib_hosted_colab=False,
    theta_cross_device=False,
    theta_hosted_colab=False,
    macro_cross_device=False,
    macro_hosted_colab=False,
)
DATA_FOLDERS = ("market_requests_in", "market_requests_out")
MARKET_REQUESTS = dict(
    market_requests_enabled=False,
    market_requests_in="",
    market_requests_out="",
    market_requests_new_history=False,
    market_requests_feedback=False,
    market_requests_priority=1,
    market_requests_ttl_days=1,
)
UNIFIED_DEFAULTS = dict(
    asset_sources={},
    source_profiles={},
    theta_items={},
    theta_history_start="",
    theta_history_end="",
    theta_history_end_mode="continuous",
    ib_indi_enabled=False,
    ib_indi_live=True,
    ib_indi_history=False,
    ib_indi_history_start="",
    ib_indi_history_end="",
    ib_futures_enabled=False,
    ib_futures_live=True,
    ib_futures_history=False,
    ib_futures_history_start="",
    ib_futures_history_end="",
    external_source_paused=[],
    history_encryption="plaintext",
)
OPTIONAL = dict(
    RESEARCH_SNAPSHOT_DEFAULTS,
    **references.DEFAULTS,
    **MARKET_REQUESTS,
    **UNIFIED_DEFAULTS,
)
DEFAULT = dict(LEGACY_DEFAULT, **OPTIONAL, **RESEARCH)
CHANNELS = {
    "ib": {"ib-bars": "bars.1m", "ib-index": "ingest.rows"},
    "theta": {
        "theta-tape": "option.trade_quote",
        "theta-bars": "option.1m",
        "theta-oi": "option.oi",
        "theta-chain": "option.chain",
        "theta-index": "ingest.rows",
    },
}

DEFAULT.update(market.DEFAULTS)


INTENT_FILES = {
    "futures": "futures-roots.csv",
    "indexes": "index-roots.csv",
    "focus": "option-focus-underlyings.csv",
}
AUTO_MACRO_SOURCE = "auto"
# Only these sources moved. Do not infer a folder from prefixes or Drive listings.
FUNDAMENTALS_SOURCES = frozenset(
    {
        "earnings_archive_analyst_counts",
        "earnings_archive_surprise_pct",
        "earnings_github",
        "earnings_nasdaq",
        "earnings_nasdaq_unpaired_actuals",
        "eps_archive",
        "nasdaq",
        "nasdaq_fields",
        "sec_eps",
        "sec_facts",
        "sec_filings",
        "sec_issuers",
    }
)
MACRO_SOURCES = frozenset(
    {
        "alfred",
        "bea",
        "bea-calendar",
        "bls",
        "bls-calendar",
        "calendar",
        "calendar_live",
        "cleveland",
        "fed",
        "fomc",
        "fomc-calendar",
        "fred",
        "fred-alfred",
        "news",
        "nyfed",
        "sec",
        "spf",
    }
)
SUPPORTED_DRIVE_SOURCES = FUNDAMENTALS_SOURCES | MACRO_SOURCES


def encode(value):
    return json.dumps(value, separators=(",", ":"), sort_keys=True).encode()


def save(path, value):
    if not path.exists() or read(path, 1024 * 1024) != value:
        write(path, value)


PROJECTIONS = {
    "macro": ("macro/projection.sqlite", "events.json"),
    "snapshot": ("research-snapshots/publish_watermarks.sqlite3", "research-snapshot-status.json"),
}


def clear_projection(root, kind):
    """Retire only derived radar evidence when a source is disabled or replaced."""
    projection, status = PROJECTIONS[kind]
    for path in (root / "data/finance-state" / projection, root / "run/production" / status):
        check(path.parent.resolve() == path.parent, "unsafe")
        path.unlink(missing_ok=True)


def effective_archive_ib(cfg):
    return bool(cfg["ib"] and cfg["archive_ib"])


def effective_archive_theta(cfg):
    return bool(cfg["theta"] != "off" and cfg["archive_theta"])


def effective_ib_cross_device(cfg):
    return bool(cfg["ib"])


def effective_ib_hosted_colab(cfg):
    return bool(cfg["ib"])


def effective_theta_cross_device(cfg):
    return bool(cfg["theta"] != "off")


def effective_theta_hosted_colab(cfg):
    return bool(cfg["theta"] != "off")


def effective_eq_cross_device(cfg):
    return bool(cfg.get("databento"))


def effective_eq_hosted_colab(cfg):
    return bool(cfg.get("databento"))


def effective_ib_classes(cfg) -> tuple[bool, bool]:
    """Return (indi_enabled, futures_enabled) preserving independent toggle & legacy ib compatibility."""
    sources = cfg.get("asset_sources") or {}
    if "indi" in sources or "futures" in sources:
        indi = sources.get("indi") == "ibkr"
        futures = sources.get("futures") == "ibkr"
        return indi, futures
    if cfg.get("ib_indi_enabled") or cfg.get("ib_futures_enabled"):
        return bool(cfg.get("ib_indi_enabled")), bool(cfg.get("ib_futures_enabled"))
    if cfg.get("ib"):
        return True, True
    return False, False


def effective_asset_sources(cfg) -> dict[str, str]:
    """Canonical map of asset_class -> selected source (empty string means unselected)."""
    indi_on, futures_on = effective_ib_classes(cfg)
    raw = cfg.get("asset_sources") or {}
    return {
        "option": raw["option"]
        if "option" in raw
        else ("thetadata" if cfg.get("theta", "off") != "off" else ""),
        "indi": "ibkr" if indi_on else "",
        "equity": raw["equity"]
        if "equity" in raw
        else ("databento" if cfg.get("databento") else ""),
        "futures": "ibkr" if futures_on else "",
    }


def effective_theta_items(cfg) -> dict[str, dict]:
    """Resolve Option -> ThetaData 7-row capability vs user-selected collection items."""
    tier = cfg.get("theta", "off")
    raw_items = cfg.get("theta_items")
    user_items: dict = raw_items if isinstance(raw_items, dict) else {}
    tier_start = START.get(tier, "")
    base_start = cfg.get("theta_history_start") or tier_start
    base_end = (
        cfg.get("theta_history_end", "")
        if cfg.get("theta_history_end_mode", "continuous") == "fixed"
        else ""
    )
    resolved: dict[str, dict] = {}
    for key, meta in THETA_ITEMS.items():
        eligible = tier in meta["tiers"]
        raw_ov = user_items.get(key)
        override: dict = raw_ov if isinstance(raw_ov, dict) else {}
        if not eligible:
            enabled = False
        elif "enabled" in override:
            enabled = bool(override["enabled"])
        else:
            # Upgrading from v1.1.1 preserves all effective items for the purchased tier.
            enabled = True
        if meta["live_only"]:
            resolved[key] = {
                "label": meta["label"],
                "eligible": eligible,
                "enabled": enabled,
                "live_only": True,
                "history_start": None,
                "history_end": None,
            }
        else:
            item_start = override.get("history_start") or base_start
            if tier_start and item_start and item_start < tier_start:
                effective_start = tier_start
            else:
                effective_start = item_start
            item_end = override.get("history_end") if "history_end" in override else base_end
            resolved[key] = {
                "label": meta["label"],
                "eligible": eligible,
                "enabled": enabled,
                "live_only": False,
                "history_start": effective_start or None,
                "history_end": item_end or None,
            }
    return resolved


def ibkr_shared_budget(
    cfg,
    *,
    indi_count: int = 0,
    futures_count: int = 0,
    roll_overlap: int = 0,
) -> dict:
    """Compute single shared IBKR line budget across Indi + Futures + rollover overlap."""
    total_lines = int(cfg.get("ib_lines", 100))
    user_reserve = int(cfg.get("ib_reserve", IB_MIN_SYSTEM_RESERVE))
    effective_reserve = max(user_reserve, IB_MIN_SYSTEM_RESERVE)
    usable_lines = max(0, total_lines - effective_reserve)
    indi_on, futures_on = effective_ib_classes(cfg)
    indi_used = int(indi_count) if indi_on else 0
    futures_used = int(futures_count) if futures_on else 0
    overlap_used = int(roll_overlap) if futures_on else 0
    total_used = indi_used + futures_used + overlap_used
    return {
        "total_lines": total_lines,
        "user_reserve": user_reserve,
        "system_min_reserve": IB_MIN_SYSTEM_RESERVE,
        "effective_reserve": effective_reserve,
        "usable_lines": usable_lines,
        "shared_limit": usable_lines,
        "indi_enabled": indi_on,
        "futures_enabled": futures_on,
        "indi_used": indi_used,
        "futures_used": futures_used,
        "roll_overlap": overlap_used,
        "roll_overlap_used": overlap_used,
        "total_used": total_used,
        "remaining": usable_lines - total_used,
        "over_budget": total_used > usable_lines,
    }


def _extract_profile_snapshot(cfg: dict, asset_class: str, source: str) -> dict:
    """Extract persisted per-(asset_class, source, product) parameters from flat cfg fields."""
    if asset_class == "equity" and source == "databento":
        return {
            "mini": {
                "mode": market.effective_mini_mode(cfg),
                "start": cfg.get("eq_mini_start", ""),
                "end": cfg.get("eq_mini_end", ""),
                "end_mode": cfg.get("eq_mini_end_mode", "continuous"),
            },
            "summary": {
                "enabled": bool(cfg.get("eq_daily")),
                "start": cfg.get("eq_daily_start", ""),
                "end": cfg.get("eq_daily_end", ""),
                "end_mode": cfg.get("eq_daily_end_mode", "continuous"),
            },
            "ticks": {
                "trades": cfg.get("eq_tick_trades_mode", "off"),
                "mbp1": cfg.get("eq_tick_mbp1_mode", "live" if cfg.get("eq_l1") else "off"),
            },
        }
    if asset_class == "option" and source == "thetadata":
        return {
            "options": {
                "tier": cfg.get("theta", "off"),
                "items": dict(cfg.get("theta_items") or {}),
                "history_start": cfg.get("theta_history_start", ""),
                "history_end": cfg.get("theta_history_end", ""),
                "history_end_mode": cfg.get("theta_history_end_mode", "continuous"),
            }
        }
    if asset_class == "indi" and source == "ibkr":
        return {
            "indexes": {
                "live": bool(cfg.get("ib_indi_live", True)),
                "history": bool(cfg.get("ib_indi_history", False)),
                "history_start": cfg.get("ib_indi_history_start", ""),
                "history_end": cfg.get("ib_indi_history_end", ""),
            }
        }
    if asset_class == "futures" and source == "ibkr":
        return {
            "futures": {
                "live": bool(cfg.get("ib_futures_live", True)),
                "history": bool(cfg.get("ib_futures_history", False)),
                "history_start": cfg.get("ib_futures_history_start", ""),
                "history_end": cfg.get("ib_futures_history_end", ""),
            }
        }
    return {}


def _restore_profile_into_cfg(cfg: dict, asset_class: str, source: str, saved: dict) -> None:
    """Restore previously saved per-(asset_class, source, product) params when switching back."""
    if not isinstance(saved, dict) or not saved:
        return
    if asset_class == "equity" and source == "databento":
        mini = saved.get("mini") or {}
        summary = saved.get("summary") or {}
        ticks = saved.get("ticks") or {}
        if "mode" in mini:
            cfg["eq_mini_mode"] = mini["mode"]
            cfg["eq_mini"] = mini["mode"] != "off"
            cfg["eq_live"] = mini["mode"] in ("live_only", "live_and_history")
            cfg["eq_mini_live_only"] = mini["mode"] == "live_only"
        if "start" in mini:
            cfg["eq_mini_start"] = mini["start"]
        if "end" in mini:
            cfg["eq_mini_end"] = mini["end"]
        if "end_mode" in mini:
            cfg["eq_mini_end_mode"] = mini["end_mode"]
        if "enabled" in summary:
            cfg["eq_daily"] = bool(summary["enabled"])
        if "start" in summary:
            cfg["eq_daily_start"] = summary["start"]
        if "end" in summary:
            cfg["eq_daily_end"] = summary["end"]
        if "end_mode" in summary:
            cfg["eq_daily_end_mode"] = summary["end_mode"]
        if "trades" in ticks:
            cfg["eq_tick_trades_mode"] = ticks["trades"]
        if "mbp1" in ticks:
            cfg["eq_tick_mbp1_mode"] = ticks["mbp1"]
            cfg["eq_l1"] = ticks["mbp1"] in ("live", "live_and_history")
    elif asset_class == "option" and source == "thetadata":
        opts = saved.get("options") or {}
        if opts.get("tier") in START and cfg.get("theta", "off") == "off":
            cfg["theta"] = opts["tier"]
        if isinstance(opts.get("items"), dict):
            cfg["theta_items"] = dict(opts["items"])
        if "history_start" in opts:
            cfg["theta_history_start"] = opts["history_start"]
        if "history_end" in opts:
            cfg["theta_history_end"] = opts["history_end"]
        if "history_end_mode" in opts:
            cfg["theta_history_end_mode"] = opts["history_end_mode"]
    elif asset_class == "indi" and source == "ibkr":
        idx = saved.get("indexes") or {}
        for k, dst in (
            ("live", "ib_indi_live"),
            ("history", "ib_indi_history"),
            ("history_start", "ib_indi_history_start"),
            ("history_end", "ib_indi_history_end"),
        ):
            if k in idx:
                cfg[dst] = idx[k]
    elif asset_class == "futures" and source == "ibkr":
        fut = saved.get("futures") or {}
        for k, dst in (
            ("live", "ib_futures_live"),
            ("history", "ib_futures_history"),
            ("history_start", "ib_futures_history_start"),
            ("history_end", "ib_futures_history_end"),
        ):
            if k in fut:
                cfg[dst] = fut[k]


def source_switch_preview(cfg: dict, asset_class: str, next_source: str) -> dict:
    """Preview impact of switching data source for one asset class without saving."""
    check(asset_class in ASSET_CLASSES, "production")
    check(next_source == "" or next_source in SUPPORTED_SOURCES[asset_class], "production")
    current_sources = effective_asset_sources(cfg)
    prev_source = current_sources[asset_class]
    raw_profiles = cfg.get("source_profiles")
    profiles: dict = raw_profiles if isinstance(raw_profiles, dict) else {}
    cls_profiles = profiles.get(asset_class)
    saved_next = (
        cls_profiles.get(next_source) if next_source and isinstance(cls_profiles, dict) else None
    )
    return {
        "asset_class": asset_class,
        "from_source": prev_source,
        "to_source": next_source,
        "will_stop_collection": bool(prev_source and prev_source != next_source),
        "has_saved_profile": bool(saved_next),
        "saved_profile": saved_next or {},
        "catalog_preserved": True,
        "trade_authorization_unchanged": True,
        "other_classes_unaffected": [c for c in ASSET_CLASSES if c != asset_class],
    }


def remote_enabled(cfg):
    return bool(
        cfg.get("databento")
        or effective_archive_ib(cfg)
        or effective_archive_theta(cfg)
        or cfg["macro_source"]
    )


def research_snapshot_enabled(cfg):
    return bool(cfg.get("research_snapshot"))


def _with_optional_defaults(values, *, allow_internal) -> dict:
    upgraded = upgrade(values)
    merged = dict(OPTIONAL, **upgraded)
    if (upgraded.get("password") or "legacy" in upgraded) and "history_encryption" not in values:
        # Never misclassify an unmigrated v1.1.1 encrypted vault as plaintext.
        merged["history_encryption"] = "legacy_crypt"
    expected = set(DEFAULT)
    if allow_internal:
        expected |= {"key", "password"}
        if "legacy" in values:
            expected.add("legacy")
    fields(merged, *expected)
    return merged


def _plaintext_migration_switched(config) -> bool:
    mig_path = config.root / "run/production/plaintext-migration.json"
    if not mig_path.is_file():
        return False
    try:
        journal = decode(read(mig_path, 4 * 1024 * 1024))
    except (OSError, ValueError, Refused):
        return False
    return isinstance(journal, dict) and journal.get("state") == "switched"


def effective_history_encryption(config, cfg) -> str:
    """Distinguish legacy_crypt (v1.1.1 encrypted vault) from verified/new plaintext history."""
    if "legacy" in cfg:
        return "legacy_crypt"
    switched = _plaintext_migration_switched(config)
    if bool(cfg.get("password")) and not (
        cfg.get("history_encryption") == "plaintext" and switched
    ):
        return "legacy_crypt"
    if cfg.get("history_encryption") == "legacy_crypt":
        return "legacy_crypt"
    if not switched and cfg.get("key"):
        conf_path = config.directory / "production/history.conf"
        if conf_path.is_file():
            try:
                if b"type = crypt" in read(conf_path, 256 * 1024):
                    return "legacy_crypt"
            except (OSError, ValueError, Refused):
                return "legacy_crypt"
    return "plaintext"


def resolve_history_primary_from_layout(config) -> str:
    """Resolve data/history folder ID from fertile/ standard layout when bound once."""
    layout_path = config.root / "run/production/drive-layout.json"
    if not layout_path.is_file():
        return ""
    try:
        layout = decode(read(layout_path, 2 * 1024 * 1024))
    except (OSError, ValueError, Refused):
        return ""
    if not isinstance(layout, dict) or layout.get("layout_mode") != "standard":
        return ""
    hist = (layout.get("directories") or {}).get("history")
    if not isinstance(hist, dict):
        return ""
    fid = hist.get("folder_id", "")
    return fid if isinstance(fid, str) and FOLDER.fullmatch(fid) else ""


def folder(value, *, field_name=None, field_label=None):
    # Accept a Drive folder's 'copy link' output without fetching that URL.
    check(
        type(value) is str,
        "drive_folder",
        field=field_name,
        label=field_label,
        reason="Google Drive 文件夹链接或 ID 格式无效。",
        suggestion="请填写有效的独立 Google Drive 文件夹链接或 ID。",
    )
    match = re.fullmatch(
        r"https://drive\.google\.com/drive/(?:u/\d+/)?folders/([\w-]+)(?:\?[^\s]*)?", value
    )
    if match:
        value = match[1]
    check(
        FOLDER.fullmatch(value),
        "drive_folder",
        field=field_name,
        label=field_label,
        reason="Google Drive 文件夹链接或 ID 格式无效。",
        suggestion="请填写有效的独立 Google Drive 文件夹链接或 ID。",
    )
    return value


def check_folders(cfg):
    needs_backup = (
        "legacy" in cfg
        or cfg.get("history_encryption") == "legacy_crypt"
        or bool(cfg.get("password"))
    )
    check(
        type(cfg["primary"]) is str and FOLDER.fullmatch(cfg["primary"]),
        "drive_folder",
        field="primary",
        label="历史主目录",
        reason="历史主目录未填写或格式无效（已绑定 fertile/ 共同根目录时可自动解析 data/history）。",
        suggestion="请绑定包含 data/history 的 fertile/ 根目录，或填写有效的独立 Google Drive 文件夹链接或 ID。",
    )
    if needs_backup or cfg["backup"]:
        check(
            type(cfg["backup"]) is str and FOLDER.fullmatch(cfg["backup"]),
            "drive_folder",
            field="backup",
            label="历史副本目录",
            reason="历史副本目录未填写或格式无效。",
            suggestion="请填写有效的独立 Google Drive 文件夹链接或 ID，或在明文模式下留空不启用独立副本。",
        )
    targets = [
        cfg["primary"],
        *([cfg["backup"]] if cfg["backup"] else []),
        *(cfg[k] for k in RESEARCH_FOLDERS if cfg[k]),
    ]
    check(
        all(type(v) is str and FOLDER.fullmatch(v) for v in targets)
        and len(set(targets)) == len(targets),
        "drive_folder",
        field="backup" if cfg["backup"] and cfg["primary"] == cfg["backup"] else "primary",
        label="历史副本目录"
        if cfg["backup"] and cfg["primary"] == cfg["backup"]
        else "历史主目录 / 历史副本目录",
        reason="历史主目录、历史副本目录及研究目录不能重复使用同一个 Google Drive 文件夹。",
        suggestion="请为每个目录分别指定不同的独立 Google Drive 文件夹。",
    )


def check_research_folders(cfg):
    reserved = (cfg["primary"], cfg["backup"], *(cfg.get(k) for k in RESEARCH_FOLDERS))
    for key, label in (
        ("research_dev", "研究开发目录（dev）"),
        ("research_holdout", "独立留出目录（holdout）"),
    ):
        check(
            FOLDER.fullmatch(cfg[key]),
            "drive_folder",
            field=key,
            label=label,
            reason=f"{label}未填写或格式无效。",
            suggestion="请填写有效的独立 Google Drive 文件夹链接或 ID。",
        )
    check(
        cfg["research_dev"] != cfg["research_holdout"]
        and cfg["research_dev"] not in reserved
        and cfg["research_holdout"] not in reserved,
        "drive_folder",
        field="research_holdout"
        if cfg["research_dev"] == cfg["research_holdout"] or cfg["research_holdout"] in reserved
        else "research_dev",
        label="研究开发目录（dev）/ 独立留出目录（holdout）",
        reason="dev 与 holdout 目录必须互不相同，且不能与历史目录或其他研究目录重复。",
        suggestion="请为 dev 与 holdout 分别指定独立的 Google Drive 文件夹。",
    )


def data_exchange(cfg):
    return bool(cfg.get("market_requests_enabled") or cfg.get("market_requests_feedback"))


def check_data_exchange(cfg):
    check(
        0 <= cfg["market_requests_priority"] <= 9,
        "market_defaults",
        field="market_requests_priority",
        label="默认优先级",
        reason="默认优先级须在 0 至 9 之间。",
        suggestion="请填写 0 至 9 的整数。",
    )
    check(
        1 <= cfg["market_requests_ttl_days"] <= 7,
        "market_defaults",
        field="market_requests_ttl_days",
        label="默认有效期（天）",
        reason="默认有效期须在 1 至 7 天之间。",
        suggestion="请填写 1 至 7 的整数。",
    )
    if data_exchange(cfg) or any(cfg[k] for k in DATA_FOLDERS):
        for key, label in (
            ("market_requests_in", "请求目录（market-in）"),
            ("market_requests_out", "回执目录（market-out）"),
        ):
            check(
                FOLDER.fullmatch(cfg[key]),
                "drive_folder",
                field=key,
                label=label,
                reason=f"{label}未填写或格式无效。",
                suggestion="请填写有效的独立 Google Drive 文件夹链接或 ID。",
            )
        reserved = {
            cfg[k]
            for k in ("primary", "backup", "research_dev", "research_holdout", *RESEARCH_FOLDERS)
        }
        check(
            len({cfg[k] for k in DATA_FOLDERS} - reserved) == 2,
            "drive_folder",
            field="market_requests_out",
            label="请求目录（market-in）/ 回执目录（market-out）",
            reason="请求目录和回执目录必须互不相同，且不能与历史或研究目录重复。",
            suggestion="请为 market-in 和 market-out 分别指定独立的 Google Drive 文件夹。",
        )
    if data_exchange(cfg):
        check(
            cfg["key"] and cfg["research_snapshot"],
            "market_requests_grant",
            field="research_snapshot",
            label="启用增量 Drive 研究数据快照",
            reason="启用数据需求补采或研究反馈前，须先启用增量 Drive 研究数据快照并已绑定历史归档密钥。",
            suggestion="请勾选「启用增量 Drive 研究数据快照」，或取消勾选数据需求补采与研究反馈。",
        )
    check(
        not cfg["market_requests_new_history"] or cfg["market_requests_enabled"],
        "market_requests_grant",
        field="market_requests_new_history",
        label="允许将历史缺口划入开发区",
        reason="划入新历史缺口前须先勾选「接收请求，优先补采缺少的交易日」。",
        suggestion="请先勾选数据需求接收，或取消勾选此项。",
    )
    if cfg["market_requests_enabled"]:
        check(
            any(market_permissions(cfg).values()),
            "market_requests_market",
            field="market_requests_enabled",
            label="接收请求，优先补采缺少的交易日",
            reason="至少需要一个已启用来源同时具备归档与跨机许可；停用最后一个已授权来源前需先关闭数据需求接收。",
            suggestion="请先取消勾选「接收请求，优先补采缺少的交易日」，或保持至少一个已授权来源启用。",
        )


def option_history_scope(tier, cfg=None):
    """Use the same subscription bounds for the collector and research requests."""
    if cfg is not None:
        items = effective_theta_items(cfg)
        tier_start = START[tier]
        raw_start = cfg.get("theta_history_start") or tier_start
        shared_start = tier_start if raw_start < tier_start else raw_start
        end_mode = cfg.get("theta_history_end_mode", "continuous")
        shared_end = cfg.get("theta_history_end") or None if end_mode == "fixed" else None
        items_payload: dict[str, dict] = {}
        key_map = (
            ("chain", "chain"),
            ("daily_oi", "daily_oi"),
            ("minute_ohlcv", "minute_ohlcv"),
            ("historical_trade_quote", "historical_trades_quotes"),
            ("eod_greeks", "eod_greeks"),
            ("minute_greeks", "minute_greeks"),
            ("live_trades", "live_trades"),
        )
        for src_key, dst_key in key_map:
            info = items[src_key]
            if info["live_only"]:
                items_payload[dst_key] = {"enabled": bool(info["enabled"])}
            else:
                item_end = info["history_end"] or shared_end
                items_payload[dst_key] = {
                    "enabled": bool(info["enabled"]),
                    "history_start": info["history_start"] or shared_start,
                    "history_end": item_end,
                    "history_end_mode": "fixed" if item_end else "continuous",
                }
        return dict(
            tier=tier,
            history_start=shared_start,
            history_end=shared_end,
            history_end_mode="fixed" if shared_end else "continuous",
            trade_quotes=items["historical_trade_quote"]["enabled"],
            daily_greeks=items["eod_greeks"]["enabled"],
            minutes=items["minute_greeks"]["enabled"],
            live_trades=items["live_trades"]["enabled"],
            chain=items["chain"]["enabled"],
            daily_oi=items["daily_oi"]["enabled"],
            minute_ohlcv=items["minute_ohlcv"]["enabled"],
            items=items_payload,
        )
    return dict(
        history_start=START[tier],
        trade_quotes=tier != "value",
        daily_greeks=tier != "value",
        minutes=tier == "pro",
    )


def market_permissions(cfg):
    """A source needs its own active collection and historical/archive coverage (no cross_device gate)."""
    return {
        "databento": bool(cfg["databento"] and market.history_starts(cfg)),
        "ibkr": bool(cfg["ib"] and cfg["archive_ib"]),
        "thetadata": bool(cfg["theta"] != "off" and cfg["archive_theta"]),
    }


def _rclone_section_folders(raw: bytes) -> dict[str, bytes]:
    found: dict[str, bytes] = {}
    section = ""
    for line in raw.splitlines():
        stripped = line.strip()
        if stripped.startswith(b"[") and stripped.endswith(b"]"):
            section = stripped[1:-1].decode("ascii", errors="ignore").strip()
        elif stripped.startswith(b"root_folder_id"):
            _, sep, val = stripped.partition(b"=")
            if sep and val.strip():
                found[section] = b"root_folder_id = " + val.strip()
    return found


def _other_configured_folders(config, *, skip_research_dev_consumer: bool = False) -> set[bytes]:
    used: set[bytes] = set()
    for name in (
        "paper-strategies.conf",
        "research-dispatcher-rclone.conf",
        "research-exchange.conf",
    ):
        candidate = config.directory / name
        if os.path.lexists(candidate):
            contents = read(candidate)
            if name == "paper-strategies.conf":
                used.add(folder_id(contents))
                continue
            for sec, target in _rclone_section_folders(contents).items():
                if (
                    skip_research_dev_consumer
                    and name == "research-dispatcher-rclone.conf"
                    and sec == "research-dev"
                ):
                    continue
                used.add(target)
    return used


def _obscure_legacy_password(root: Path) -> str:
    return (
        subprocess.run(
            ["/usr/bin/rclone", "obscure", "-"],
            input=secrets.token_hex(32).encode(),
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
            check=True,
            timeout=10,
            env={"PATH": "/usr/bin:/bin", "HOME": str(root)},
        )
        .stdout.decode()
        .strip()
    )


def upgrade(cfg):
    """Only the complete pre-research shape receives defaults. Never repair partial grants."""
    check(type(cfg) is dict, "production")
    # Upgrade persisted folder bindings in memory. There is no second scheduler.
    # A missing MBP-1 choice on v1.1.1 is distinct from an explicit "off".
    cfg = {**market.DEFAULTS, **market.upgrade_equity_fields(cfg)}
    for name in MARKET_REQUESTS:
        previous = name.replace("market_requests_", "data_only_")
        if previous in cfg:
            check(name not in cfg, "production")
            cfg[name] = cfg.pop(previous)
    if "legacy" in cfg and "history_encryption" not in cfg:
        cfg["history_encryption"] = "legacy_crypt"
    return cfg if cfg.keys() & RESEARCH.keys() else {**cfg, **RESEARCH}


def check_research(cfg):
    active = cfg["drive_colab_enabled"]
    check(
        active == cfg["approved_research_data"],
        "research_grant",
        field="drive_colab_enabled",
        label="旧版 Drive Colab 研究调度",
        reason="启用研究调度时必须同时确认已获准研究数据授权。",
    )
    if active:
        check(
            effective_archive_ib(cfg) or effective_archive_theta(cfg),
            "research_grant",
            field="drive_colab_enabled",
            label="旧版 Drive Colab 研究调度",
            reason="启用旧版研究调度至少需要一个已启用且开启归档的来源（IBKR 或 ThetaData）。",
            suggestion="停用最后一个已归档来源前，请先关闭旧版研究调度。",
        )
    if any(cfg[k] for k in RESEARCH):
        check(
            all(cfg[k] for k in RESEARCH_FOLDERS) and cfg["key"],
            "drive_folder",
            field="primary",
            label="研究目录与历史归档密钥",
            reason="旧版研究调度需要已绑定历史归档密钥及完整研究目录。",
        )
        # A local administrator selects an existing directory under tools/colab.
        # HTTP never chooses an executable, a shell command or an absolute path.
        check(
            re.fullmatch("[a-f0-9]{64}", cfg["colab_account_sha256"])
            and re.fullmatch("[a-zA-Z0-9][a-zA-Z0-9_.-]{0,95}", cfg["colab_env"]),
            "colab",
            field="colab_account_sha256",
            label="专用研究账号与 CLI 环境",
            reason="请填写有效的 64 位小写 SHA-256 摘要和隔离 CLI 目录名。",
        )


def _validate_unified_fields(cfg):
    sources = cfg["asset_sources"]
    check(
        set(sources) <= set(ASSET_CLASSES)
        and all(
            isinstance(v, str) and (v == "" or v in SUPPORTED_SOURCES[k])
            for k, v in sources.items()
        ),
        "production",
        field="asset_sources",
        label="资产类别数据源",
        reason="资产类别或数据源选择无效。",
    )
    profiles = cfg["source_profiles"]
    check(
        set(profiles) <= set(ASSET_CLASSES)
        and all(
            isinstance(src_map, dict)
            and set(src_map) <= set(SUPPORTED_SOURCES[cls])
            and all(isinstance(p, dict) for p in src_map.values())
            for cls, src_map in profiles.items()
        ),
        "production",
        field="source_profiles",
        label="按类别与来源保存的参数",
        reason="按类别与来源保存的参数格式无效。",
    )
    check(
        cfg["history_encryption"] in ("plaintext", "legacy_crypt"),
        "storage",
        field="history_encryption",
        label="历史存储格式",
        reason="历史存储格式无效。",
    )
    check(
        cfg["theta_history_end_mode"] in market.END_MODES,
        "market_range",
        field="theta_history_end_mode",
        label="ThetaData 历史截止方式",
        reason="ThetaData 历史截止方式无效。",
    )
    if cfg["theta_history_start"]:
        market.day(cfg["theta_history_start"])
    if cfg["theta_history_end"]:
        end_d = market.day(cfg["theta_history_end"])
        if cfg["theta_history_start"]:
            check(
                market.day(cfg["theta_history_start"]) <= end_d,
                "market_range",
                field="theta_history_end",
                label="ThetaData 历史截止日",
                reason="ThetaData 历史截止日不能早于起点。",
            )
    theta_items = cfg["theta_items"]
    check(
        set(theta_items) <= set(THETA_ITEMS)
        and all(isinstance(v, dict) for v in theta_items.values()),
        "license",
        field="theta_items",
        label="ThetaData 采集项",
        reason="ThetaData 采集项配置格式无效。",
    )
    for item_key, item_cfg in theta_items.items():
        if THETA_ITEMS[item_key]["live_only"]:
            check(
                not item_cfg.get("history_start") and not item_cfg.get("history_end"),
                "market_range",
                field="theta_items",
                label="实时逐笔成交",
                reason="实时逐笔成交不套用历史起止日期。",
            )
        else:
            if item_cfg.get("history_start"):
                market.day(item_cfg["history_start"])
            if item_cfg.get("history_end"):
                end_d = market.day(item_cfg["history_end"])
                if item_cfg.get("history_start"):
                    check(
                        market.day(item_cfg["history_start"]) <= end_d,
                        "market_range",
                        field="theta_items",
                        label=THETA_ITEMS[item_key]["label"],
                        reason="单项历史截止日不能早于单项历史起点。",
                    )
    for prefix, label in (("ib_indi", "IBKR 指数"), ("ib_futures", "IBKR 期货")):
        start_val = cfg[f"{prefix}_history_start"]
        end_val = cfg[f"{prefix}_history_end"]
        if start_val:
            market.day(start_val)
        if end_val:
            end_d = market.day(end_val)
            if start_val:
                check(
                    market.day(start_val) <= end_d,
                    "market_range",
                    field=f"{prefix}_history_end",
                    label=f"{label}历史截止日",
                    reason=f"{label}历史截止日不能早于起点。",
                )
    check(
        all(isinstance(s, str) and TOKEN.fullmatch(s) for s in cfg["external_source_paused"]),
        "production",
        field="external_source_paused",
        label="已暂停外部来源",
        reason="外部来源名称格式无效。",
    )


def validate(raw_cfg):
    cfg = _with_optional_defaults(raw_cfg, allow_internal=True)
    if "legacy" in cfg:
        restore.validate(cfg["legacy"], {a for m in CHANNELS.values() for a in m})
        check(cfg["password"] == cfg["legacy"]["remotes"]["history"]["password"], "snapshot")
    for k, value in DEFAULT.items():
        check(type(cfg[k]) is type(value), "production", field=k, reason="字段类型无效。")
    _validate_unified_fields(cfg)
    market.validate(cfg)
    for k in ("key", "password"):
        check(isinstance(cfg[k], str), "production")
    check(
        1 <= cfg["budget_gib"] <= 1048576,
        "storage",
        field="budget_gib",
        label="本地缓存预算（GiB）",
        reason="缓存预算须为 1 至 1048576 之间的整数。",
        suggestion="请填写合法的本地缓存预算（GiB）。",
    )
    if cfg["cache"]:
        cache = Path(cfg["cache"])
        check(
            re.fullmatch(r"/(?:mnt|media|srv)/[a-zA-Z0-9_./-]{1,240}", cfg["cache"])
            and ".." not in cache.parts
            and cache.as_posix() == cfg["cache"],
            "storage",
            field="cache",
            label="挂载点",
            reason="挂载点路径须位于 /mnt、/media 或 /srv 下且不能包含相对路径。",
            suggestion="请填写位于 /mnt、/media 或 /srv 下的规范绝对路径。",
        )
    check(
        TOKEN.fullmatch(cfg["ib_license"]),
        "license",
        field="ib_license",
        label="IBKR 许可标识",
        reason="IBKR 许可标识格式无效，仅允许小写字母、数字及 . _ -。",
        suggestion="请核对并填写有效的 IBKR 许可标识。",
    )
    check(
        TOKEN.fullmatch(cfg["theta_license"]),
        "license",
        field="theta_license",
        label="ThetaData 许可标识",
        reason="ThetaData 许可标识格式无效，仅允许小写字母、数字及 . _ -。",
        suggestion="请核对并填写有效的 ThetaData 许可标识。",
    )
    check(
        cfg["theta"] == "off" or cfg["theta"] in START,
        "license",
        field="theta",
        label="已授权的 ThetaData Options 档位",
        reason="ThetaData 档位无效。",
        suggestion="请选择 off、value、standard 或 pro。",
    )
    names = cfg["indexes"]
    references.plan(cfg, {})
    if not cfg["ib"]:
        if names:
            check(
                False,
                "license",
                field="indexes",
                label="迁移前的指数范围",
                reason="未启用 IBKR 只读行情采集时，不能配置静态指数清单。",
                suggestion="请先勾选「启用 IBKR 只读行情采集」，或清空静态指数范围。",
            )
        if cfg["vx"]:
            check(
                False,
                "license",
                field="vx",
                label="CFE Enhanced · VX 标准月",
                reason="未启用 IBKR 只读行情采集时，不能勾选 VX 自动目录。",
                suggestion="请先勾选「启用 IBKR 只读行情采集」，或取消勾选 VX。",
            )
        if cfg["ib_futures"]:
            check(
                False,
                "license",
                field="ib",
                label="启用 IBKR 只读行情采集",
                reason="未启用 IBKR 只读行情采集时，不能配置静态期货清单。",
                suggestion="请先启用 IBKR 只读行情采集，或清空静态期货范围。",
            )
    if cfg["macro_source"]:
        check(
            TOKEN.fullmatch(cfg["macro_source"]),
            "license",
            field="macro_source",
            label="宏观来源标识",
            reason="宏观来源标识格式无效，仅允许小写字母、数字及 . _ -。",
            suggestion="请核对宏观来源标识，或留空停用。",
        )
        check(
            TOKEN.fullmatch(cfg["macro_license"]),
            "license",
            field="macro_license",
            label="宏观归档许可标识",
            reason="启用宏观来源时须填写有效的归档许可标识。",
            suggestion="请填写仅含小写字母、数字及 . _ - 的许可标识。",
        )
        try:
            until = date.fromisoformat(cfg["macro_until"])
        except ValueError:
            raise Refused(
                "license",
                details=[
                    dict(
                        field="macro_until",
                        label="宏观许可有效至（UTC）",
                        reason="启用宏观来源时须填写有效的到期日期（YYYY-MM-DD）。",
                        suggestion="请填写有效的 UTC 到期日期。",
                    )
                ],
            ) from None
        check(
            str(until) == cfg["macro_until"] and until.year <= 2261,
            "license",
            field="macro_until",
            label="宏观许可有效至（UTC）",
            reason="宏观许可到期日期无效或超出上限（2261 年）。",
            suggestion="请填写有效的 UTC 到期日期。",
        )
    else:
        macro_extras = [
            dict(
                field=k,
                label=label,
                reason="宏观来源未启用（留空）时，关联的宏观许可与正文选项必须保持关闭或留空。",
                suggestion="请先填写宏观来源标识，或清空/取消勾选此项。",
            )
            for k, label in (
                ("macro_license", "宏观归档许可标识"),
                ("macro_until", "宏观许可有效至（UTC）"),
                ("news_text", "许可允许同时保留新闻正文"),
            )
            if cfg[k]
        ]
        if macro_extras:
            raise Refused("license", details=macro_extras)
    if cfg["key"] or remote_enabled(cfg) or cfg["archive_ib"] or cfg["archive_theta"]:
        check_folders(cfg)
        needs_crypt_pw = "legacy" in cfg or (
            cfg["history_encryption"] == "legacy_crypt" and bool(cfg["password"])
        )
        check(
            re.fullmatch("[a-f0-9]{64}", cfg["key"])
            and (
                restore.PASSWORD.fullmatch(cfg["password"])
                if needs_crypt_pw
                else (cfg["password"] == "" or bool(restore.PASSWORD.fullmatch(cfg["password"])))
            ),
            "snapshot",
            field="primary",
            label="历史存储目录与标识",
            reason="未初始化历史存储目录，不能为未启用来源单独开启历史归档。",
            suggestion="请先启用对应数据源并绑定两个独立历史目录，或取消勾选归档。",
        )
    else:
        check(not any(cfg[k] for k in ("primary", "backup", "password")), "snapshot")
    if research_snapshot_enabled(cfg) or cfg["research_dev"] or cfg["research_holdout"]:
        check_research_folders(cfg)
    check_research(cfg)
    check_data_exchange(cfg)
    if not any(cfg[k] for k in RESEARCH):
        # A host that never opted in can still roll back to the closed legacy format.
        return encode({k: v for k, v in cfg.items() if k not in RESEARCH})
    return encode(cfg)


def persisted(cfg):
    """Retire old product grants on disk or in backups, never on a new submission."""
    check(type(cfg) is dict, "production")
    cfg = market.downgrade_legacy_history_ticks(cfg)
    if "eq_mini_live_only" in cfg or not (cfg.get("eq_summary") or cfg.get("eq_mini")):
        return cfg
    # Pre-v1.1.1 dicts lack eq_mini_live_only: ignore any stale unified fields and derive from legacy booleans/eq_start.
    raw = {
        k: v for k, v in cfg.items() if k not in ("eq_mini_mode", "eq_mini_start", "eq_daily_start")
    }
    # Rename data_only_* before revoking any request grants.
    cfg = upgrade(raw)
    if cfg["eq_summary"] is True:
        cfg["eq_summary"] = False
        if not (cfg["eq_mini"] or cfg["eq_daily"]):
            cfg.update(
                databento=False,
                eq_cross_device=False,
                eq_hosted_colab=False,
                eq_start="",
                eq_mini_start="",
                eq_daily_start="",
                eq_mini_mode="off",
                eq_unmetered=False,
            )
            if not any(market_permissions({**DEFAULT, **cfg}).values()):
                cfg.update(market_requests_enabled=False, market_requests_new_history=False)
    if cfg["databento"] and cfg["eq_mini"] and not cfg["eq_daily"] and cfg["eq_start"]:
        clamped = max(str(market.day(cfg["eq_start"])), market.PRODUCTS["mini"][2])
        cfg["eq_start"] = clamped
        cfg["eq_mini_start"] = clamped
    return cfg


def current(config, *, collection_only=False) -> dict:
    if not config.production.exists():
        return dict(DEFAULT, key="", password="")
    cfg = persisted(decode(read(config.production)))
    if collection_only:
        cfg = upgrade(cfg)
        cfg.update(RESEARCH)
        cfg.update(MARKET_REQUESTS)
    cfg = _with_optional_defaults(cfg, allow_internal=True)
    validate(cfg)
    return cfg


def summary(config) -> dict:
    raw_persisted = decode(read(config.production)) if config.production.exists() else {}
    legacy_tick_notices = market.detect_legacy_history_ticks(raw_persisted)
    cfg = current(config)
    # Suggest a first setup in the holder form only. Existing grants, including
    # a disabled source or an empty start for live-only, are not new defaults.
    new_equities = all(
        cfg[k] == value
        for k, value in market.DEFAULTS.items()
        if k not in ("references_only", "eq_mini_mode")
    ) and cfg.get("eq_mini_mode", "") in ("", "off")
    sources = effective_asset_sources(cfg)
    enc_mode = effective_history_encryption(config, cfg)
    # Never return folder identifiers, storage paths, or key material.
    return dict(
        {
            k: cfg[k]
            for k in DEFAULT
            if k not in RESEARCH
            and k
            not in ("primary", "backup", "cache", "research_dev", "research_holdout", *DATA_FOLDERS)
        },
        history_encryption=enc_mode,
        legacy_encrypted=enc_mode == "legacy_crypt",
        history_primary_auto=bool(resolve_history_primary_from_layout(config)),
        has_history_backup=bool(cfg.get("backup")),
        asset_sources=sources,
        theta_effective_items=effective_theta_items(cfg),
        ibkr_shared_budget=ibkr_shared_budget(cfg),
        legacy_history_tick_notices=legacy_tick_notices,
        equity_plan=market.equity_collection_plan(cfg, legacy_tick_notices=legacy_tick_notices),
        drive_colab_enabled=cfg["drive_colab_enabled"],
        mini_default_start=market.PRODUCTS["mini"][2] if new_equities else "",
        remote=bool(cfg["key"]),
        external=bool(cfg["cache"]),
        market_request_sources=market_permissions(cfg),
        market_requests_folders=all(cfg[k] for k in DATA_FOLDERS),
        research_folders=bool(cfg["research_dev"] and cfg["research_holdout"]),
    )


def _sync_profiles_and_sources(old: dict, raw_values: dict, cfg: dict) -> None:
    """Keep 4-class asset_sources, per-(asset_class, source, product) source_profiles, and flat fields aligned."""
    profiles: dict = {
        cls: {src: dict(params) for src, params in src_map.items() if isinstance(params, dict)}
        for cls, src_map in (old.get("source_profiles") or {}).items()
        if isinstance(src_map, dict)
    }
    if isinstance(raw_values.get("source_profiles"), dict):
        for cls, src_map in raw_values["source_profiles"].items():
            if cls in ASSET_CLASSES and isinstance(src_map, dict):
                dst = profiles.setdefault(cls, {})
                for src, params in src_map.items():
                    if src in SUPPORTED_SOURCES[cls] and isinstance(params, dict):
                        dst[src] = dict(params)

    old_sources = effective_asset_sources(old)
    # Persist current active parameters of old sources BEFORE switching away!
    for cls, prev_src in old_sources.items():
        if prev_src:
            profiles.setdefault(cls, {})[prev_src] = _extract_profile_snapshot(old, cls, prev_src)

    raw_as_val = raw_values.get("asset_sources")
    raw_as: dict = raw_as_val if isinstance(raw_as_val, dict) else {}
    # Determine per-class whether caller drove via asset_sources vs flat legacy/UI controls.
    # Notice dict(policy.DEFAULT, ib=True, theta="pro") has raw_as == UNIFIED_DEFAULTS["asset_sources"] (all "").
    # Only treat raw_as[cls] as an explicit source switch if it actually differs from old_sources[cls]
    # AND does not contradict an explicit flat-field enable in raw_values!

    # 1. Equity
    eq_as_changed = "equity" in raw_as and raw_as["equity"] != old_sources["equity"]
    eq_flat_changed = "databento" in raw_values and raw_values["databento"] != old["databento"]
    if eq_as_changed and not (
        eq_flat_changed and raw_values.get("databento") is True and raw_as["equity"] == ""
    ):
        eq_src = raw_as["equity"]
        cfg["databento"] = eq_src == "databento"
        if eq_src == "databento" and old_sources["equity"] != "databento":
            if not (
                raw_values.keys()
                & {
                    "eq_mini_mode",
                    "eq_mini",
                    "eq_daily",
                    "eq_mini_start",
                    "eq_daily_start",
                    "eq_tick_mbp1_mode",
                    "eq_tick_trades_mode",
                }
            ):
                _restore_profile_into_cfg(
                    cfg, "equity", "databento", profiles.get("equity", {}).get("databento", {})
                )
    elif eq_flat_changed and cfg["databento"] and old_sources["equity"] != "databento":
        if not (
            raw_values.keys()
            & {
                "eq_mini_mode",
                "eq_mini",
                "eq_daily",
                "eq_mini_start",
                "eq_daily_start",
                "eq_tick_mbp1_mode",
                "eq_tick_trades_mode",
            }
        ):
            _restore_profile_into_cfg(
                cfg, "equity", "databento", profiles.get("equity", {}).get("databento", {})
            )

    # 2. Option
    opt_as_changed = "option" in raw_as and raw_as["option"] != old_sources["option"]
    opt_flat_changed = "theta" in raw_values and raw_values["theta"] != old["theta"]
    if opt_as_changed and not (
        opt_flat_changed and raw_values.get("theta", "off") != "off" and raw_as["option"] == ""
    ):
        opt_src = raw_as["option"]
        if opt_src == "":
            cfg["theta"] = "off"
        elif opt_src == "thetadata" and old_sources["option"] != "thetadata":
            if "theta" not in raw_values or raw_values.get("theta") == "off":
                _restore_profile_into_cfg(
                    cfg, "option", "thetadata", profiles.get("option", {}).get("thetadata", {})
                )

    # 3. Indi & Futures (IBKR)
    if "ib" in raw_values:
        check(type(raw_values["ib"]) is bool, "production", field="ib", reason="字段类型无效。")
    indi_as_changed = "indi" in raw_as and raw_as["indi"] != old_sources["indi"]
    fut_as_changed = "futures" in raw_as and raw_as["futures"] != old_sources["futures"]
    indi_flag_changed = (
        "ib_indi_enabled" in raw_values and raw_values["ib_indi_enabled"] != old["ib_indi_enabled"]
    )
    fut_flag_changed = (
        "ib_futures_enabled" in raw_values
        and raw_values["ib_futures_enabled"] != old["ib_futures_enabled"]
    )
    ib_flat_changed = "ib" in raw_values and raw_values["ib"] != old["ib"]
    default_flat_ib_enable = (
        raw_values.get("ib") is True
        and raw_values.get("ib_indi_enabled", False) is False
        and raw_values.get("ib_futures_enabled", False) is False
        and raw_as.get("indi", "") == ""
        and raw_as.get("futures", "") == ""
    )

    if default_flat_ib_enable:
        cfg["ib"] = True
        cfg["ib_indi_enabled"] = old_sources["indi"] == "ibkr" or not old["ib"]
        cfg["ib_futures_enabled"] = old_sources["futures"] == "ibkr" or not old["ib"]
        if not cfg["ib_indi_enabled"] and not cfg["ib_futures_enabled"]:
            cfg["ib_indi_enabled"] = True
            cfg["ib_futures_enabled"] = True
    elif indi_as_changed or fut_as_changed or indi_flag_changed or fut_flag_changed:
        if indi_flag_changed:
            cfg["ib_indi_enabled"] = bool(raw_values["ib_indi_enabled"])
        elif indi_as_changed:
            cfg["ib_indi_enabled"] = raw_as["indi"] == "ibkr"
        else:
            cfg["ib_indi_enabled"] = old_sources["indi"] == "ibkr"
        if fut_flag_changed:
            cfg["ib_futures_enabled"] = bool(raw_values["ib_futures_enabled"])
        elif fut_as_changed:
            cfg["ib_futures_enabled"] = raw_as["futures"] == "ibkr"
        else:
            cfg["ib_futures_enabled"] = old_sources["futures"] == "ibkr"
        if cfg["ib_indi_enabled"] and old_sources["indi"] != "ibkr":
            if not (
                raw_values.keys()
                & {
                    "ib_indi_live",
                    "ib_indi_history",
                    "ib_indi_history_start",
                    "ib_indi_history_end",
                }
            ):
                _restore_profile_into_cfg(
                    cfg, "indi", "ibkr", profiles.get("indi", {}).get("ibkr", {})
                )
        if cfg["ib_futures_enabled"] and old_sources["futures"] != "ibkr":
            if not (
                raw_values.keys()
                & {
                    "ib_futures_live",
                    "ib_futures_history",
                    "ib_futures_history_start",
                    "ib_futures_history_end",
                }
            ):
                _restore_profile_into_cfg(
                    cfg, "futures", "ibkr", profiles.get("futures", {}).get("ibkr", {})
                )
        cfg["ib"] = bool(cfg["ib_indi_enabled"] or cfg["ib_futures_enabled"])
    elif ib_flat_changed:
        if not raw_values["ib"]:
            cfg["ib_indi_enabled"] = False
            cfg["ib_futures_enabled"] = False
            cfg["ib"] = False
        else:
            cfg["ib"] = True
            if not cfg["ib_indi_enabled"] and not cfg["ib_futures_enabled"]:
                cfg["ib_indi_enabled"] = True
                cfg["ib_futures_enabled"] = True
    else:
        cfg["ib_indi_enabled"] = old_sources["indi"] == "ibkr" if cfg["ib"] else False
        cfg["ib_futures_enabled"] = old_sources["futures"] == "ibkr" if cfg["ib"] else False

    final_sources = effective_asset_sources(cfg)
    cfg["asset_sources"] = final_sources
    # Save updated active parameters into source_profiles so future switches restore them cleanly!
    for cls, src in final_sources.items():
        if src:
            profiles.setdefault(cls, {})[src] = _extract_profile_snapshot(cfg, cls, src)
    cfg["source_profiles"] = profiles


def prepare(config, raw_values, *, uploaded=None):
    old = current(config)
    values = _with_optional_defaults(raw_values, allow_internal=False)
    # Closing the legacy UI must not lose the bindings needed to release a running job.
    if not (raw_values.keys() & RESEARCH.keys()):
        values.update({key: old[key] for key in RESEARCH})
    # Preserve omitted market defaults from old config (careful not to overwrite explicit eq_mini_mode sync).
    equity_mode_explicit = (
        "eq_mini_mode" in raw_values
        and raw_values["eq_mini_mode"] in market.MINI_MODES
        and (
            raw_values["eq_mini_mode"] != "off"
            or (
                old["eq_mini_mode"] != "off"
                and not (
                    raw_values.get("eq_mini") is True
                    and (not old["databento"] or not old["eq_mini"])
                )
            )
        )
    )
    tick_mbp1_explicit = "eq_tick_mbp1_mode" in raw_values
    for key in market.DEFAULTS:
        if key in raw_values:
            continue
        if equity_mode_explicit and key in ("eq_mini", "eq_live", "eq_mini_live_only"):
            continue
        if tick_mbp1_explicit and key == "eq_l1":
            continue
        if key == "eq_tick_mbp1_mode" and "eq_l1" in raw_values:
            # Keep the migrated L1 choice from an older console. Copying the
            # prior tick mode here would silently undo a legacy edit.
            continue
        if key == "eq_mini_mode" and (
            raw_values.keys() & {"eq_mini", "eq_live", "eq_mini_live_only", "eq_start"}
        ):
            continue
        if key in ("eq_mini_start", "eq_daily_start") and "eq_start" in raw_values:
            continue
        values[key] = old[key]
    if equity_mode_explicit and raw_values["eq_mini_mode"] != old["eq_mini_mode"]:
        mode = raw_values["eq_mini_mode"]
        values["eq_mini_mode"] = mode
        values["eq_mini"] = mode != "off"
        values["eq_live"] = mode in ("live_only", "live_and_history")
        values["eq_mini_live_only"] = mode == "live_only"
    # Older consoles omit the entire snapshot section on unrelated edits.
    for field in OPTIONAL:
        if field not in raw_values:
            values[field] = old[field]
    cfg: dict = dict(values, key=old["key"], password=old["password"])
    if "legacy" in old:
        cfg["legacy"] = old["legacy"]
        for name in CHANNELS:
            check(
                cfg[name + "_license"] == old[name + "_license"],
                "license",
                field=name + "_license",
                label="IBKR 许可标识" if name == "ib" else "ThetaData 许可标识",
                reason="已导入的旧版账本必须沿用原始许可标识。",
                suggestion="请恢复原始许可标识后再保存。",
            )
    if cfg["cache"] == "keep":
        cfg["cache"] = old["cache"]
    _sync_profiles_and_sources(old, raw_values, cfg)
    cfg = market.upgrade_equity_fields(cfg)
    folder_labels = {
        "primary": "历史主目录",
        "backup": "历史副本目录",
        "research_dev": "研究开发目录（dev）",
        "research_holdout": "独立留出目录（holdout）",
        "market_requests_in": "请求目录（market-in）",
        "market_requests_out": "回执目录（market-out）",
    }
    for key in ("primary", "backup", "research_dev", "research_holdout", *DATA_FOLDERS):
        label = folder_labels[key]
        cfg[key] = folder(cfg[key], field_name=key, field_label=label) if cfg[key] else old[key]
        # Switching an existing archive or research vault in place would strand or mix partitions.
        check(
            not old[key] or old[key] == cfg[key],
            "drive_folder",
            field=key,
            label=label,
            reason=f"{label}已绑定原有文件夹，不能直接更换目标以免造成分区孤立或混用。",
            suggestion="请保留原目录绑定（留空即可沿用已保存绑定）。",
        )
    for key in (*RESEARCH_FOLDERS, "colab_account_sha256", "colab_env"):
        check(type(cfg[key]) is str, "production", field=key, reason="字段类型无效。")
        if not cfg[key]:
            cfg[key] = old[key]
        elif key in RESEARCH_FOLDERS:
            cfg[key] = folder(cfg[key], field_name=key, field_label=key)
    disabled_new_grants = []
    if not cfg["ib"]:
        if cfg["archive_ib"] and not old["archive_ib"]:
            disabled_new_grants.append(
                dict(
                    field="archive_ib",
                    label="IBKR 行情和名录归档",
                    reason="IBKR 只读行情采集当前未启用，不能新开启此项归档。",
                    suggestion="请先启用 IBKR 指数或期货采集，或取消勾选此项。",
                )
            )
    if cfg["theta"] == "off":
        if cfg["archive_theta"] and not old["archive_theta"]:
            disabled_new_grants.append(
                dict(
                    field="archive_theta",
                    label="ThetaData 逐笔、期权链和研究明细归档",
                    reason="ThetaData 当前为「不采集」，不能新开启此项归档。",
                    suggestion="请先选择 ThetaData 订阅档位，或取消勾选此项。",
                )
            )
    if disabled_new_grants:
        raise Refused("license", details=disabled_new_grants)
    if effective_history_encryption(config, old) == "legacy_crypt":
        # Never silently rewrite an unmigrated v1.1.1 encrypted vault to plaintext via form save.
        if raw_values.get("history_encryption") == "plaintext":
            raise Refused(
                "legacy_migration_required",
                details=[
                    dict(
                        field="history_encryption",
                        label="历史归档加密格式",
                        reason="检测到未完成校验迁移的旧版 v1.1.1 加密历史库，禁止直接切换为明文模式。",
                        suggestion="请先执行逐分区明文迁移并完成 Finance 与无密钥研究读取校验后再切换。",
                    )
                ],
            )
        cfg["history_encryption"] = "legacy_crypt"
    if uploaded is not None:
        restore.import_history(cfg, uploaded, CHANNELS, REMOTE, product)
        cfg["history_encryption"] = "legacy_crypt"
    if cfg["databento"] or old["references_only"]:
        cfg["references_only"] = True
    if cfg["databento"] and cfg["eq_live"] and cfg["eq_definitions"] and not cfg["eq_official"]:
        try:
            has_live = market.live_symbols(market.definitions(cfg["eq_definitions"]))
        except Refused as exc:
            if not exc.details:
                raise Refused(
                    str(exc),
                    details=[
                        dict(
                            field="eq_definitions",
                            label="名录 CSV",
                            reason="名录格式或字段无效。",
                            suggestion="请核对名录 CSV 各列格式。",
                        )
                    ],
                ) from None
            raise
        check(
            has_live,
            "market_range",
            field="eq_definitions",
            label="名录 CSV",
            reason="启用 MINI 实时分钟订阅时，名录须至少包含一个当前交易日有效的标的。",
            suggestion="请补充当前有效的标的记录，或取消实时订阅。",
        )
    fresh = remote_enabled(cfg) and not cfg["key"]
    if fresh:
        if not cfg["primary"] and cfg.get("history_encryption") != "legacy_crypt":
            auto_primary = resolve_history_primary_from_layout(config)
            if auto_primary:
                cfg["primary"] = auto_primary
        check_folders(cfg)
        drive_template(config, cfg)
        cfg["key"] = secrets.token_hex(32)
        if "legacy" in cfg:
            cfg["history_encryption"] = "legacy_crypt"
            cfg["password"] = _obscure_legacy_password(config.root)
        else:
            # #310: New/standard data/history uses plaintext Drive storage without rclone crypt.
            cfg["history_encryption"] = "plaintext"
            cfg["password"] = ""
    validate(cfg)
    if cfg["macro_source"]:
        check(
            date.fromisoformat(cfg["macro_until"]) >= date.today(),
            "license",
            field="macro_until",
            label="宏观许可有效至（UTC）",
            reason="宏观许可有效期已过期（早于今日）。",
            suggestion="请填写有效且未过期的到期日期，或留空宏观来源以停用。",
        )
    if remote_enabled(cfg) or cfg["research_in"]:
        drive_template(config, cfg)
    if research_snapshot_enabled(cfg):
        research_drive_profile(config, cfg)
    cache_directory(config, cfg)
    if fresh:
        restore.empty_folders(config, cfg)
    return cfg


def cache_directory(config, cfg):
    if not cfg["cache"]:
        return private_dir(config.root / "cache/history")
    volume = Path(cfg["cache"])
    check(
        volume.exists() and volume.is_mount() and volume.resolve() == volume,
        "storage",
        field="cache",
        label="挂载点",
        reason="指定的挂载点不存在、未挂载或包含符号链接。",
        suggestion="请确认卷已正确挂载到 /mnt、/media 或 /srv 且服务用户可写。",
    )
    return private_dir(volume / "fertile-history")


def drive_template(config, cfg):
    raw = profile(read(config.directory / "setup-rclone.conf").decode(), "setup")
    if remote_enabled(cfg):
        check(
            b"scope = drive.readonly" not in raw,
            "drive_config",
            field="primary",
            label="配置盘授权",
            reason="当前配置盘 rclone 授权为只读（drive.readonly），无法执行远端存储写入。",
            suggestion="请在「连接与凭据」更换具备写入权限的专用 Google Drive 配置。",
        )
    used = {folder_id(raw)} | _other_configured_folders(config)
    for key in ("research_dev", "research_holdout", *DATA_FOLDERS):
        if cfg.get(key):
            used.add(f"root_folder_id = {cfg[key]}".encode())
    labels = {"primary": "历史主目录", "backup": "历史副本目录"}
    for key in ("primary", "backup", *RESEARCH_FOLDERS):
        if cfg[key]:
            target = f"root_folder_id = {cfg[key]}".encode()
            check(
                target not in used,
                "drive_folder",
                field=key if key in labels else "primary",
                label=labels.get(key, key),
                reason="所选文件夹与配置盘、策略库或其他研究/历史目录冲突。",
                suggestion="请改用尚未绑定其他用途的独立 Google Drive 文件夹。",
            )
            used.add(target)
    return raw


def drive_remote(raw, name, target):
    # Replace entire canonical lines, even if an OAuth field contains similar text.
    return b"\n".join(
        f"[{name}]".encode()
        if row == b"[setup]"
        else f"root_folder_id = {target}".encode()
        if row.startswith(b"root_folder_id = ")
        else row
        for row in raw.split(b"\n")
    )


def drive_profile(config, cfg):
    """Build Drive remotes for history storage: plaintext by default, crypt only for legacy vaults."""
    raw = drive_template(config, cfg)
    result = b""
    use_crypt = effective_history_encryption(config, cfg) == "legacy_crypt"
    if use_crypt:
        for name, key in (("history", "primary"), ("history-backup", "backup")):
            result += drive_remote(raw, name + "-drive", cfg[key])
            crypt = (
                cfg["legacy"]["remotes"][name] if "legacy" in cfg else {"password": cfg["password"]}
            )
            result += f"[{name}]\ntype = crypt\nremote = {name}-drive:\n".encode()
            for option, value in sorted(crypt.items()):
                result += f"{option} = {value}\n".encode()
        return result
    result += drive_remote(raw, "history", cfg["primary"])
    if cfg.get("backup"):
        result += drive_remote(raw, "history-backup", cfg["backup"])
    return result


def check_snapshot_consumer(config, cfg):
    """Match the v4 consumer even when its read-only target was saved first."""
    dispatcher = config.directory / "research-dispatcher-rclone.conf"
    if cfg.get("research_dev") and os.path.lexists(dispatcher):
        consumer = _rclone_section_folders(read(dispatcher)).get("research-dev")
        check(
            consumer == f"root_folder_id = {cfg['research_dev']}".encode(),
            "drive_folder",
            field="research_dev",
            label="研究开发目录（dev）",
            reason="研究开发目录（dev）必须与已配置的 v4 调度器只读目录一致。",
            suggestion="请填写与研究调度器一致的 research-dev 文件夹 ID。",
        )


def research_drive_profile(config, cfg):
    """Build plain Drive remotes for dev and holdout snapshots without crypt or history keys."""
    check_research_folders(cfg)
    check_snapshot_consumer(config, cfg)
    raw = profile(read(config.directory / "setup-rclone.conf").decode(), "setup")
    check(
        b"scope = drive.readonly" not in raw,
        "drive_config",
        field="research_snapshot",
        label="配置盘授权",
        reason="当前配置盘 rclone 授权为只读，无法发布研究数据快照。",
        suggestion="请在「连接与凭据」更换具备写入权限的专用 Drive 配置。",
    )
    base_used = {folder_id(raw)}
    for archive_key in ("primary", "backup", *RESEARCH_FOLDERS):
        if cfg.get(archive_key):
            base_used.add(f"root_folder_id = {cfg[archive_key]}".encode())
    dev_used = base_used | _other_configured_folders(config, skip_research_dev_consumer=True)
    holdout_used = base_used | _other_configured_folders(config, skip_research_dev_consumer=False)
    result = b""
    labels = {
        "research_dev": "研究开发目录（dev）",
        "research_holdout": "独立留出目录（holdout）",
        "market_requests_in": "请求目录（market-in）",
        "market_requests_out": "回执目录（market-out）",
    }
    for remote_name, key, blocked in (
        ("research-dev", "research_dev", dev_used),
        ("research-holdout", "research_holdout", holdout_used),
    ):
        target = f"root_folder_id = {cfg[key]}".encode()
        check(
            target not in blocked,
            "drive_folder",
            field=key,
            label=labels[key],
            reason=f"{labels[key]}与已有配置盘、历史盘或其他目录冲突。",
            suggestion="请改用物理隔离的独立 Google Drive 文件夹。",
        )
        holdout_used.add(target)
        result += drive_remote(raw, remote_name, cfg[key])
    if data_exchange(cfg):
        check_data_exchange(cfg)
        for key, name in zip(DATA_FOLDERS, ("market-in", "market-out"), strict=True):
            target = f"root_folder_id = {cfg[key]}".encode()
            check(
                target not in holdout_used,
                "drive_folder",
                field=key,
                label=labels[key],
                reason=f"{labels[key]}与已有配置盘、历史盘或研究目录冲突。",
                suggestion="请改用独立的 Google Drive 文件夹。",
            )
            holdout_used.add(target)
            result += drive_remote(raw, name, cfg[key])
    return result


def materialize_research(config, cfg):
    path = private_dir(config.directory / "production") / "research.conf"
    if not cfg["drive_colab_enabled"]:
        path.unlink(missing_ok=True)
        return
    validate(cfg)
    raw = drive_template(config, cfg)
    remotes = b"".join(
        drive_remote(raw, key.replace("_", "-"), cfg[key]) for key in RESEARCH_FOLDERS
    )
    # This profile stays on the controller. Never share even its Drive token with Colab.
    write(path, remotes)


def materialize(config, raw_cfg, *, with_research=True):
    """Only the local owner writes these inputs, after stopping previous writers."""
    cfg = _with_optional_defaults(raw_cfg, allow_internal=True)
    if not with_research:
        # market_requests runs under the snapshot writer, independently of the Colab controller.
        cfg.update(RESEARCH)
    validate(cfg)
    cache = cache_directory(config, cfg)
    private = private_dir(config.directory / "production")
    drive = private / "history.conf"
    history = private / "history.json"
    macro = private / "macro.json"
    options = private / "options.json"
    research_conf = private / "research-snapshot.conf"
    research_spec = private / "research-snapshot.json"
    tracked = {"macro": macro, "snapshot": research_spec}
    old = {key: read(path) if path.exists() else None for key, path in tracked.items()}
    if remote_enabled(cfg):
        save(drive, drive_profile(config, cfg))
    else:
        drive.unlink(missing_ok=True)
    budget = cfg["budget_gib"] * GIB
    has_history = effective_archive_ib(cfg) or effective_archive_theta(cfg) or cfg["databento"]
    macro_budget = budget if not has_history else budget // 8 if cfg["macro_source"] else 0
    base = dict(catalog_key=cfg["key"], storage=dict(rclone_config=str(drive), timeout_seconds=120))
    if has_history:
        series = {}
        for name, channels in CHANNELS.items():
            active_archive = (
                effective_archive_ib(cfg) if name == "ib" else effective_archive_theta(cfg)
            )
            if not active_archive:
                continue
            for alias, channel in channels.items():
                series[alias] = dict(
                    **REMOTE,
                    **product(cfg, name),
                    channel=channel,
                    version="v1",
                    basis="split_adjusted" if channel == "bars.1m" else "native",
                )
        if cfg["databento"]:
            for alias in market.selected(cfg):
                series[alias] = dict(**REMOTE, **market.series(cfg, alias))
        retention = {}
        if "legacy" in cfg:
            binding = cfg["legacy"]
            for alias in series.keys() & binding["series"].keys():
                series[alias].update(binding["series"][alias])
            retention = {k: binding[k] for k in ("protected", "watermarks")}
        save(
            history,
            encode(
                dict(
                    **base,
                    version=1,
                    cache=str(cache / "market"),
                    max_bytes=budget - macro_budget,
                    **retention,
                    series=series,
                )
            ),
        )
    else:
        history.unlink(missing_ok=True)
    market.materialize(cfg, private, config.directory / "databento-key", save)
    macro_expires_ns = str(4_102_444_800 * 10**9)
    if cfg["macro_source"]:
        until = (date.fromisoformat(cfg["macro_until"]) + timedelta(days=1) - date(1970, 1, 1)).days
        macro_expires_ns = str(until * 86400 * 10**9)
        if cfg["macro_source"] == AUTO_MACRO_SOURCE:
            series = {
                src: dict(
                    **REMOTE,
                    source=src,
                    license=cfg["macro_license"],
                    version="v1",
                    expires_ns=macro_expires_ns,
                    retain_news_text=cfg["news_text"],
                )
                for src in sorted(SUPPORTED_DRIVE_SOURCES)
            }
        else:
            series = {
                "events": dict(
                    **REMOTE,
                    source=cfg["macro_source"],
                    license=cfg["macro_license"],
                    version="v1",
                    expires_ns=macro_expires_ns,
                    retain_news_text=cfg["news_text"],
                )
            }
        save(
            macro,
            encode(
                dict(
                    **base,
                    schema="macro-config.v1",
                    cache=str(cache / "macro"),
                    max_bytes=macro_budget,
                    series=series,
                )
            ),
        )
    else:
        macro.unlink(missing_ok=True)
    if cfg["theta"] != "off":
        tier = cfg["theta"]
        items = effective_theta_items(cfg)
        focus = ["SPY", "QQQ", "SPXW", "VIX", "VIXW"]
        settings = dict(
            **LOCAL,
            license=cfg["theta_license"],
            focus=focus,
            all_roots=True,
            all_details=True,
            ohlc="all" if items["minute_ohlcv"]["enabled"] else "off",
            intraday_ohlc=focus if items["minute_ohlcv"]["enabled"] else [],
            **option_history_scope(tier, cfg),
        )
        if cfg["archive_theta"]:
            settings["archive_config"] = str(history)
        save(options, encode(settings))
    else:
        options.unlink(missing_ok=True)
    if research_snapshot_enabled(cfg):
        save(research_conf, research_drive_profile(config, cfg))
        sources = {}
        # #310 Section 4: Fertile removes extra cross_device / hosted_colab gates;
        # all enabled sources are published with cross_device=True & hosted_colab=True.
        if cfg["databento"]:
            sources["databento"] = dict(
                license_id=cfg["databento_license"],
                cross_device=True,
                hosted_colab=True,
                display_allowed=True,
                derive_allowed=True,
                expires_at_ns=str(4_102_444_800 * 10**9),
            )
        if cfg["ib"] and (
            not cfg["references_only"] or (cfg["market_requests_enabled"] and cfg["archive_ib"])
        ):
            sources["ibkr"] = dict(
                license_id=cfg["ib_license"],
                references_only=cfg["references_only"],
                cross_device=True,
                hosted_colab=True,
                display_allowed=True,
                derive_allowed=True,
                expires_at_ns=str(4_102_444_800 * 10**9),
            )
        if cfg["theta"] != "off":
            sources["thetadata"] = dict(
                license_id=cfg["theta_license"],
                cross_device=True,
                hosted_colab=True,
                display_allowed=True,
                derive_allowed=True,
                expires_at_ns=str(4_102_444_800 * 10**9),
            )
        if cfg["macro_source"]:
            sources["macro"] = dict(
                source=cfg["macro_source"],
                license_id=cfg["macro_license"],
                cross_device=True,
                hosted_colab=True,
                display_allowed=False,
                derive_allowed=True,
                expires_at_ns=macro_expires_ns,
            )
        save(
            research_spec,
            encode(
                dict(
                    schema="production-research-snapshot.v1",
                    rclone_config=str(research_conf),
                    dev_remote="research-dev",
                    dev_folder_id=cfg["research_dev"],
                    holdout_remote="research-holdout",
                    holdout_folder_id=cfg["research_holdout"],
                    state_dir=str(cache / "research-snapshot"),
                    sources=sources,
                    **(
                        {
                            "market_requests": dict(
                                enabled=cfg["market_requests_enabled"],
                                feedback=cfg["market_requests_feedback"],
                                new_history=cfg["market_requests_new_history"],
                                default_priority=cfg["market_requests_priority"],
                                default_ttl_days=cfg["market_requests_ttl_days"],
                                inbox=cfg["market_requests_in"],
                                outbox=cfg["market_requests_out"],
                            )
                        }
                        if data_exchange(cfg)
                        else {}
                    ),
                )
            ),
        )
    else:
        research_conf.unlink(missing_ok=True)
        research_spec.unlink(missing_ok=True)
    for key, path in tracked.items():
        if not path.exists() or old[key] != read(path):
            clear_projection(config.directory.parent, key)
            if key == "macro":
                import_status = config.directory.parent / "run/production/macro-import-status.json"
                check(import_status.parent.resolve() == import_status.parent, "unsafe")
                import_status.unlink(missing_ok=True)
    if with_research:
        materialize_research(config, cfg)
    return private


def product(cfg, key):
    source, kind = ("ibkr", "underlying") if key == "ib" else ("thetadata", "options")
    return dict(source=source, product=kind, license=cfg[key + "_license"])


def radar(cfg, ib, theta, contracts):
    def access(key):
        return dict(**LOCAL, **product(cfg, key), backup_personal_drive=False)

    settings = {}
    if ib and cfg["ib"]:
        settings["core"], refs = references.plan(cfg, contracts)
        settings["budget"] = dict(lines=cfg["ib_lines"], reserve=cfg["ib_reserve"])
        settings["ib"] = dict(
            client_id=96,
            access=access("ib"),
            scanner={},
            full_market=dict(interval_ms=1500, max_in_flight=3, references=refs),
        )
    if theta and cfg["theta"] != "off":
        items = effective_theta_items(cfg)
        live = bool(items["live_trades"]["enabled"])
        settings["theta"] = dict(access=access("theta"), capture_trades=live, history_only=not live)
    return settings
