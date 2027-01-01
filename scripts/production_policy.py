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
OPTIONAL = dict(RESEARCH_SNAPSHOT_DEFAULTS, **references.DEFAULTS, **MARKET_REQUESTS)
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
    return bool(cfg["ib"] and cfg["ib_cross_device"])


def effective_ib_hosted_colab(cfg):
    return bool(cfg["ib"] and cfg["ib_cross_device"] and cfg["ib_hosted_colab"])


def effective_theta_cross_device(cfg):
    return bool(cfg["theta"] != "off" and cfg["theta_cross_device"])


def effective_theta_hosted_colab(cfg):
    return bool(cfg["theta"] != "off" and cfg["theta_cross_device"] and cfg["theta_hosted_colab"])


def effective_eq_cross_device(cfg):
    return bool(cfg.get("databento") and cfg["eq_cross_device"])


def effective_eq_hosted_colab(cfg):
    return bool(cfg.get("databento") and cfg["eq_cross_device"] and cfg["eq_hosted_colab"])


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
    merged = dict(OPTIONAL, **upgrade(values))
    expected = set(DEFAULT)
    if allow_internal:
        expected |= {"key", "password"}
        if "legacy" in values:
            expected.add("legacy")
    fields(merged, *expected)
    return merged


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
    targets = [cfg["primary"], cfg["backup"], *(cfg[k] for k in RESEARCH_FOLDERS if cfg[k])]
    for key, label in (("primary", "历史主目录"), ("backup", "历史副本目录")):
        check(
            type(cfg[key]) is str and FOLDER.fullmatch(cfg[key]),
            "drive_folder",
            field=key,
            label=label,
            reason=f"{label}未填写或格式无效。",
            suggestion="请填写有效的独立 Google Drive 文件夹链接或 ID。",
        )
    check(
        all(type(v) is str and FOLDER.fullmatch(v) for v in targets)
        and len(set(targets)) == len(targets),
        "drive_folder",
        field="backup" if cfg["primary"] == cfg["backup"] else "primary",
        label="历史副本目录" if cfg["primary"] == cfg["backup"] else "历史主目录 / 历史副本目录",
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


def option_history_scope(tier):
    """Use the same subscription bounds for the collector and research requests."""
    return dict(
        history_start=START[tier],
        trade_quotes=tier != "value",
        daily_greeks=tier != "value",
        minutes=tier == "pro",
    )


def market_permissions(cfg):
    """A source needs its own archive, development grant and historical coverage."""
    return {
        "databento": bool(
            cfg["databento"]
            and cfg["eq_cross_device"]
            and cfg["eq_archive"]
            and cfg["eq_unmetered"]
            and market.history_starts(cfg)
        ),
        "ibkr": bool(cfg["ib"] and cfg["ib_cross_device"] and cfg["archive_ib"]),
        "thetadata": bool(
            cfg["theta"] != "off" and cfg["theta_cross_device"] and cfg["archive_theta"]
        ),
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


def upgrade(cfg):
    """Only the complete pre-research shape receives defaults. Never repair partial grants."""
    check(type(cfg) is dict, "production")
    # Upgrade persisted folder bindings in memory. There is no second scheduler.
    cfg = {**market.DEFAULTS, **cfg}
    for name in MARKET_REQUESTS:
        previous = name.replace("market_requests_", "data_only_")
        if previous in cfg:
            check(name not in cfg, "production")
            cfg[name] = cfg.pop(previous)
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


def validate(raw_cfg):
    cfg = _with_optional_defaults(raw_cfg, allow_internal=True)
    if "legacy" in cfg:
        restore.validate(cfg["legacy"], {a for m in CHANNELS.values() for a in m})
        check(cfg["password"] == cfg["legacy"]["remotes"]["history"]["password"], "snapshot")
    for k, value in DEFAULT.items():
        check(type(cfg[k]) is type(value), "production", field=k, reason="字段类型无效。")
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
    check(
        cfg["ib_cross_device"] or not cfg["ib_hosted_colab"],
        "license",
        field="ib_hosted_colab",
        label="IBKR 允许托管计算",
        reason="勾选「IBKR 允许托管计算」前须先勾选「IBKR 允许跨机研究」。",
        suggestion="请先勾选「IBKR 允许跨机研究」，或取消勾选「IBKR 允许托管计算」。",
    )
    check(
        cfg["theta_cross_device"] or not cfg["theta_hosted_colab"],
        "license",
        field="theta_hosted_colab",
        label="ThetaData 允许托管 Colab GPU",
        reason="勾选「ThetaData 允许托管 Colab GPU」前须先勾选「ThetaData 允许跨机 24h 研究节点」。",
        suggestion="请先勾选「ThetaData 允许跨机 24h 研究节点」，或取消勾选托管 Colab GPU。",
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
        check(
            cfg["macro_cross_device"] or not cfg["macro_hosted_colab"],
            "license",
            field="macro_hosted_colab",
            label="宏观事件允许托管 Colab GPU",
            reason="勾选「宏观事件允许托管 Colab GPU」前须先勾选「宏观事件允许跨机 24h 研究节点」。",
            suggestion="请先勾选跨机研究节点，或取消勾选托管 Colab GPU。",
        )
    else:
        macro_extras = [
            dict(
                field=k,
                label=label,
                reason="宏观来源未启用（留空）时，关联的宏观许可、正文或跨机/托管项必须保持关闭或留空。",
                suggestion="请先填写宏观来源标识，或清空/取消勾选此项。",
            )
            for k, label in (
                ("macro_license", "宏观归档许可标识"),
                ("macro_until", "宏观许可有效至（UTC）"),
                ("news_text", "许可允许同时保留新闻正文"),
                ("macro_cross_device", "宏观事件允许跨机 24h 研究节点"),
                ("macro_hosted_colab", "宏观事件允许托管 Colab GPU"),
            )
            if cfg[k]
        ]
        if macro_extras:
            raise Refused("license", details=macro_extras)
    if cfg["key"] or remote_enabled(cfg) or cfg["archive_ib"] or cfg["archive_theta"]:
        check_folders(cfg)
        check(
            re.fullmatch("[a-f0-9]{64}", cfg["key"])
            and restore.PASSWORD.fullmatch(cfg["password"]),
            "snapshot",
            field="primary",
            label="历史归档目录与密钥",
            reason="未初始化历史归档密钥，不能为未启用来源单独开启历史归档。",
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
    if "eq_mini_live_only" in cfg or not (cfg.get("eq_summary") or cfg.get("eq_mini")):
        return cfg
    # Rename data_only_* before revoking any request grants. A cross-device
    # flag alone does not establish that another archive can serve requests.
    cfg = upgrade(cfg)
    if cfg["eq_summary"] is True:
        cfg["eq_summary"] = False
        if not (cfg["eq_mini"] or cfg["eq_daily"]):
            cfg.update(
                databento=False,
                eq_cross_device=False,
                eq_hosted_colab=False,
                eq_start="",
                eq_unmetered=False,
            )
            if not any(market_permissions({**DEFAULT, **cfg}).values()):
                cfg.update(market_requests_enabled=False, market_requests_new_history=False)
    if cfg["databento"] and cfg["eq_mini"] and not cfg["eq_daily"] and cfg["eq_start"]:
        cfg["eq_start"] = max(str(market.day(cfg["eq_start"])), market.PRODUCTS["mini"][2])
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
    cfg = current(config)
    # Suggest a first setup in the holder form only. Existing grants, including
    # a disabled source or an empty start for live-only, are not new defaults.
    new_equities = all(
        cfg[k] == value for k, value in market.DEFAULTS.items() if k != "references_only"
    )
    # Never return folder identifiers, storage paths, or key material.
    return dict(
        {
            k: cfg[k]
            for k in DEFAULT
            if k not in RESEARCH
            and k
            not in ("primary", "backup", "cache", "research_dev", "research_holdout", *DATA_FOLDERS)
        },
        drive_colab_enabled=cfg["drive_colab_enabled"],
        mini_default_start=market.PRODUCTS["mini"][2] if new_equities else "",
        remote=bool(cfg["key"]),
        external=bool(cfg["cache"]),
        market_request_sources=market_permissions(cfg),
        market_requests_folders=all(cfg[k] for k in DATA_FOLDERS),
        research_folders=bool(cfg["research_dev"] and cfg["research_holdout"]),
    )


def prepare(config, raw_values, *, uploaded=None):
    old = current(config)
    values = _with_optional_defaults(raw_values, allow_internal=False)
    # Closing the legacy UI must not lose the bindings needed to release a running job.
    if not (raw_values.keys() & RESEARCH.keys()):
        values.update({key: old[key] for key in RESEARCH})
    for key in market.DEFAULTS:
        if key not in raw_values:
            values[key] = old[key]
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
        for flag, label in (
            ("archive_ib", "IBKR 行情和名录双副本归档"),
            ("ib_cross_device", "IBKR 允许跨机研究"),
            ("ib_hosted_colab", "IBKR 允许托管计算"),
        ):
            if cfg[flag] and not old[flag]:
                disabled_new_grants.append(
                    dict(
                        field=flag,
                        label=label,
                        reason="IBKR 只读行情采集当前未启用，不能新开启此项授权。",
                        suggestion="请先勾选「启用 IBKR 只读行情采集」，或取消勾选此项。",
                    )
                )
    if cfg["theta"] == "off":
        for flag, label in (
            ("archive_theta", "ThetaData 逐笔、期权链和研究明细归档"),
            ("theta_cross_device", "ThetaData 允许跨机 24h 研究节点"),
            ("theta_hosted_colab", "ThetaData 允许托管 Colab GPU"),
        ):
            if cfg[flag] and not old[flag]:
                disabled_new_grants.append(
                    dict(
                        field=flag,
                        label=label,
                        reason="ThetaData 当前为「不采集」，不能新开启此项授权。",
                        suggestion="请先选择 ThetaData 订阅档位，或取消勾选此项。",
                    )
                )
    if not cfg["databento"]:
        for flag, label in (
            ("eq_cross_device", "Databento 允许跨机研究快照"),
            ("eq_hosted_colab", "Databento 允许托管计算"),
        ):
            if cfg[flag] and not old[flag]:
                disabled_new_grants.append(
                    dict(
                        field=flag,
                        label=label,
                        reason="Databento 当前未启用，不能新开启此项授权。",
                        suggestion="请先勾选「启用 Databento」，或取消勾选此项。",
                    )
                )
    if disabled_new_grants:
        raise Refused("license", details=disabled_new_grants)
    if uploaded is not None:
        restore.import_history(cfg, uploaded, CHANNELS, REMOTE, product)
    if cfg["databento"] or old["references_only"]:
        cfg["references_only"] = True
    if cfg["databento"] and cfg["eq_live"] and not cfg["eq_official"]:
        try:
            has_live = market.live_symbols(market.definitions(cfg["eq_definitions"]))
        except Refused as exc:
            if not exc.details:
                raise Refused(
                    str(exc),
                    details=[
                        dict(
                            field="eq_definitions",
                            label="手填名录 CSV",
                            reason="手填名录格式或字段无效。",
                            suggestion="请核对名录 CSV 各列格式。",
                        )
                    ],
                ) from None
            raise
        check(
            has_live,
            "market_range",
            field="eq_definitions",
            label="手填名录 CSV",
            reason="启用 MINI 实时分钟订阅时，手工名录须至少包含一个当前交易日有效的标的。",
            suggestion="请补充当前有效的标的记录，或取消勾选实时订阅。",
        )
    fresh = remote_enabled(cfg) and not cfg["key"]
    if fresh:
        check_folders(cfg)
        drive_template(config, cfg)
        cfg["key"] = secrets.token_hex(32)
        cfg["password"] = (
            subprocess.run(
                ["/usr/bin/rclone", "obscure", "-"],
                input=secrets.token_hex(32).encode(),
                stdout=subprocess.PIPE,
                stderr=subprocess.DEVNULL,
                check=True,
                timeout=10,
                env={"PATH": "/usr/bin:/bin", "HOME": str(config.root)},
            )
            .stdout.decode()
            .strip()
        )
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
            reason="当前配置盘 rclone 授权为只读（drive.readonly），无法执行远端加密归档。",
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
    raw = drive_template(config, cfg)
    result = b""
    for name, key in (("history", "primary"), ("history-backup", "backup")):
        result += drive_remote(raw, name + "-drive", cfg[key])
        crypt = cfg["legacy"]["remotes"][name] if "legacy" in cfg else {"password": cfg["password"]}
        result += f"[{name}]\ntype = crypt\nremote = {name}-drive:\n".encode()
        for option, value in sorted(crypt.items()):
            result += f"{option} = {value}\n".encode()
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
        focus = ["SPY", "QQQ", "SPXW", "VIX", "VIXW"]
        settings = dict(
            **LOCAL,
            license=cfg["theta_license"],
            focus=focus,
            all_roots=True,
            all_details=True,
            ohlc="all",
            intraday_ohlc=focus,
            **option_history_scope(tier),
        )
        if cfg["archive_theta"]:
            settings["archive_config"] = str(history)
        save(options, encode(settings))
    else:
        options.unlink(missing_ok=True)
    if research_snapshot_enabled(cfg):
        save(research_conf, research_drive_profile(config, cfg))
        sources = {}
        if cfg["databento"] and cfg["eq_cross_device"]:
            sources["databento"] = dict(
                license_id=cfg["databento_license"],
                cross_device=True,
                hosted_colab=cfg["eq_hosted_colab"],
                display_allowed=True,
                derive_allowed=True,
                expires_at_ns=str(4_102_444_800 * 10**9),
            )

        if (
            cfg["ib"]
            and cfg["ib_cross_device"]
            and (
                not cfg["references_only"] or (cfg["market_requests_enabled"] and cfg["archive_ib"])
            )
        ):
            sources["ibkr"] = dict(
                license_id=cfg["ib_license"],
                references_only=cfg["references_only"],
                cross_device=cfg["ib_cross_device"],
                hosted_colab=cfg["ib_hosted_colab"],
                display_allowed=True,
                derive_allowed=True,
                expires_at_ns=str(4_102_444_800 * 10**9),
            )
        if cfg["theta"] != "off" and cfg["theta_cross_device"]:
            sources["thetadata"] = dict(
                license_id=cfg["theta_license"],
                cross_device=cfg["theta_cross_device"],
                hosted_colab=cfg["theta_hosted_colab"],
                display_allowed=True,
                derive_allowed=True,
                expires_at_ns=str(4_102_444_800 * 10**9),
            )
        if cfg["macro_source"] and cfg["macro_cross_device"]:
            sources["macro"] = dict(
                source=cfg["macro_source"],
                license_id=cfg["macro_license"],
                cross_device=cfg["macro_cross_device"],
                hosted_colab=cfg["macro_hosted_colab"],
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
        live = cfg["theta"] == "pro"
        settings["theta"] = dict(access=access("theta"), capture_trades=live, history_only=not live)
    return settings
