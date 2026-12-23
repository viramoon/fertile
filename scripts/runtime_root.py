"""Resolve the deployment root before reading its runtime configuration."""

import hashlib
import os
import re
import stat
from pathlib import Path


def resolve_root():
    # Keep the lookup order in sync with runtime-root.sh.
    if root := os.environ.get("FERTILE_ROOT"):
        return Path(root)
    if box := os.environ.get("FERTILE_BOX_HOME"):
        return Path(box) / "fertile"
    if os.environ.get("FERTILE_PROFILE") == "stable":
        return Path("/var/lib/fertile")
    return Path("/home/box/fertile")


def deployment_identity(data):
    """Keep only verifiable, public deployment fields, including across status versions."""
    if not isinstance(data, dict):
        data = {}
    profile = data.get("profile")
    source = data.get("market_source")
    release = data.get("release")
    return {
        "profile": profile if profile in ("cloudbox", "stable") else None,
        "market_source": source if source in ("ib", "replay") else None,
        "release": release
        if isinstance(release, str) and re.fullmatch(r"[0-9a-f]{40}", release)
        else None,
    }


def parse_settings(lines, *, keys=None):
    """Apply the same public assignment syntax after each caller opens its own file."""
    result = {}
    for raw in lines:
        line = raw.strip()
        if not line or line.startswith("#"):
            continue
        key, sep, value = line.partition("=")
        if keys is not None and key not in keys:
            continue
        if not sep or not re.fullmatch(r"[A-Z_][A-Z_0-9]*", key):
            raise ValueError("invalid runtime.env assignment")
        if value.startswith(('"', "'")) and value.endswith(value[0]):
            value = value[1:-1]
        result[key] = value
    return result


def read_settings(path, *, private=False):
    try:
        fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    except FileNotFoundError:
        if private:
            raise
        return {}
    with os.fdopen(fd) as stream:
        info = os.fstat(fd)
        if not stat.S_ISREG(info.st_mode) or (
            private and (stat.S_IMODE(info.st_mode) != 0o600 or info.st_uid != os.getuid())
        ):
            raise ValueError(f"invalid runtime configuration file: {path.name}")
        return parse_settings(stream)


def market_data(root, settings):
    source = settings.get("FERTILE_MARKET_SOURCE", "ib")
    if source not in {"ib", "replay"}:
        raise ValueError("unsupported market source")
    default = root / ("data/replay" if source == "replay" else "data")
    data = Path(settings.get("FERTILE_DATA_ROOT", default))
    if not data.is_absolute():
        raise ValueError("FERTILE_DATA_ROOT must be absolute")
    return source, data


def restored_strategy_data(root, settings):
    return bool(
        re.fullmatch(r"web_rollback_[0-9a-f]{40}", settings.get("FERTILE_WEB_DATABASE", "web"))
        or any(
            re.fullmatch(r"data-paper-rollback-[0-9a-f]{40}", part)
            for part in Path(settings.get("FERTILE_DATA_ROOT", "")).parts
        )
        or os.path.lexists(root / "migration-rollback.sha")
    )


def strategy_database_version(root):
    """Only the controller reads the Web credentials. Consumers may check file identity."""
    try:
        info = (root / "secrets/web-database.env").lstat()
    except FileNotFoundError:
        return None
    return [info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns, info.st_ctime_ns]


def host_database_binding(version):
    """Bind a manual grant to the controller's metadata snapshot, including absence."""
    if version is None:
        return ""
    return hashlib.sha256(":".join(map(str, version)).encode("ascii")).hexdigest()


def account_generation(root, source):
    """A shared service-plan guard over public file metadata only, never credential contents."""
    directory = root / "secrets"
    if directory.resolve() != directory or not directory.is_dir():
        raise ValueError("invalid private configuration directory")
    names = ["accounts.json"]
    if source == "ib":
        names.extend(("ibkr.env", "ibkr-paper.env"))
    parts = [source]
    for name in names:
        try:
            info = (directory / name).lstat()
        except FileNotFoundError:
            if name == "accounts.json":
                raise ValueError("missing accounts configuration") from None
            parts.append("absent")
            continue
        if (
            not stat.S_ISREG(info.st_mode)
            or info.st_nlink != 1
            or stat.S_IMODE(info.st_mode) != 0o600
        ):
            raise ValueError("invalid private configuration permissions")
        parts.append(
            str((name, info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns, info.st_ctime_ns))
        )
        # Keep the same precedence as ibkr_config._open_secret. Only missing
        # unified files allow fallback to the legacy Paper secret.
        if name == "ibkr.env":
            break
    return hashlib.sha256("\x00".join(parts).encode()).hexdigest()


def option_history_enabled(settings):
    value = settings.get("FERTILE_ENABLE_OPTION_HISTORY", "0")
    if value not in ("0", "1"):
        raise ValueError("FERTILE_ENABLE_OPTION_HISTORY must be 0 or 1")
    if value == "1" and (
        settings.get("FERTILE_ENABLE_MARKET_RADAR") != "1"
        or settings.get("FERTILE_MARKET_SOURCE", "ib") != "ib"
    ):
        raise ValueError("option history requires the market radar and a non-replay source")
    return value == "1"


def option_generation(root):
    """Pin both private files together. The system installer only inspects metadata."""
    directory = root / "secrets"
    if directory.resolve() != directory or not directory.is_dir():
        raise ValueError("invalid private configuration directory")
    parts = []
    for name in ("market-radar.yaml", "option-history.json"):
        info = (directory / name).lstat()
        if (
            not stat.S_ISREG(info.st_mode)
            or info.st_nlink != 1
            or stat.S_IMODE(info.st_mode) != 0o600
            or info.st_size > 1024 * 1024
        ):
            raise ValueError("invalid option configuration permissions or size")
        parts.append(
            str((name, info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns, info.st_ctime_ns))
        )
    return hashlib.sha256("\x00".join(parts).encode()).hexdigest()


def service_volumes(row, settings):
    """Share the opt-in volume selection between both process managers."""
    volumes = dict(row.get("volumes", {}))
    radar = row.get("market_radar_volume")
    if radar and settings.get("FERTILE_ENABLE_MARKET_RADAR") == "1":
        if row["name"] != "finance-api" or radar != "${data}/market-radar":
            raise ValueError("invalid market radar volume")
        volumes[radar] = "rw"
    options = row.get("options_volume")
    if options and option_history_enabled(settings):
        if row["name"] != "finance-options" or options != "${data}/market-radar":
            raise ValueError("invalid option history volume")
        volumes[options] = "rw"
    accounts = row.get("accounts_volume")
    if accounts and settings.get("FERTILE_ENABLE_ACCOUNTS") == "1":
        if row["name"] != "finance-api" or accounts != "${data}/private-accounts":
            raise ValueError("invalid accounts volume")
        volumes[accounts] = "ro"
    return volumes


def research_root(root, data, settings):
    base = root / "data/research"
    research = Path(settings.get("FERTILE_RESEARCH_ROOT", base))
    if (
        not (research.is_relative_to(base) or research == data.resolve() / "research")
        or research.resolve() != research
    ):
        raise ValueError(
            "FERTILE_RESEARCH_ROOT must be a concrete path within fertile data/research or at FERTILE_DATA_ROOT/research"
        )
    return research
