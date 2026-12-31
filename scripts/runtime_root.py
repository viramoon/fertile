"""Resolve the deployment root before reading its runtime configuration."""

import hashlib
import os
import re
import stat
from pathlib import Path

# Frozen from v1.0.0 scripts/supervision.py:SUPPORTED. The installer must
# not import a service release into its privileged control process.
LEGACY = "953f5032a37ac2c108bd0d21737a8b66312855e4"
LEGACY_RUNTIME_KEYS = frozenset(
    """
    FERTILE_RUN_MODE FERTILE_LOG_REMOTE FERTILE_LOG_RETENTION_DAYS FERTILE_LOG_AGE
    FERTILE_LOG_RCLONE FINANCE_ACCOUNTS_PYTHON WEB_PUBLIC_ORIGIN WEB_ADMIN_SESSION_TTL_SECONDS
    WEB_CREDENTIAL_DIR WEB_CREDENTIAL_RECIPIENT_PUBLIC_KEY_FILE FERTILE_ENABLE_ACCOUNTS
    FERTILE_ENABLE_FINANCE_HYPERLIQUID FERTILE_ENABLE_FINANCE_PROJECTOR FERTILE_ENABLE_MARKET_RADAR
    FERTILE_ENABLE_OPTION_HISTORY FERTILE_ENABLE_WEB_NOTIFIER FERTILE_ENABLE_STRATEGY_SYNC
    FERTILE_ENABLE_STRATEGY_PUBLISH IB_GATEWAY_ADDRESS IB_GATEWAY_AUTO_RESTART_TIME
    FERTILE_PROFILE FERTILE_MARKET_SOURCE FERTILE_DATA_ROOT FERTILE_POSTGRES_PORT
    FERTILE_RESEARCH_ROOT FERTILE_WEB_DATABASE FINANCE_API_PORT FINANCE_COLLECTOR_PORT WEB_PORT
    FINANCE_COLLECTOR_CONFIG WEB_REQUIRE_FINANCE FERTILE_HEALTH_CONFIG FERTILE_PUBLIC_ORIGIN
    FERTILE_BACKUP_DAYS FERTILE_BACKUP_WEEKS FERTILE_BACKUP_REMOTE
    """.split()
)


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


def check_release_settings(root, commit):
    if commit != LEGACY:
        return
    path = root / "config/runtime.env"
    if path.parent.resolve() != path.parent:
        raise ValueError("unsafe runtime configuration directory")
    unknown = read_settings(path).keys() - LEGACY_RUNTIME_KEYS
    if unknown:
        raise ValueError("v1.0.0 unknown keys in config/runtime.env: " + ", ".join(sorted(unknown)))


def market_data(root, settings):
    source = settings.get("FERTILE_MARKET_SOURCE", "ib")
    if source not in {"ib", "replay"}:
        raise ValueError("unsupported market source")
    default = root / ("data/replay" if source == "replay" else "data")
    data = Path(settings.get("FERTILE_DATA_ROOT", default))
    if not data.is_absolute():
        raise ValueError("FERTILE_DATA_ROOT must be absolute")
    return source, data


def isolated_lab(root: Path, data: Path, lab: Path) -> bool:
    """Keep the writable lab separate for Web, account listeners and feedback imports."""
    if not lab.is_absolute() or lab.resolve() != lab:
        return False
    reserved = [
        root / name
        for name in ("releases", "backups", "secrets", "config", "run", "strategy-session")
    ]
    for base in {data, root / "data"}:
        reserved.extend(
            base / name
            for name in (
                "private-accounts",
                "private-subaccounts",
                "private-strategies",
                "catalog",
                "finance-state",
                "market-radar",
                "research",
                "research-dispatcher",
            )
        )
    return all(
        not lab.is_relative_to(path) and not path.is_relative_to(lab)
        for path in (p.resolve() for p in reserved)
    )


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


MANAGED_ACCOUNTS_MODULE = "finance/python/fertile_finance/runtime/accounts/managed.py"


def require_managed_accounts(release):
    """Inspect the selected Finance package without importing its broker code."""
    runtime = release / "finance/python/fertile_finance/runtime"
    for path in (release / MANAGED_ACCOUNTS_MODULE, runtime / "accounts/sdk_worker.py"):
        if path.is_symlink() or not path.is_file() or not path.stat().st_size:
            raise ValueError(f"missing host console account component: {path.name}")
    command = release / "finance/scripts/finance-accounts"
    if command.is_symlink() or not command.is_file() or not os.access(command, os.X_OK):
        raise ValueError("missing deployment executable: finance-accounts")
    needs_errors = False
    for name, marker, description in (
        ("accounts/__main__.py", b"--managed", "managed account poller"),
        ("accounts/sdk_worker.py", b"--onboard", "managed account SDK worker"),
        ("accounts/ibkr.py", b"def onboarding(", "managed IBKR verification"),
        ("subaccount_coordinator.py", b"def onboard_ibkr(", "managed IBKR enrollment"),
    ):
        path = runtime / name
        content = path.read_bytes() if not path.is_symlink() and path.is_file() else b""
        if marker not in content:
            raise ValueError(f"missing {description}")
        needs_errors |= b".errors import category" in content
    if needs_errors:
        path = runtime / "accounts/errors.py"
        if path.is_symlink() or not path.is_file() or b"def category(" not in path.read_bytes():
            raise ValueError("missing host console account component: errors.py")


def managed_accounts(root, settings):
    """Production can keep its replay collector without connecting a replay account."""
    enabled = settings.get("FERTILE_ENABLE_ACCOUNTS")
    managed = settings.get("FERTILE_MANAGED_ACCOUNTS")
    if enabled not in (None, "0", "1") or managed not in (None, "0", "1"):
        raise ValueError("account switches must be 0 or 1")
    if enabled == "0" or managed == "0":
        return False
    if managed == "1" or settings.get("FERTILE_MARKET_SOURCE", "ib") == "ib":
        return True
    # Upgrades retain the role recorded by the original production installer.
    marker = root / "secrets/production.enabled"
    if not os.path.lexists(marker):
        return False
    info = marker.lstat()
    if (
        not stat.S_ISREG(info.st_mode)
        or stat.S_IMODE(info.st_mode) != 0o600
        or info.st_nlink != 1
        or info.st_size != len(b"production-v1\n")
        or marker.resolve() != marker
        or marker.read_bytes() != b"production-v1\n"
    ):
        raise ValueError("invalid production role for managed accounts")
    return True


def account_root(root, settings):
    source, data = market_data(root, settings)
    if source == "replay" and managed_accounts(root, settings):
        if data.resolve() == (root / "data").resolve():
            raise ValueError("separate replay storage is required for managed accounts")
        return root / "data"
    return data


def account_mode(root, settings, release):
    """Never activate a dormant hand-written plan just by installing a new release."""
    manual = settings.get("FERTILE_ENABLE_ACCOUNTS", "0")
    if manual not in ("0", "1"):
        raise ValueError("FERTILE_ENABLE_ACCOUNTS must be 0 or 1")
    if release and managed_accounts(root, settings):
        try:
            require_managed_accounts(release)
        except (OSError, ValueError):
            # Old gitlinks can still use the explicitly configured manual reader.
            # Packaging a new console requires the full SDK and fails independently.
            pass
        else:
            if manual == "1" and os.path.lexists(root / "secrets/accounts.json"):
                return "mixed"
            return "managed"
    return "manual" if manual == "1" else "off"


def account_generation(root, source, mode="manual"):
    """A shared service-plan guard over public file metadata only, never credential contents."""
    directory = root / "secrets"
    if directory.resolve() != directory or not directory.is_dir():
        raise ValueError("invalid private configuration directory")
    # A single managed writer hot-reloads channels.json. Pin only the immutable
    # service contract so onboarding never invalidates a running API or unit.
    if mode == "managed":
        return hashlib.sha256(f"managed-accounts-v1:{source}".encode()).hexdigest()
    names = ["accounts.json"]
    if source == "ib":
        names.extend(("ibkr.env", "ibkr-paper.env"))
    parts = [source] if mode == "manual" else [source, mode]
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


RESEARCH_VIEWS_VOLUME = "${root}/run/research-dispatcher/views"
PLAN_VIEWS_MODULE = "finance/python/fertile_finance/runtime/research/plan_views.py"


def service_volumes(row, settings, *, release=None, mode="manual"):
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
    managed = mode in ("managed", "mixed")
    enabled = managed or settings.get("FERTILE_ENABLE_ACCOUNTS") == "1"
    accounts = row.get("accounts_volume")
    if accounts and enabled:
        if row["name"] != "finance-api" or accounts != "${data}/private-accounts":
            raise ValueError("invalid accounts volume")
        volumes[accounts] = "ro"
    # Only a paired Finance release can consume the dispatcher's sanitized views.
    # Keep both legacy releases and the dispatcher's private state out of this mount.
    views = row.get("research_views_volume")
    if views:
        if row["name"] != "finance-api" or views != RESEARCH_VIEWS_VOLUME:
            raise ValueError("invalid research views volume")
        if release is not None and (release / PLAN_VIEWS_MODULE).is_file():
            volumes[views] = "ro"
    ledger = row.get("subaccounts_volume")
    if ledger and enabled:
        if (
            row["name"] not in {"finance-api", "host-setup"}
            or ledger != "${data}/private-subaccounts"
        ):
            raise ValueError("invalid subaccounts volume")
        volumes[ledger] = "rw"
    if managed:
        if row["name"] == "host-setup":
            # The host publishes channels.json. Only finance-accounts owns ledger.sqlite3.
            volumes.update(row["managed_account_volumes"])
        for path in list(volumes):
            if row["name"] == "finance-accounts" or path in (
                "${data}/private-subaccounts",
                "${data}/private-accounts",
            ):
                volumes[path.replace("${data}", "${account_data}")] = volumes.pop(path)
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
