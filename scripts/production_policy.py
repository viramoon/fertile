"""Compile host grants into the existing Finance configuration formats."""

from datetime import date, timedelta
import json
from pathlib import Path
import re
import secrets
import subprocess

from host_config import check, decode, fields, private_dir, read, write
from host_drive import folder_id, profile
import production_restore as restore

INDEXES = ("SPX", "XSP", "VIX", "VVIX", "RUT", "NDX")
START = {"value": "2020-01-01", "standard": "2016-01-01", "pro": "2012-06-01"}
TOKEN = re.compile(r"[a-z0-9][a-z0-9_.-]{0,63}")
FOLDER = re.compile(r"[A-Za-z0-9_-]{10,160}")
LOCAL = dict(record_local=True, display_live=True, derive_non_display=True)
REMOTE = dict(
    record_local=True, derive_non_display=True, backup_personal_drive=True, archive_remote=True
)
GIB = 1024**3
DEFAULT = dict(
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


def encode(value):
    return json.dumps(value, separators=(",", ":"), sort_keys=True).encode()


def save(path, value):
    if not path.exists() or read(path) != value:
        write(path, value)


def remote_enabled(cfg):
    return bool(cfg["archive_ib"] or cfg["archive_theta"] or cfg["macro_source"])


def folder(value):
    # Accept a Drive folder's 'copy link' output without fetching that URL.
    match = re.fullmatch(
        r"https://drive\.google\.com/drive/(?:u/\d+/)?folders/([\w-]+)(?:\?[^\s]*)?", value
    )
    if match:
        value = match[1]
    check(FOLDER.fullmatch(value), "drive_folder")
    return value


def validate(cfg):
    if "legacy" in cfg:
        fields(cfg, *DEFAULT, "key", "password", "legacy")
        restore.validate(cfg["legacy"], {a for m in CHANNELS.values() for a in m})
        check(cfg["password"] == cfg["legacy"]["remotes"]["history"]["password"], "snapshot")
    else:
        fields(cfg, *DEFAULT, "key", "password")
    for k, value in DEFAULT.items():
        check(type(cfg[k]) is type(value), "production")
    for k in ("key", "password"):
        check(isinstance(cfg[k], str), "production")
    check(1 <= cfg["budget_gib"] <= 1048576, "storage")
    if cfg["cache"]:
        cache = Path(cfg["cache"])
        check(
            re.fullmatch(r"/(?:mnt|media|srv)/[a-zA-Z0-9_./-]{1,240}", cfg["cache"])
            and ".." not in cache.parts
            and cache.as_posix() == cfg["cache"],
            "storage",
        )
    check(TOKEN.fullmatch(cfg["ib_license"]) and TOKEN.fullmatch(cfg["theta_license"]), "license")
    check(cfg["theta"] == "off" or cfg["theta"] in START, "license")
    names = cfg["indexes"]
    check(all(symbol in INDEXES for symbol in names) and len(set(names)) == len(names), "license")
    check(cfg["ib"] or not (names or cfg["vx"] or cfg["archive_ib"]), "license")
    check(cfg["theta"] != "off" or not cfg["archive_theta"], "license")
    if cfg["macro_source"]:
        check(
            TOKEN.fullmatch(cfg["macro_source"]) and TOKEN.fullmatch(cfg["macro_license"]),
            "license",
        )
        until = date.fromisoformat(cfg["macro_until"])
        check(str(until) == cfg["macro_until"] and until.year <= 2261, "license")
    else:
        check(not any(cfg[k] for k in ("macro_license", "macro_until", "news_text")), "license")
    if cfg["key"] or remote_enabled(cfg):
        check(
            FOLDER.fullmatch(cfg["primary"])
            and FOLDER.fullmatch(cfg["backup"])
            and cfg["primary"] != cfg["backup"],
            "drive_folder",
        )
        check(
            re.fullmatch("[a-f0-9]{64}", cfg["key"])
            and restore.PASSWORD.fullmatch(cfg["password"]),
            "snapshot",
        )
    else:
        check(not any(cfg[k] for k in ("primary", "backup", "password")), "snapshot")
    return encode(cfg)


def current(config) -> dict:
    if not config.production.exists():
        return dict(DEFAULT, key="", password="")
    cfg = decode(read(config.production))
    validate(cfg)
    return cfg


def summary(config):
    cfg = current(config)
    # Never return folder identifiers, storage paths, or key material.
    return dict(
        {k: cfg[k] for k in DEFAULT if k not in ("primary", "backup", "cache")},
        remote=bool(cfg["key"]),
        external=bool(cfg["cache"]),
    )


def prepare(config, values, *, uploaded=None):
    fields(values, *DEFAULT)
    old = current(config)
    cfg: dict = dict(values, key=old["key"], password=old["password"])
    if "legacy" in old:
        cfg["legacy"] = old["legacy"]
        for name in CHANNELS:
            check(cfg[name + "_license"] == old[name + "_license"], "license")
    if cfg["cache"] == "keep":
        cfg["cache"] = old["cache"]
    for key in ("primary", "backup"):
        cfg[key] = folder(cfg[key]) if cfg[key] else old[key]
        # Switching an existing archive in place would strand the old catalog.
        check(not old[key] or old[key] == cfg[key], "drive_folder")
    if uploaded is not None:
        restore.import_history(cfg, uploaded, CHANNELS, REMOTE, product)
    fresh = remote_enabled(cfg) and not cfg["key"]
    if fresh:
        check(cfg["primary"] and cfg["backup"], "drive_folder")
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
        check(date.fromisoformat(cfg["macro_until"]) >= date.today(), "license")
    if remote_enabled(cfg):
        drive_profile(config, cfg)
    cache_directory(config, cfg)
    if fresh:
        restore.empty_folders(config, cfg)
    return cfg


def cache_directory(config, cfg):
    if not cfg["cache"]:
        return private_dir(config.root / "cache/history")
    volume = Path(cfg["cache"])
    check(volume.exists() and volume.is_mount() and volume.resolve() == volume, "storage")
    return private_dir(volume / "fertile-history")


def drive_profile(config, cfg):
    raw = profile(read(config.directory / "setup-rclone.conf").decode(), "setup")
    check(b"scope = drive.readonly" not in raw, "drive_config")
    used = {folder_id(raw)}
    library = config.directory / "paper-strategies.conf"
    if library.exists():
        used.add(folder_id(read(library)))
    result = b""
    for name, key in (("history", "primary"), ("history-backup", "backup")):
        target = f"root_folder_id = {cfg[key]}".encode()
        check(target not in used, "drive_folder")
        used.add(target)
        result += raw.replace(b"[setup]", f"[{name}-drive]".encode(), 1).replace(
            folder_id(raw), target, 1
        )
        crypt = cfg["legacy"]["remotes"][name] if "legacy" in cfg else {"password": cfg["password"]}
        result += f"[{name}]\ntype = crypt\nremote = {name}-drive:\n".encode()
        for option, value in sorted(crypt.items()):
            result += f"{option} = {value}\n".encode()
    return result


def materialize(config, cfg):
    """Only the local owner writes these inputs, after stopping previous writers."""
    validate(cfg)
    cache = cache_directory(config, cfg)
    private = private_dir(config.directory / "production")
    drive = private / "history.conf"
    history = private / "history.json"
    macro = private / "macro.json"
    options = private / "options.json"
    if remote_enabled(cfg):
        save(drive, drive_profile(config, cfg))
    else:
        drive.unlink(missing_ok=True)
    budget = cfg["budget_gib"] * GIB
    has_history = cfg["archive_ib"] or cfg["archive_theta"]
    macro_budget = budget if not has_history else budget // 8 if cfg["macro_source"] else 0
    base = dict(catalog_key=cfg["key"], storage=dict(rclone_config=str(drive), timeout_seconds=120))
    if has_history:
        series = {}
        for name, channels in CHANNELS.items():
            if not cfg["archive_" + name]:
                continue
            for alias, channel in channels.items():
                series[alias] = dict(
                    **REMOTE,
                    **product(cfg, name),
                    channel=channel,
                    version="v1",
                    basis="split_adjusted" if channel == "bars.1m" else "native",
                )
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
    if cfg["macro_source"]:
        until = (date.fromisoformat(cfg["macro_until"]) + timedelta(days=1) - date(1970, 1, 1)).days
        grant = dict(
            **REMOTE,
            source=cfg["macro_source"],
            license=cfg["macro_license"],
            version="v1",
            expires_ns=str(until * 86400 * 10**9),
            retain_news_text=cfg["news_text"],
        )
        save(
            macro,
            encode(
                dict(
                    **base,
                    schema="macro-config.v1",
                    cache=str(cache / "macro"),
                    max_bytes=macro_budget,
                    series={"events": grant},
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
            history_start=START[tier],
            trade_quotes=tier != "value",
            daily_greeks=tier != "value",
            minutes=tier == "pro",
        )
        if cfg["archive_theta"]:
            settings["archive_config"] = str(history)
        save(options, encode(settings))
    else:
        options.unlink(missing_ok=True)
    return private


def product(cfg, key):
    source, kind = ("ibkr", "underlying") if key == "ib" else ("thetadata", "options")
    return dict(source=source, product=kind, license=cfg[key + "_license"])


def radar(cfg, ib, theta, contracts):
    def access(key):
        return dict(**LOCAL, **product(cfg, key), backup_personal_drive=False)

    settings = {}
    if ib and cfg["ib"]:
        refs = {k: "2007-01-03" for k in cfg["indexes"]}
        if cfg["vx"]:
            refs.update(contracts)
        settings["core"] = list(refs)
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
