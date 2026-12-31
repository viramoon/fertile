"""Local, single-user supervisor control through its private Unix-domain RPC socket."""

import argparse
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing, contextmanager
import ctypes
import fcntl
import hashlib
from http.client import HTTPException
from ipaddress import ip_address
import json
import os
from pathlib import Path
import re
import resource
import select
from pwd import getpwuid
import shlex
import shutil
import signal
import sqlite3
import stat
from string import Template
import subprocess
import sys
import tempfile
import time
from urllib.error import HTTPError, URLError
from urllib.parse import parse_qsl, quote, unquote, urlsplit
from urllib.request import Request
from xmlrpc.client import Fault

try:
    import yaml
    import supervisor
except ModuleNotFoundError as error:
    advice = "Use scripts/fertile with the control Python from scripts/setup-supervisor.sh"
    if error.name == "yaml":
        sys.exit(
            f"fertile: PyYAML is missing. {advice}, "
            "or ask an administrator to install python3-yaml on Debian/Ubuntu."
        )
    if error.name == "supervisor":
        sys.exit(f"fertile: supervisor is missing. {advice}.")
    raise

SCRIPTS = Path(__file__).resolve().parent
IS_CHILD_LAUNCHER = __name__ == "__main__" and sys.argv[1:2] == ["_exec"]
if IS_CHILD_LAUNCHER:
    # Rendered launchers are standalone copies and inherit the resolved root.
    ROOT = Path(os.environ["FERTILE_ROOT"]).resolve()
else:
    from http_deadline import build_opener
    from runtime_root import resolve_root
    from supervisor_rpc import MAX_STOP_SECONDS, SupervisorRPC

    ROOT = resolve_root().resolve()
RUN = ROOT / "run"
LOGS = ROOT / "logs"
CONF = RUN / "supervisord.conf"
SNAPSHOT = RUN / "services.json"
BINDIR = Path(os.environ.get("FERTILE_SUPERVISOR_BIN", ROOT / "tools/supervisor/bin"))
NAME = re.compile(r"[a-zA-Z][a-zA-Z0-9_-]*\Z")
SETTING = re.compile(r"[A-Z_][A-Z_0-9]*\Z")
EXTERNAL_PROGRAMS = {"cloudflared", "tunnel", "viramoon-site", "watchdog", "viramoon-watchdog"}
CALENDAR_SETTINGS = {
    "WEB_OPENAI_CALENDAR_KEY_FILE",
    "WEB_OPENAI_CALENDAR_MODEL",
    "WEB_OPENAI_CALENDAR_RESERVE_MICROUSD",
    "WEB_OPENAI_RATE_CARD",
    "WEB_OPENAI_OTHER_RESERVED_MICROUSD",
}
GUEST_DIRECTORY = "WEB_GUEST_BOARD_DIR"
RESEARCH_VIEWS = "FINANCE_RESEARCH_VIEWS_ROOT"
LAB_SETTINGS = {"WEB_STRATEGY_LAB_PYTHON", "FERTILE_LAB_ROOT"}
WEB_ONLY_SETTINGS = {"WEB_RESEARCH_LIBRARY_FILE", *CALENDAR_SETTINGS, *LAB_SETTINGS}
WEB_RUNTIME_SETTINGS = {
    "WEB_PUBLIC_ORIGIN",
    "WEB_ADMIN_SESSION_TTL_SECONDS",
    "WEB_CREDENTIAL_DIR",
    "WEB_CREDENTIAL_RECIPIENT_PUBLIC_KEY_FILE",
    *WEB_ONLY_SETTINGS,
}
SMTP_PRIMARY_FILE = "web-smtp-primary.env"
SMTP_ACCOUNT_SETTINGS = {
    "WEB_SMTP_HOST",
    "WEB_SMTP_PORT",
    "WEB_SMTP_TLS",
    "WEB_SMTP_FROM",
    "WEB_SMTP_TO",
    "WEB_SMTP_CREDENTIAL_FILE",
}
NOTIFIER_SETTINGS = {
    *SMTP_ACCOUNT_SETTINGS,
    "WEB_SMTP_TIMEOUT_SECONDS",
    "WEB_NOTIFIER_QUIET_TIME_ZONE",
    "WEB_NOTIFIER_QUIET_START",
    "WEB_NOTIFIER_QUIET_END",
    "WEB_NOTIFIER_COOLDOWN_SECONDS",
    "WEB_NOTIFIER_NORMAL_HOURLY_LIMIT",
    "WEB_NOTIFIER_URGENT_HOURLY_LIMIT",
    "WEB_NOTIFIER_URGENT_BYPASS_QUIET",
}
OBSERVATION_SETTINGS = {
    "FERTILE_RUN_MODE",
    "FERTILE_LOG_REMOTE",
    "FERTILE_LOG_RETENTION_DAYS",
    "FERTILE_LOG_AGE",
    "FERTILE_LOG_RCLONE",
    "FINANCE_ACCOUNTS_PYTHON",
}
ENABLE_SETTINGS = {
    "FERTILE_ENABLE_ACCOUNTS",
    "FERTILE_MANAGED_ACCOUNTS",
    "FERTILE_ENABLE_FINANCE_HYPERLIQUID",
    "FERTILE_ENABLE_FINANCE_PROJECTOR",
    "FERTILE_ENABLE_MARKET_RADAR",
    "FERTILE_ENABLE_OPTION_HISTORY",
    "FERTILE_ENABLE_RESEARCH_DISPATCHER",
    "FERTILE_ENABLE_WEB_NOTIFIER",
    "FERTILE_ENABLE_STRATEGY_SYNC",
    "FERTILE_ENABLE_STRATEGY_PUBLISH",
}
ROLLBACK_DB_ENV_FILE = "web-rollback-database.env"
IB_RUNTIME_SETTINGS = {"IB_GATEWAY_ADDRESS", "IB_GATEWAY_AUTO_RESTART_TIME"}
SUPPORTED = {
    *OBSERVATION_SETTINGS,
    *WEB_RUNTIME_SETTINGS,
    *ENABLE_SETTINGS,
    *IB_RUNTIME_SETTINGS,
    "FERTILE_PROFILE",
    "FERTILE_MARKET_SOURCE",
    "FERTILE_DATA_ROOT",
    "FERTILE_POSTGRES_PORT",
    "FERTILE_RESEARCH_ROOT",
    "FERTILE_WEB_DATABASE",
    "FINANCE_API_PORT",
    "FINANCE_COLLECTOR_PORT",
    "WEB_PORT",
    "FINANCE_COLLECTOR_CONFIG",
    "WEB_REQUIRE_FINANCE",
    "FERTILE_HEALTH_CONFIG",
    "FERTILE_PUBLIC_ORIGIN",
    "FERTILE_BACKUP_DAYS",
    "FERTILE_BACKUP_WEEKS",
    "FERTILE_BACKUP_REMOTE",
}
INHERIT = {
    *(
        SUPPORTED
        - WEB_RUNTIME_SETTINGS
        - ENABLE_SETTINGS
        - IB_RUNTIME_SETTINGS
        - OBSERVATION_SETTINGS
    ),
    "HOME",
    "PATH",
    "LANG",
    "LC_ALL",
    "TZ",
    "USER",
    "LOGNAME",
    "FERTILE_BOX_HOME",
    "FERTILE_ROOT",
    "LD_LIBRARY_PATH",
    "UV_CACHE_DIR",
    "FERTILE_CONTROL_PYTHON",
    "FERTILE_SUPERVISOR_BIN",
    "FERTILE_SERVICE_MANIFEST",
    "SSL_CERT_FILE",
    "CURL_CA_BUNDLE",
    "XDG_RUNTIME_DIR",
    "PYTHONDONTWRITEBYTECODE",
}


def atomic(path, content):
    encoded = content.encode()
    if path.is_file() and path.read_bytes() == encoded:
        return
    path.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.NamedTemporaryFile(dir=path.parent, delete=False) as f:
        temp = Path(f.name)
        try:
            f.write(encoded)
            f.flush()
            os.fsync(f.fileno())
            os.replace(temp, path)
            directory = os.open(path.parent, os.O_RDONLY | os.O_DIRECTORY)
            try:
                os.fsync(directory)
            finally:
                os.close(directory)
        finally:
            temp.unlink(missing_ok=True)


def read_env(path, secret=False):
    fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    with os.fdopen(fd) as stream:
        info = os.fstat(fd)
        if not stat.S_ISREG(info.st_mode) or (
            secret and (stat.S_IMODE(info.st_mode) != 0o600 or info.st_uid != os.getuid())
        ):
            raise ValueError(f"expected a user-owned mode 0600 regular file: {path}")
        result = {}
        for line in stream:
            line = line.strip()
            if not line or line.startswith("#"):
                continue
            key, sep, value = line.partition("=")
            if not sep or not SETTING.fullmatch(key):
                raise ValueError(f"invalid assignment in {path}")
            if value.startswith(('"', "'")) and value.endswith(value[0]):
                value = value[1:-1]
            result[key] = value
        return result


RPC_TIMEOUT = 3.0


def connection():
    return SupervisorRPC(RUN / "supervisor.sock", RPC_TIMEOUT)


class ManagerUnavailable(RuntimeError):
    """The configured daemon still exists, but its socket is not listening."""


def daemon_pid():
    try:
        return connection().getPID()
    except (FileNotFoundError, ConnectionRefusedError):
        # A removed socket alone does not establish that it is safe to start a
        # second manager. Ignore pidfiles left behind by a crash or a reused PID.
        try:
            recorded = int((RUN / "supervisord.pid").read_text().strip())
            args = Path(f"/proc/{recorded}/cmdline").read_bytes().split(b"\0")
        except (FileNotFoundError, ProcessLookupError):
            return 0
        if os.fsencode(CONF) in args and any(
            os.path.basename(arg) == b"supervisord" for arg in args
        ):
            raise ManagerUnavailable("supervisord is present but its control socket is unavailable")
        return 0


def release_path():
    current = ROOT / "current"
    if not current.exists() and os.environ.get("FERTILE_SERVICE_MANIFEST"):
        return SCRIPTS.parent
    resolved = current.resolve(strict=True)
    if not current.is_symlink() or resolved.parent != (ROOT / "releases").resolve():
        raise ValueError("current must link to a directory under releases/")
    return resolved


def is_private_file(st):
    return (
        stat.S_ISREG(st.st_mode) and stat.S_IMODE(st.st_mode) == 0o600 and st.st_uid == os.getuid()
    )


def check_secret(path):
    try:
        return "" if is_private_file(path.lstat()) else "invalid_credentials_permissions"
    except FileNotFoundError:
        return "needs_credentials"


def isolated_strategy_mode(mode):
    if mode in ("pull", "publish"):
        raise ValueError("disable strategy sync and publication for an isolated rollback")
    return "isolated"


def strategy_mode(settings):
    """Default to a consumer. Never infer a publication grant from a file."""
    from runtime_root import restored_strategy_data

    sync = settings.get("FERTILE_ENABLE_STRATEGY_SYNC")
    publish = settings.get("FERTILE_ENABLE_STRATEGY_PUBLISH", "0")
    if sync not in (None, "0", "1") or publish not in ("0", "1"):
        raise ValueError("strategy sync settings must be 0 or 1")
    if publish == "1" and sync != "1":
        raise ValueError("strategy publication requires explicit strategy sync")
    if sync == "0":
        return "disabled"
    mode = "auto_pull" if sync is None else "publish" if publish == "1" else "pull"
    if restored_strategy_data(ROOT, settings):
        return isolated_strategy_mode(mode)
    return mode


def strategy_database_version():
    """Launchers may stat the web configuration, but must never receive its values."""
    from runtime_root import strategy_database_version as version

    return version(ROOT)


def strategy_database_isolated(web):
    """Recognize the Web SQLx 0.8.6 PostgreSQL target without connecting or logging it."""
    target = web.get("DATABASE_URL", "")
    if not re.match(r"^postgres(?:ql)?://", target, re.IGNORECASE) or re.search(
        r"[\s#\\\x00-\x1f\x7f]|%(?![0-9a-fA-F]{2})", target
    ):
        raise ValueError
    url = urlsplit(target)
    authority = url.netloc.rsplit("@", 1)[-1]
    if (
        url.netloc.count("@") > 1
        or (url.netloc and not url.hostname)
        or re.search(r"[<>^|]", authority)
        or (authority.startswith("[") and not re.fullmatch(r"\[[^\]]+\](?::[0-9]+)?", authority))
        or url.port == 0
    ):
        raise ValueError
    # Python accepts IPv6 zone identifiers. SQLx rejects them in a bracketed
    # authority. Leave percent-encoded credentials and Unix sockets alone.
    if authority.startswith("[") and (
        "%" in authority or ip_address(url.hostname or "").version != 6
    ):
        raise ValueError
    # The SQLx parser decodes credentials and Unix sockets as UTF-8. A URL
    # parser can normalize dot segments before selecting the database.
    if "\0" in unquote(url.netloc, errors="strict"):
        raise ValueError
    path = unquote(url.path.lstrip("/"), errors="strict")
    if path in {".", ".."} or "/" in path or "\0" in path:
        raise ValueError
    # The service supplies PGDATABASE=web by default. An explicit empty
    # dbname overrides it and PostgreSQL then falls back to the user name.
    default = web.get("PGDATABASE", "web")
    options = {}
    for key, value in parse_qsl(url.query, keep_blank_values=True, errors="strict"):
        if (
            "\0" in key
            or "\0" in value
            or (key in {"dbname", "user"} and (not value.strip() or key in options))
        ):
            raise ValueError
        # Parse every occurrence, including options overridden later in the URI.
        if key in {"port", "statement-cache-capacity"}:
            if not re.fullmatch(r"\+?[0-9]+", value):
                raise ValueError
            number = int(value)
            if not (1 <= number <= 65535 if key == "port" else number < 2**64):
                raise ValueError
        elif key == "hostaddr":
            if "%" in value:
                raise ValueError
            ip_address(value)
        elif key in {"sslmode", "ssl-mode"} and value.lower() not in {
            "disable",
            "allow",
            "prefer",
            "require",
            "verify-ca",
            "verify-full",
        }:
            raise ValueError
        options[key] = value
    database = options.get("dbname", "")
    if not (authority or path or database or options.get("host") or options.get("hostaddr")):
        raise ValueError
    if any(re.fullmatch(r"web_rollback_[0-9a-f]{40}", name) for name in (default, path, database)):
        return True
    if not (database or path or default) or (database and path and database != path):
        raise ValueError
    return False


def external_strategy_guard(mode):
    # A separate systemd restore uses the ordinary web secret, leaving
    # FERTILE_WEB_DATABASE unset. Only the controller interprets its target.
    if mode in ("disabled", "legacy", "isolated"):
        return mode, None
    try:
        version = strategy_database_version()
        if version is None:
            return mode, None
        web = read_env(ROOT / "secrets/web-database.env", secret=True)
        if version != strategy_database_version():
            return "unconfirmed", None
        isolated = strategy_database_isolated(web)
    except (OSError, ValueError):
        return "unconfirmed", None
    if isolated:
        return isolated_strategy_mode(mode), version
    return mode, version


def strategy_skip(mode, data):
    """A fresh, unconfigured host stays offline. Losing a binding's credentials is visible."""
    if mode in ("disabled", "isolated", "legacy"):
        return "disabled"
    if mode == "unconfirmed":
        return "invalid_database_configuration"
    path = ROOT / "secrets/paper-strategies.conf"
    try:
        try:
            info = path.lstat()
        except FileNotFoundError:
            if mode == "auto_pull":
                try:
                    (data / "private-strategies/.destination").lstat()
                except FileNotFoundError:
                    return "disabled"
            return "needs_credentials"
        if not is_private_file(info) or info.st_nlink != 1 or path.resolve() != path:
            return "invalid_credentials_permissions"
    except (OSError, RuntimeError):
        return "invalid_credentials_permissions"
    return ""


def strategy_selection(mode, data):
    """Check local readiness first so offline instances need no web credentials."""
    skip = strategy_skip(mode, data)
    if skip == "disabled":
        return mode, skip, None
    guarded, version = external_strategy_guard(mode)
    if guarded != mode:
        skip = strategy_skip(guarded, data)
    return guarded, skip, version


def strategy_plan_changed(service):
    """Prevent an automatic restart from reusing a superseded publication grant."""
    from runtime_root import read_settings

    try:
        settings = read_settings(ROOT / "config/runtime.env")
        settings.update(service["strategy_overrides"])
        source, data = market_data(settings)
        mode = strategy_mode(settings)
        if service["skip"] == "disabled":
            # A skipped snapshot can only be inspected by the controller.
            # A new source or mount alone does not make an offline host unhealthy.
            return strategy_selection(mode, data)[1] != "disabled"
        pull_only = "--pull-only" in service["command"]
        original = service.get("strategy_mode", "pull" if pull_only else "publish")
        return (
            mode != original
            or (mode != "publish") != pull_only
            or service["env"]["FERTILE_MARKET_SOURCE"] != source
            or service["env"]["FERTILE_DATA_ROOT"] != str(data)
            or service.get("strategy_database_version") != strategy_database_version()
            or strategy_skip(mode, data) != service["skip"]
        )
    except (OSError, ValueError, KeyError):
        return True


def radar_version(path):
    info = path.lstat()
    return [info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns, info.st_ctime_ns]


def port(value):
    n = int(value)
    if not 1 <= n <= 65535:
        raise ValueError("port outside valid range")
    return str(n)


def validate_web_database(name):
    if not re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]{0,62}", name) or name in {
        "postgres",
        "template0",
        "template1",
    }:
        raise ValueError("invalid FERTILE_WEB_DATABASE")


def active_programs(api):
    api.manager_identity()
    rows = api.getAllProcessInfo()
    if any(
        {row["name"], row["group"]} & EXTERNAL_PROGRAMS
        and (row["pid"] or row["statename"] not in {"STOPPED", "FATAL"})
        for row in rows
    ):
        raise RuntimeError(
            "A legacy supervisor contains a running Ruler-managed service. Ruler must resolve ownership first."
        )
    return rows


def runtime_settings():
    runtime = ROOT / "config/runtime.env"
    from runtime_root import read_settings

    settings = read_settings(runtime)
    if settings.keys() - SUPPORTED:
        raise ValueError(
            "unknown key in config/runtime.env: " + ", ".join(sorted(settings.keys() - SUPPORTED))
        )
    settings.update({k: os.environ[k] for k in SUPPORTED if k in os.environ})
    return settings


def market_data(settings):
    from runtime_root import market_data as resolve_market

    return resolve_market(ROOT, settings)


def manifest_rows(path):
    document = yaml.safe_load(path.read_text())
    rows = document["services"]
    names = [row["name"] for row in rows]
    if len(set(names)) != len(names) or any(not NAME.fullmatch(name) for name in names):
        raise ValueError("invalid or duplicate service name in manifest")
    return {row["name"]: row for row in rows}


def ibkr_selection(config):
    return dict(mode=config.mode, secret_version=list(config.secret_version or ()))


def guest_publication_directory():
    # Also called by the standalone child launcher after an upgrade or restart.
    marker = ROOT / "secrets/production.enabled"
    if (
        check_secret(marker)
        or marker.resolve() != marker
        or marker.stat().st_nlink != 1
        or marker.stat().st_size != len(b"production-v1\n")
        or marker.read_bytes() != b"production-v1\n"
    ):
        raise ValueError("invalid production marker for guest board")
    path = ROOT / "secrets/guest-board"
    path.mkdir(mode=0o700, exist_ok=True)
    info = path.lstat()
    if (
        path.resolve() != path
        or not stat.S_ISDIR(info.st_mode)
        or stat.S_IMODE(info.st_mode) != 0o700
        or info.st_uid != os.getuid()
    ):
        raise ValueError("invalid guest board directory")
    return str(path)


def local_environment(service):
    if "strategy_overrides" in service and (service["skip"] or strategy_plan_changed(service)):
        raise ValueError("strategy sync settings changed. Rebuild the service plan")
    env = dict(service["env"])
    if service["env_file"]:
        settings = read_env(ROOT / "secrets" / service["env_file"], secret=True)
        if database := service.get("rollback_external_database"):
            if settings.keys() != {"DATABASE_URL"} or not rollback_database_url(
                settings["DATABASE_URL"], database
            ):
                raise ValueError(
                    "external rollback DATABASE_URL must explicitly select the restored database"
                )
        # The shared database file must not grant an optional Web capability
        # or forward its paths to the notifier.
        env.update(
            {
                key: value
                for key, value in settings.items()
                if key not in WEB_ONLY_SETTINGS and key != RESEARCH_VIEWS
            }
        )
    # Publication scope belongs to this machine, never to a shared env file,
    # notifier, market feed selection or a credential imported from a backup.
    env.pop(GUEST_DIRECTORY, None)
    if "WEB_STATIC_ROOT" in service["env"]:
        planned = service["env"].get(GUEST_DIRECTORY)
        if planned or os.path.lexists(ROOT / "secrets/production.enabled"):
            checked = guest_publication_directory()
            if planned != checked:
                raise ValueError("guest board configuration changed. Rebuild the service plan")
            env[GUEST_DIRECTORY] = checked
    if service.get("handoff_name") == "web":
        for key in CALENDAR_SETTINGS | LAB_SETTINGS:
            env.pop(key, None)
    if local_file := service.get("local_env_file"):
        local = read_env(ROOT / "secrets" / local_file, secret=True)
        if local_file == SMTP_PRIMARY_FILE:
            # The console owns the account, never the deployment's delivery limits.
            if local.keys() != SMTP_ACCOUNT_SETTINGS or not all(local.values()):
                raise ValueError("incomplete managed SMTP account")
            manual = ROOT / "secrets/web-notifier.env"
            if os.path.lexists(manual):
                local = {**read_env(manual, secret=True), **local}
        if local.keys() - NOTIFIER_SETTINGS or not all(
            local.get(key) for key in ("WEB_SMTP_HOST", "WEB_SMTP_FROM", "WEB_SMTP_TO")
        ):
            raise ValueError("invalid web-notifier settings")
        env.update(local)
    if selected := service.get("ibkr_selection"):
        from ibkr_config import (
            ACCOUNT_KEYS,
            AUTO_RESTART_TIME,
            GATEWAY_ADDRESS,
            LOGIN_KEYS,
            load_ibkr,
        )

        for key in ACCOUNT_KEYS | LOGIN_KEYS | IB_RUNTIME_SETTINGS:
            env.pop(key, None)
        config = load_ibkr(
            ROOT,
            address=service["env"].get(GATEWAY_ADDRESS),
            restart_time=service["env"].get(AUTO_RESTART_TIME),
            read=False,
            required=bool(selected["secret_version"]),
        )
        if ibkr_selection(config) != selected:
            raise ValueError("ibkr_configuration_changed")
        env[GATEWAY_ADDRESS] = config.address
        if service.get("ibkr_client"):
            env["IB_ACCOUNT_MODE"] = config.mode
            if config.allowed_account is not None:
                env["IB_ALLOWED_ACCOUNT"] = config.allowed_account
        else:
            env[AUTO_RESTART_TIME] = config.restart_time
    # Independent service secrets must never turn on a private reader or
    # reassign the account writer. The public plan selects both.
    if base_url := service["env"].get("FINANCE_BASE_URL"):
        env["FINANCE_BASE_URL"] = base_url
    for key in ("FINANCE_ACCOUNTS_ROOT", "FINANCE_ACCOUNTS_SDK", "FINANCE_ACCOUNTS_PYTHON"):
        env.pop(key, None)
        if key in service["env"]:
            env[key] = service["env"][key]
    env.pop("FINANCE_ACCOUNTS_GENERATION", None)
    env.pop("FINANCE_ACCOUNTS_FILE_VERSION", None)
    env.pop("FINANCE_ACCOUNTS_FILE", None)
    env.pop("FERTILE_ENABLE_ACCOUNTS", None)
    if service["env"].get("FERTILE_ENABLE_ACCOUNTS") == "1":
        env["FERTILE_ENABLE_ACCOUNTS"] = "1"
    if service.get("accounts_generation"):
        from runtime_root import account_generation

        path = ROOT / "secrets/accounts.json"
        mode = service.get("account_mode", "manual")
        if (
            mode != "managed"
            and (check_secret(path) or service["accounts_version"] != radar_version(path))
        ) or service.get("accounts_generation") != account_generation(
            ROOT, service["env"]["FERTILE_MARKET_SOURCE"], mode
        ):
            raise ValueError("private accounts configuration changed. Rebuild the service plan")
        if digest := service["env"].get("FINANCE_ACCOUNTS_GENERATION"):
            env["FINANCE_ACCOUNTS_GENERATION"] = digest
    if account_file := service["env"].get("FINANCE_ACCOUNTS_FILE"):
        accounts = ROOT / "secrets/accounts.json"
        if (
            account_file != str(accounts)
            or check_secret(accounts)
            or service.get("accounts_version") != radar_version(accounts)
        ):
            raise ValueError("private accounts configuration changed. Rebuild the service plan")
        env["FINANCE_ACCOUNTS_FILE"] = account_file
        env["FINANCE_ACCOUNTS_FILE_VERSION"] = ":".join(map(str, service["accounts_version"]))
    # Resolve the holder endpoint independently of legacy market reader flags.
    # Re-evaluate on every start, including restarts of a rendered launcher.
    env.pop("WEB_HOST_SETUP_DIR", None)
    if "WEB_STATIC_ROOT" in service["env"]:
        marker = ROOT / "secrets/production.enabled"
        if os.path.lexists(marker):
            if (
                check_secret(marker)
                or marker.resolve() != marker
                or marker.stat().st_nlink != 1
                or marker.stat().st_size != len(b"production-v1\n")
                or marker.read_bytes() != b"production-v1\n"
            ):
                raise ValueError("invalid production marker for host management")
            env["WEB_HOST_SETUP_DIR"] = str(ROOT / "run/production")
    if service.get("pinned") and "WEB_STATIC_ROOT" in env:
        env["WEB_AUTO_MIGRATE"] = "false"
    # The temporary listener overlaps the incumbent. Only the final process
    # may own the data directory and subscribe to IBKR / Theta.
    env.pop("FINANCE_MARKET_RADAR_FILE", None)
    # All producers must contend on the same host directory. A restored
    # credential file must never redirect, enable or disable admission.
    env.pop("FINANCE_BACKFILL_HEALTH", None)
    if (
        service["env"].get("FINANCE_BACKFILL_HEALTH")
        and service.get("handoff_name") != "finance-api"
    ):
        env["FINANCE_BACKFILL_HEALTH"] = str(ROOT / "run/production/backfill.json")
    radar_file = service["env"].get("FINANCE_MARKET_RADAR_FILE")
    if radar_file and service.get("handoff_name") != "finance-api":
        path = ROOT / "secrets/market-radar.yaml"
        if radar_file != str(path) or check_secret(path):
            raise ValueError("invalid market radar configuration file")
        if service.get("market_radar_version") != radar_version(path):
            raise ValueError("market radar configuration changed. Rebuild the service plan")
        env["FINANCE_MARKET_RADAR_FILE"] = radar_file
    if service.get("option_generation"):
        check_option_generation(service)
        if service.get("option_writer"):
            preflight_options(service, env)
            check_option_generation(service)
    return env


def check_option_generation(service):
    from runtime_root import option_generation

    if (
        check_secret(ROOT / "secrets/market-radar.yaml")
        or check_secret(ROOT / "secrets/option-history.json")
        or option_generation(ROOT) != service["option_generation"]
    ):
        raise ValueError("option history configuration changed. Rebuild the service plan")


def preflight_options(service, env):
    """Run the selected release's own read-only parser without starting the CLI."""
    try:
        config = yaml.safe_load((ROOT / "secrets/market-radar.yaml").read_bytes())
        theta = config["theta"]
        grant = theta["access"]
        http_port = theta.get("http_port", 25503)
        if (
            grant["source"] != "thetadata"
            or grant["product"] != "options"
            or not isinstance(grant["license"], str)
            or type(http_port) is not int
            or any(
                grant[key] is not True
                for key in ("record_local", "display_live", "derive_non_display")
            )
            or grant["backup_personal_drive"] is not False
            or (theta.get("history_only") and theta.get("capture_trades"))
        ):
            raise ValueError
        result = subprocess.run(
            [
                env["FINANCE_PYTHON"],
                "-I",
                "-B",
                str(Path(service["release"]) / "fertile/scripts/option_preflight.py"),
                service["release"],
                str(ROOT / "secrets/option-history.json"),
                env["FERTILE_DATA_ROOT"],
            ],
            cwd=service["directory"],
            env=env,
            input=json.dumps([grant["license"], http_port]).encode(),
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            timeout=30,
        )
        if result.returncode:
            raise ValueError
    except (
        OSError,
        TypeError,
        AttributeError,
        KeyError,
        ValueError,
        RecursionError,
        yaml.YAMLError,
        subprocess.SubprocessError,
    ):
        raise ValueError(
            "option history preflight failed. Check both private grants, Terminal port and ledger ownership"
        ) from None


def preflight_market_radar(service):
    if service.get("skip", "").startswith("market_radar_"):
        raise ValueError(f"finance-api: {service['skip']}")
    if not service.get("env", {}).get("FINANCE_MARKET_RADAR_FILE"):
        return
    # Use the selected binary's parser and owner checks. It must not obtain
    # the incumbent's writer lock or consume any market data lines.
    try:
        result = subprocess.run(
            [service["command"][0], "check-market-radar"],
            env=local_environment(service),
            cwd=service["directory"],
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            timeout=15,
        )
    except subprocess.TimeoutExpired as error:
        raise RuntimeError("market radar configuration check timed out") from error
    if result.returncode:
        raise ValueError("market radar preflight failed. Check the private file and data root")


def preflight_observer(name, service):
    """Use the selected release's offline validator before replacing a worker."""
    if (
        name
        not in ("finance-accounts", "finance-options", "diagnostics", "finance-research-dispatcher")
        or not service
        or service.get("skip") == "disabled"
    ):
        return
    if service.get("skip"):
        raise ValueError(f"{name}: {service['skip']}")
    if name == "finance-options":
        if not service.get("option_writer") or not service.get("option_generation"):
            raise ValueError("option history writer is missing configuration guards")
        local_environment(service)
        return
    if name == "finance-research-dispatcher":
        argv = [*service["command"][:4], "preflight", *service["command"][5:]]
    else:
        option = "--check" if name == "finance-accounts" else "check"
        argv = [service["command"][0], option]
        if name == "finance-accounts" and "--managed" in service["command"]:
            argv.insert(1, "--managed")
    try:
        result = subprocess.run(
            argv,
            cwd=service["directory"],
            env=local_environment(service),
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            timeout=30,
        )
    except subprocess.TimeoutExpired as error:
        raise RuntimeError(f"{name} offline configuration check timed out") from error
    if result.returncode:
        raise ValueError(
            f"{name} offline check failed. Verify the independent private configuration"
        )


def rollback_database_url(value, database):
    try:
        url = urlsplit(value)
        return (
            url.scheme in {"postgres", "postgresql"}
            and url.path == f"/{database}"
            and not any(key == "dbname" for key, _ in parse_qsl(url.query, keep_blank_values=True))
        )
    except ValueError:
        return False


def build_plan(*, release=None, names=None, use_pins=None, settings_overrides=None):
    from ibkr_config import (
        ACCOUNT_KEYS,
        AUTO_RESTART_TIME,
        GATEWAY_ADDRESS,
        LEGACY_SECRET,
        LOGIN_KEYS,
        UNIFIED_SECRET,
        GatewayError,
        load_ibkr,
    )

    if use_pins is None:
        use_pins = release is None
    release = release_path() if release is None else release
    custom = os.environ.get("FERTILE_SERVICE_MANIFEST")
    manifest = Path(custom) if custom else release / "fertile/deploy/services.yaml"
    rows = manifest_rows(manifest)
    defaults = {} if custom else manifest_rows(SCRIPTS.parent / "deploy/services.yaml")
    pins = {}
    if use_pins and not custom:
        from service_releases import release_path as pinned_release, selections

        pins = selections(ROOT, release)
    settings = runtime_settings()
    settings.update(settings_overrides or {})
    strategy = strategy_mode(settings)
    strategy_web_version = None
    # Per-service handoffs inspect the candidate for that process only.
    # The running baseline still owns the independent sync service.
    if (
        strategy in ("pull", "publish")
        and (names is None or "finance-strategy-sync" in names)
        and "finance-strategy-sync" not in rows
    ):
        raise ValueError("selected release has no strategy sync service")
    from runtime_root import account_mode, account_root

    mode = account_mode(ROOT, settings, None if custom else release)
    managed = mode in ("managed", "mixed")
    accounts = "0" if mode == "off" else "1"
    run_mode = settings.get("FERTILE_RUN_MODE", "normal")
    sync = bool(settings.get("FERTILE_LOG_REMOTE"))
    account_path = ROOT / "secrets/accounts.json"
    manual_accounts = mode in ("manual", "mixed")
    account_problem = check_secret(account_path) if manual_accounts else ""
    account_version = None
    if manual_accounts and not account_problem:
        account_version = radar_version(account_path)
        if account_path.resolve() != account_path or account_path.lstat().st_nlink != 1:
            account_problem = "invalid_credentials_permissions"
    if run_mode not in ("normal", "observation", "debug"):
        raise ValueError("FERTILE_RUN_MODE must be normal, observation or debug")
    if not custom:
        if accounts == "1" and "finance-accounts" not in rows:
            raise ValueError("selected release has no account service")
        if (sync or run_mode != "normal") and "diagnostics" not in rows:
            raise ValueError("selected release has no diagnostics service")
    radar = settings.get("FERTILE_ENABLE_MARKET_RADAR", "0")
    if radar not in {"0", "1"}:
        raise ValueError("FERTILE_ENABLE_MARKET_RADAR must be 0 or 1")
    from runtime_root import option_generation, option_history_enabled

    options = option_history_enabled(settings)
    option_version = None
    if options:
        if not rows.get("finance-options", {}).get("options_volume") or not rows.get(
            "finance-api", {}
        ).get("market_radar_volume"):
            raise ValueError("selected release has no option history service")
        try:
            option_version = option_generation(ROOT)
        except (OSError, ValueError):
            pass  # Keep status and stop available. The writer cannot be started.
    profile = settings.get("FERTILE_PROFILE", "cloudbox")
    if profile not in ("cloudbox", "stable"):
        raise ValueError("unsupported profile")
    source, data = market_data(settings)
    account_data = account_root(ROOT, settings) if managed else data
    ib_config, ib_error = None, ""
    if source == "ib":
        try:
            ib_config = load_ibkr(
                ROOT,
                address=settings.get(GATEWAY_ADDRESS),
                restart_time=settings.get(AUTO_RESTART_TIME),
                read=False,
                required=False,
            )
        except GatewayError as error:
            ib_error = str(error)
    research_base = ROOT / "data/research"
    from runtime_root import RESEARCH_VIEWS_VOLUME, isolated_lab, research_root, service_volumes

    research = research_root(ROOT, data, settings)
    web_db = settings.get("FERTILE_WEB_DATABASE", "web")
    validate_web_database(web_db)
    rollback_mode = os.environ.get("FERTILE_ROLLBACK_EXTERNAL_DB", "")
    external_rollback = rollback_mode == "1"
    if rollback_mode and (
        not external_rollback or custom or not re.fullmatch(r"web_rollback_[0-9a-f]{40}", web_db)
    ):
        raise ValueError(
            "FERTILE_ROLLBACK_EXTERNAL_DB requires an explicit web_rollback_<sha> database and the release manifest"
        )
    fields = dict(
        root=str(ROOT),
        data=str(data),
        account_data=str(account_data),
        research=str(research),
        run=str(RUN),
        logs=str(LOGS),
        market_source=source,
        finance_port=port(settings.get("FINANCE_API_PORT", 8081)),
        collector_port=port(settings.get("FINANCE_COLLECTOR_PORT", 8082)),
        web_port=port(settings.get("WEB_PORT", 8090)),
    )
    if "8080" in (fields["finance_port"], fields["collector_port"], fields["web_port"]):
        raise ValueError("port 8080 belongs to the existing Ruler-managed website")

    def expand(item):
        return Template(str(item)).substitute(fields)

    common = dict(
        PYTHONDONTWRITEBYTECODE="1",
        FERTILE_ROOT=str(ROOT),
        FERTILE_PROFILE=profile,
        FERTILE_MARKET_SOURCE=source,
        FERTILE_DATA_ROOT=str(data),
        FERTILE_RESEARCH_ROOT=str(research),
        PGHOST=str(RUN / "postgres"),
        PGPORT=port(settings.get("FERTILE_POSTGRES_PORT", 5432)),
        PGDATABASE=web_db,
    )
    web_settings = {key: value for key, value in settings.items() if key in WEB_RUNTIME_SETTINGS}
    if LAB_SETTINGS.intersection(web_settings):
        if not LAB_SETTINGS.issubset(web_settings):
            raise ValueError("strategy lab requires two private paths")
        lab = Path(web_settings["FERTILE_LAB_ROOT"])
        interpreter = Path(web_settings["WEB_STRATEGY_LAB_PYTHON"])
        if any(not p.is_absolute() or ".." in p.parts or not p.name for p in (lab, interpreter)):
            raise ValueError("strategy lab requires absolute paths")
        if not isolated_lab(ROOT, data, lab):
            raise ValueError("strategy lab requires a separate private directory")
        if interpreter.resolve().is_relative_to(lab.resolve()) or interpreter.is_relative_to(lab):
            raise ValueError("strategy lab interpreter must be separate from writable state")
    common.update(
        {
            key: value
            for key, value in settings.items()
            if key not in common
            and key not in web_settings
            and key not in ENABLE_SETTINGS
            and key not in IB_RUNTIME_SETTINGS
            and key not in OBSERVATION_SETTINGS
        }
    )
    common["FERTILE_POSTGRES_PORT"] = common["PGPORT"]
    base = {k: os.environ[k] for k in INHERIT if k in os.environ}
    services = {}
    database = "external"
    selected_rows = {}
    for name, row in rows.items():
        if names is not None and name not in names:
            continue
        if name in EXTERNAL_PROGRAMS:
            # Older bundles may still declare an external program. A rollback
            # must keep exclusive ownership with Ruler even for those bundles.
            if not custom:
                continue
            raise ValueError(f"{name} is external to the fertile supervisor")
        pin = pinned_release(ROOT, pins[name]) if name in pins else None
        service_release = pin or release
        if service_release != release:
            if (
                name in ("finance-api", "finance-accounts", "web")
                and account_mode(ROOT, settings, service_release) != mode
            ):
                raise ValueError("pinned release has incompatible account storage")
            if service_release not in selected_rows:
                selected_rows[service_release] = manifest_rows(
                    service_release / "fertile/deploy/services.yaml"
                )
            chosen = selected_rows[service_release]
            if (
                options
                and name in ("finance-api", "finance-options")
                and (
                    not chosen.get("finance-options", {}).get("options_volume")
                    or not chosen.get("finance-api", {}).get("market_radar_volume")
                )
            ):
                raise ValueError("pinned release has no option history service")
            row = chosen[name]
        fields["release"] = str(service_release)
        contract = defaults.get(name, {})
        cmd = [expand(s) for s in row["command"]]
        # These helpers must understand mapped databases and restored research
        # when the controller starts a release that predates either setting.
        if not custom and name == "postgres" and web_db != "web":
            cmd[0] = str(SCRIPTS / "postgres.sh")
        if (
            not custom
            and name == "healthwatch"
            and research == data / "research"
            and research != research_base
        ):
            cmd[0] = str(SCRIPTS / "healthwatch")
        directory = expand(row.get("directory", str(service_release)))
        env = {**base, **common}
        rollback_web_process = external_rollback and name in {"web", "web-notifier"}
        if name == "finance-research-dispatcher":
            # Never inherit PG*, local API addresses, the service user's HOME,
            # backup settings, or collector paths from the common service plan.
            if row.get("ib") or any(
                row.get(key) for key in ("env_file", "local_env_file", "environment")
            ):
                raise ValueError("invalid research dispatcher environment")
            env = {
                "FERTILE_ROOT": str(ROOT),
                "FERTILE_RESEARCH_ROOT": str(research),
                "HOME": str(ROOT / "data/research-dispatcher"),
                "PATH": os.defpath,
                "LANG": "C.UTF-8",
            }
        elif name.startswith("finance-") or name == "healthwatch":
            env.update(
                FINANCE_CONFIG_DIR=str(service_release / "finance/config"),
                FINANCE_API_PORT=fields["finance_port"],
                FINANCE_COLLECTOR_BIND=f"127.0.0.1:{fields['collector_port']}",
                FINANCE_BUILD_ROOT=str(service_release / "runtime"),
                FINANCE_PYTHON=str(service_release / "runtime/venv/bin/python"),
                FINANCE_COLLECTOR_CONFIG=settings.get(
                    "FINANCE_COLLECTOR_CONFIG",
                    str(
                        service_release
                        / "finance/config/collector"
                        / (f"{profile}.yaml" if source == "replay" else "ib-cloudbox.yaml")
                    ),
                ),
            )
        if name in {"web", "web-notifier"}:
            env.update(
                {
                    k: v
                    for k, v in web_settings.items()
                    if name == "web" or k not in WEB_ONLY_SETTINGS
                }
            )
            # The controlling CLI can be newer than the selected release. Earlier
            # managed-role bundles shipped the SQL before declaring the capability.
            sql_available = (release / "fertile/scripts/prepare-web-db.sql").is_file()
            if not custom:
                declared = rows.get("web", {}).get("local_database_role")
                if declared and (declared != "fertile_web" or not sql_available):
                    raise ValueError(
                        "incomplete or unsupported web database provisioning in release"
                    )
                database = "managed" if sql_available else "legacy"
            authority = "fertile_web@localhost" if database == "managed" else "localhost"
            if not rollback_web_process:
                env.update(
                    DATABASE_URL=f"postgresql://{authority}/{web_db}?host={quote(common['PGHOST'], safe='')}&port={common['PGPORT']}"
                )
        if name == "web":
            env.update(
                WEB_PORT=fields["web_port"],
                WEB_CONFIG_DIR=str(service_release / "web/config"),
                WEB_STATIC_ROOT=str(service_release / "static"),
                WEB_ADMIN_TOKEN_FILE=str(ROOT / "secrets/web.env"),
                FINANCE_BASE_URL=f"http://127.0.0.1:{fields['finance_port']}",
            )
            production = ROOT / "secrets/production.enabled"
            if os.path.lexists(production):
                env[GUEST_DIRECTORY] = str(ROOT / "secrets/guest-board")
            if (
                radar != "1"
                and not options
                and os.path.lexists(production)
                and not check_secret(production)
            ):
                env["WEB_PRODUCTION_DIR"] = str(ROOT / "run/production")
            if pin:
                env["WEB_AUTO_MIGRATE"] = "false"
        if (WEB_ONLY_SETTINGS | {GUEST_DIRECTORY}).intersection(row.get("environment", {})):
            raise ValueError("web-only settings must come from runtime configuration")
        env.update({k: expand(v) for k, v in row.get("environment", {}).items()})
        skip = "" if row.get("enabled", True) else "disabled"
        if name == "host-setup":
            marker = check_secret(ROOT / "secrets/host-setup.enabled")
            skip = "disabled" if marker == "needs_credentials" else marker
        setting = row.get("enable_setting")
        if name == "finance-strategy-sync":
            # Preserve the original opt-in policy of older deployment manifests.
            if strategy == "auto_pull" and not (
                rows[name].get("auto_pull") is True and row.get("auto_pull") is True
            ):
                strategy = "legacy"
            strategy, problem, strategy_web_version = strategy_selection(strategy, data)
            skip = skip or problem
            if cmd[-1] != "--pull-only":
                raise ValueError("strategy sync service must default to pull-only")
            if strategy == "publish":
                cmd.pop()
        elif not skip and setting:
            value = accounts if setting == "FERTILE_ENABLE_ACCOUNTS" else settings.get(setting, "0")
            if name == "finance-research-dispatcher" and setting not in settings:
                # An explicit runtime disable still wins. A paused console role
                # stays installed for reconciliation, without new allocations.
                marker = ROOT / "data/research-dispatcher/console-enabled"
                if marker.is_file() and marker.resolve() == marker:
                    from host_config import read

                    if re.fullmatch(rb"[a-f0-9]{32}", read(marker, 32)):
                        value = "1"
            if value not in {"0", "1"}:
                raise ValueError(f"{setting} must be 0 or 1")
            if value == "0":
                skip = "disabled"
        if name in ("finance-accounts", "healthwatch", "diagnostics", "finance-live-decision"):
            env["FERTILE_RUN_MODE"] = run_mode
        if name == "healthwatch":
            env["FERTILE_ACCOUNTS_PROBE"] = accounts
            if mode == "managed":
                env["FERTILE_ACCOUNTS_CHANNELS"] = str(
                    account_data / "private-accounts/channels.json"
                )
            env["FERTILE_OPTION_PROBE"] = "1" if options else "0"
            env["FERTILE_LOG_PROBE"] = "1" if sync else "0"
        if name == "diagnostics":
            if not sync and run_mode == "normal":
                skip = "disabled"
            if not skip:
                if not row.get("diagnostic_worker"):
                    skip = "diagnostics_release_incompatible"
                env.update(
                    {
                        key: settings.get(key, default)
                        for key, default in (
                            ("FERTILE_LOG_REMOTE", ""),
                            ("FERTILE_LOG_RETENTION_DAYS", "45"),
                            ("FERTILE_LOG_AGE", "/usr/bin/age"),
                            ("FERTILE_LOG_RCLONE", "/usr/bin/rclone"),
                        )
                    }
                )
        if accounts == "1" and name in ("finance-api", "web"):
            if not row.get("accounts_volume" if name == "finance-api" else "accounts_reader"):
                raise ValueError(f"{name}: accounts reader unavailable in selected release")
            if account_problem:
                skip = "accounts_" + account_problem
            else:
                env["FERTILE_ENABLE_ACCOUNTS"] = "1"
                if name == "finance-api" and managed:
                    env["FINANCE_ACCOUNTS_ROOT"] = str(account_data)
        if name == "finance-accounts" and not skip:
            path = account_path
            if account_problem:
                skip = "accounts_" + account_problem
            else:
                if manual_accounts:
                    env["FINANCE_ACCOUNTS_FILE"] = str(path)
                if managed:
                    cmd.append("--managed")
                    env["FERTILE_DATA_ROOT"] = str(account_data)
                if python := settings.get("FINANCE_ACCOUNTS_PYTHON"):
                    if not Path(python).is_absolute():
                        raise ValueError("FINANCE_ACCOUNTS_PYTHON must be absolute")
                    env["FINANCE_ACCOUNTS_PYTHON"] = python
                elif managed:
                    env["FINANCE_ACCOUNTS_SDK"] = str(
                        ROOT / "strategy-session" / f"sdk-{service_release.name}/bin/python"
                    )
        if name == "finance-options" and not skip:
            if not options or not row.get("options_volume") or not option_version:
                skip = "invalid_option_history_configuration"
            else:
                for key, file in (
                    ("FINANCE_OPTION_CONFIG_VERSION", "option-history.json"),
                    ("FINANCE_OPTION_RADAR_VERSION", "market-radar.yaml"),
                ):
                    env[key] = ":".join(map(str, radar_version(ROOT / "secrets" / file)))
        ib_client = name in {"finance-api", "finance-collector"} or (
            name == "finance-accounts" and mode != "managed"
        )
        ib_gateway = row.get("ib")
        ib_selected = None
        if ib_client or ib_gateway:
            for key in ACCOUNT_KEYS | LOGIN_KEYS | IB_RUNTIME_SETTINGS:
                env.pop(key, None)
            if not skip and source == "ib":
                skip = ib_error
                if not skip and ib_gateway and ib_config.secret_version is None:
                    skip = "needs_credentials"
                if not skip:
                    mode_aware = custom or all(
                        (path / "fertile/scripts/ibkr_config.py").is_file()
                        for path in (release, service_release)
                    )
                    if mode_aware:
                        ib_selected = ibkr_selection(ib_config)
                        env[GATEWAY_ADDRESS] = ib_config.address
                        if ib_gateway:
                            env[AUTO_RESTART_TIME] = ib_config.restart_time
                    elif ib_config.mode == "live" or ib_config.allowed_account is not None:
                        skip = "ibkr_release_incompatible"
                    elif ib_gateway:
                        skip = check_secret(ROOT / "secrets" / LEGACY_SECRET)
                    else:
                        env[GATEWAY_ADDRESS] = ib_config.address
            elif not skip and ib_gateway:
                skip = "disabled"
        extra = [expand(s) for s in row.get("requires_bins", [])]
        if not skip and any(
            not shutil.which(binary, path=env.get("PATH")) for binary in [cmd[0], *extra]
        ):
            skip = "missing_binary"
        if not skip and not Path(directory).is_dir():
            skip = "missing_directory"
        if not skip and any(
            not Path(expand(path)).is_file() for path in row.get("requires_files", [])
        ):
            skip = "missing_configuration"
        if not custom and not skip and name == "finance-collector":
            cfg = Path(env["FINANCE_COLLECTOR_CONFIG"])
            if not cfg.is_file():
                skip = "missing_configuration"
            elif yaml.safe_load(cfg.read_text()).get("source") != source:
                raise ValueError(f"{cfg}: collector source must match FERTILE_MARKET_SOURCE")
        env_file = row.get("env_file", rows[name].get("env_file")) if pin else row.get("env_file")
        if rollback_web_process:
            env_file = ROLLBACK_DB_ENV_FILE
        elif env_file and (not skip or not setting):
            if Path(env_file).name != env_file or env_file in {UNIFIED_SECRET, LEGACY_SECRET}:
                raise ValueError("invalid service env_file")
            secret_path = ROOT / "secrets" / env_file
            secret_state = check_secret(secret_path)
            if (
                row.get("env_file_optional", rows[name].get("env_file_optional"))
                and secret_state == "needs_credentials"
            ):
                env_file = None
            else:
                skip = skip or secret_state
        local_file = row.get("local_env_file")
        if not skip and local_file:
            if name != "web-notifier" or local_file != "web-notifier.env":
                raise ValueError("invalid local_env_file")
            if os.path.lexists(ROOT / "secrets" / SMTP_PRIMARY_FILE):
                local_file = SMTP_PRIMARY_FILE
            skip = check_secret(ROOT / "secrets" / local_file)
        if name == "host-setup":
            # Only an enabled console in manual mode needs the external guard.
            # It rechecks runtime.env and the approved file identity before use.
            from runtime_root import host_database_binding, restored_strategy_data

            manual = strategy == "disabled" and not restored_strategy_data(ROOT, settings)
            if manual and not skip:
                guarded, version = external_strategy_guard("manual")
                manual = guarded == "manual"
                if manual and version is not None:
                    env["FERTILE_HOST_SYNC_DB_VERSION"] = host_database_binding(version)
            env["FERTILE_HOST_SYNC_MANAGED"] = "0" if manual else "1"
        metadata = {**contract, **row}
        limits = metadata.get("limits", {})
        nofile = limits.get("nofile", 1024)
        stop_seconds = limits.get("stop_seconds", 30)
        if (
            type(nofile) is not int
            or not 256 <= nofile <= 65536
            or type(stop_seconds) is not int
            or not 1 <= stop_seconds <= MAX_STOP_SECONDS
        ):
            raise ValueError(f"{name}: invalid service limits")
        paths = service_volumes(metadata, settings, release=service_release, mode=mode)
        volumes = {expand(p): mode for p, mode in paths.items()}
        env.pop(RESEARCH_VIEWS, None)
        if name == "finance-api" and paths.get(RESEARCH_VIEWS_VOLUME) == "ro":
            env[RESEARCH_VIEWS] = expand(RESEARCH_VIEWS_VOLUME)
        if any(
            not Path(path).is_absolute() or mode not in {"ro", "rw"}
            for path, mode in volumes.items()
        ):
            raise ValueError(f"{name}: invalid service volumes")
        if name == "finance-research-dispatcher" and volumes != {
            str(research): "ro",
            str(ROOT / "tools/colab"): "ro",
            str(ROOT / "data/research-dispatcher"): "rw",
            str(ROOT / "run/research-dispatcher"): "rw",
        }:
            raise ValueError("invalid research dispatcher volumes")
        env.pop("FINANCE_BACKFILL_HEALTH", None)
        if (name == "finance-api" and radar == "1") or (name == "finance-options" and options):
            env["FINANCE_BACKFILL_HEALTH"] = str(ROOT / "run/production/backfill.json")
        env.pop("FINANCE_MARKET_RADAR_FILE", None)
        if name == "finance-api" and radar == "1":
            if not row.get("market_radar_volume"):
                skip = skip or "market_radar_release_incompatible"
            elif not skip:
                path = ROOT / "secrets/market-radar.yaml"
                if problem := check_secret(path):
                    skip = f"market_radar_{problem}"
                else:
                    env["FINANCE_MARKET_RADAR_FILE"] = str(path)
        startup = metadata.get("startup", "process")
        if startup not in {"postgres", "process"}:
            raise ValueError(f"{name}: invalid startup check")
        services[name] = dict(
            command=cmd,
            directory=directory,
            env=env,
            env_file=env_file,
            local_env_file=local_file,
            enabled=row.get("enabled", True),
            skip=skip,
            release=str(service_release),
            pinned=pin is not None,
            systemd=metadata.get("systemd", False),
            role=metadata.get("role"),
            source=expand(metadata["source"]) if "source" in metadata else None,
            after=metadata.get("after", []),
            startup=startup,
            limits={"nofile": nofile, "stop_seconds": stop_seconds},
            volumes=volumes,
            live_url=expand(row["live"]) if row.get("live") else None,
            ready_url=expand(row["ready"]) if row.get("ready") else None,
        )
        if name == "finance-strategy-sync":
            services[name]["strategy_mode"] = strategy
            services[name]["strategy_database_version"] = strategy_web_version
            services[name]["strategy_overrides"] = {
                key: settings[key]
                for key in (
                    "FERTILE_ENABLE_STRATEGY_SYNC",
                    "FERTILE_ENABLE_STRATEGY_PUBLISH",
                    "FERTILE_WEB_DATABASE",
                    "FERTILE_MARKET_SOURCE",
                    "FERTILE_DATA_ROOT",
                )
                if key in os.environ or key in (settings_overrides or {})
            }
        if "FINANCE_MARKET_RADAR_FILE" in env:
            services[name]["market_radar_version"] = radar_version(
                ROOT / "secrets/market-radar.yaml"
            )
        if name in ("finance-api", "finance-options") and options and option_version:
            services[name]["option_generation"] = option_version
            if name == "finance-options":
                services[name]["option_writer"] = True
        if name in ("finance-api", "finance-options"):
            services[name]["option_overrides"] = {
                key: settings[key]
                for key in (
                    "FERTILE_ENABLE_MARKET_RADAR",
                    "FERTILE_ENABLE_OPTION_HISTORY",
                    "FERTILE_MARKET_SOURCE",
                    "FERTILE_DATA_ROOT",
                )
                if key in os.environ or key in (settings_overrides or {})
            }
        if name in ("finance-accounts", "finance-api", "web"):
            services[name]["account_mode"] = mode
            # Status may be called with healthwatch's derived environment.
            # Preserve only actual startup overrides, never the probe's.
            services[name]["account_overrides"] = {
                key: settings[key]
                for key in (
                    "FERTILE_ENABLE_ACCOUNTS",
                    "FERTILE_MANAGED_ACCOUNTS",
                    "FERTILE_MARKET_SOURCE",
                    "FERTILE_DATA_ROOT",
                )
                if key in os.environ or key in (settings_overrides or {})
            }
        if (name == "finance-accounts" and not skip) or env.get("FERTILE_ENABLE_ACCOUNTS") == "1":
            from runtime_root import account_generation

            services[name]["accounts_version"] = account_version
            services[name]["accounts_generation"] = account_generation(ROOT, source, mode)
            if name in ("finance-api", "finance-accounts"):
                env["FINANCE_ACCOUNTS_GENERATION"] = services[name]["accounts_generation"]
        if ib_selected is not None:
            services[name].update(ibkr_selection=ib_selected, ibkr_client=ib_client)
        if rollback_web_process:
            services[name]["rollback_external_database"] = web_db
    web = services.get("web")
    external_web = {}
    if external_rollback and web:
        external_web = local_environment(web)
        database = "external"
    elif not custom and web and not web["skip"] and "postgres" in services:
        file = web["env_file"]
        if file:
            external_web = read_env(ROOT / "secrets" / file, secret=True)
        if "DATABASE_URL" in external_web:
            if web_db != "web":
                raise ValueError(
                    "FERTILE_WEB_DATABASE cannot be combined with an external DATABASE_URL"
                )
            database = "external"
        elif database == "managed":
            services["postgres"]["env"]["FERTILE_WEB_PEER"] = "1"
    if (
        not custom
        and web
        and (watch := services.get("healthwatch"))
        and ("DATABASE_URL" in external_web or web["skip"] and web["env_file"])
    ):
        from backup_postgres import endpoint_id

        # Old watchdogs would silently back up the managed cluster. Use this controller's
        # scheduler and hand it only the reference and a fingerprint of the selected endpoint.
        watch["command"][0] = str(SCRIPTS / "healthwatch")
        for key in ("PGHOST", "PGPORT", "PGDATABASE"):
            watch["env"].pop(key, None)
        watch["env"].update(
            FERTILE_BACKUP_WEB_ENV=web["env_file"],
            FERTILE_BACKUP_DATABASE_ID=endpoint_id(
                external_web.get("DATABASE_URL", ""),
                external_web.get("PGPORT", web["env"]["PGPORT"]),
                external_web.get("PGSSLMODE", ""),
            ),
        )
    return dict(
        release=str(release),
        data=str(data),
        create_data="FERTILE_DATA_ROOT" not in settings,
        default=not bool(custom),
        services=services,
        web_database=database,
    )


def run_child(path, name, controller=None):
    # Keep PID supervision effective when supervisord itself receives SIGKILL.
    parent = os.getppid()
    if (
        parent == 1
        or ctypes.CDLL(None, use_errno=True).prctl(1, signal.SIGTERM, 0, 0, 0)
        or os.getppid() != parent
    ):
        raise RuntimeError("lost supervisor during startup")
    settings = Path(path).read_bytes()
    if Path(path).name != f"{name}-{hashlib.sha256(settings).hexdigest()}.json":
        raise ValueError("supervisor launch settings changed after rendering")
    svc = json.loads(settings)
    if controller:
        sys.path.insert(0, controller)
        from handoff_start import require_start

        require_start(ROOT, name, Path(svc["release"]).name, "supervisord", launch=True)
    if name == "finance-options" and option_plan_changed(svc):
        raise ValueError("option settings changed. Run fertile ensure first")
    env = local_environment(svc)
    if limits := svc.get("limits"):
        _, hard = resource.getrlimit(resource.RLIMIT_NOFILE)
        limit = limits["nofile"]
        if hard != resource.RLIM_INFINITY:
            limit = min(hard, limit)
        resource.setrlimit(resource.RLIMIT_NOFILE, (limit, limit))
    os.chdir(svc["directory"])
    os.execvpe(svc["command"][0], svc["command"], env)


def esc(value):
    value = str(value)
    if any(c in value for c in "\r\n;#"):
        raise ValueError("unsupported supervisor config path character")
    return value.replace("%", "%%")


def plan_digest(plan):
    payload = {key: value for key, value in plan.items() if key != "supervisor_config"}
    return hashlib.sha256(json.dumps(payload, sort_keys=True).encode()).hexdigest()


def render(plan, *, reuse=False):
    runtime = Path(plan["release"]) / "fertile" if plan["default"] else SCRIPTS.parent
    templates = runtime / "deploy/supervisor"
    program = Template((templates / "program.conf.tmpl").read_text())
    launchers = {}
    commands = {}
    chunks = []
    for idx, (name, svc) in enumerate(plan["services"].items(), 1):
        if svc["skip"]:
            continue
        if name == "finance-research-dispatcher":
            raise ValueError("research dispatcher requires the isolated production systemd unit")
        # Use the controller's isolation checks even when restarting an older bundle.
        # The actual worker and its dependencies still come from the release.
        validate = svc.get("rollback_external_database") or name == "finance-strategy-sync"
        controller = SCRIPTS if validate else runtime / "scripts"
        if controller not in launchers:
            code = (controller / "supervision.py").read_text()
            child_script = (
                RUN / "programs" / ("launcher-" + hashlib.sha256(code.encode()).hexdigest() + ".py")
            )
            atomic(child_script, code)
            launchers[controller] = child_script
        logfile = LOGS / name / "stdout.log"
        logfile.parent.mkdir(parents=True, exist_ok=True)
        text = json.dumps(svc, sort_keys=True)
        digest = hashlib.sha256(text.encode()).hexdigest()
        launcher = RUN / "programs" / f"{name}-{digest}.json"
        atomic(launcher, text)
        argv = [sys.executable, str(launchers[controller]), "_exec", str(launcher), name]
        if (runtime / "scripts/handoff_start.py").is_file():
            argv.append(str(runtime / "scripts"))
        command = shlex.join(argv)
        commands[name] = command
        stop_seconds = svc.get("limits", {}).get("stop_seconds", 30)
        chunks.append(
            program.substitute(
                name=name,
                priority=idx * 10,
                directory=esc(svc["directory"]),
                command=esc(command),
                logfile=esc(logfile),
                stop_seconds=stop_seconds,
            )
        )
    programs = RUN / "programs.conf"
    template = Template((templates / "supervisord.conf.tmpl").read_text())
    config = template.substitute(run=esc(RUN), logs=esc(LOGS), programs=esc(programs))
    definitions = "\n".join(chunks)
    plan["supervisor_config"] = {"commands": commands, "sha256": plan_digest(plan)}
    # An idempotent ensure must not create a spurious observation gap. The
    # manager still needs to confirm the active groups before any starts.
    if (
        reuse
        and programs.is_file()
        and programs.read_text() == definitions
        and CONF.is_file()
        and CONF.read_text() == config
    ):
        try:
            previous = json.loads(SNAPSHOT.read_bytes())
        except (FileNotFoundError, ValueError):
            previous = None
        if isinstance(previous, dict) and isinstance(previous.get("supervisor_config"), dict):
            manager = previous["supervisor_config"].pop("manager", None)
            if manager and previous == plan:
                plan["supervisor_config"]["manager"] = manager
                return
    # The content-addressed launch files above do not switch any active group.
    # Fence consumers *before* replacing either mutable configuration file.
    # Even a previous controller cannot mistake a candidate for a flat active plan.
    stage_configuration(plan)
    atomic(programs, definitions)
    atomic(CONF, config)


def stage_configuration(plan):
    plan["supervisor_config"].pop("manager", None)
    atomic(SNAPSHOT, json.dumps({"candidate": plan}, indent=2))


def snapshot_plan():
    """Read the selected plan for inspection or recovery, never for unverified starts."""
    snapshot = json.loads(SNAPSHOT.read_bytes())
    if not isinstance(snapshot, dict):
        raise ValueError("invalid supervisor snapshot")
    plan = snapshot.get("candidate", snapshot)
    if not isinstance(plan, dict) or not isinstance(plan.get("services"), dict):
        raise ValueError("invalid supervisor service plan")
    binding = plan.get("supervisor_config", {})
    if not isinstance(binding, dict) or not isinstance(binding.get("manager", {}), dict):
        raise ValueError("invalid supervisor configuration binding")
    return plan


def launch_commands(plan):
    """Check each immutable launcher and its release-specific arguments once."""
    binding = plan["supervisor_config"]
    if binding.get("sha256") != plan_digest(plan):
        raise RuntimeError("supervisor service plan changed after rendering")
    commands = binding["commands"]
    programs = {}
    checked = set()
    for name, service in plan["services"].items():
        if service["skip"]:
            continue
        command = commands[name]
        argv = shlex.split(command)
        settings = json.dumps(service, sort_keys=True).encode()
        path = RUN / "programs" / f"{name}-{hashlib.sha256(settings).hexdigest()}.json"
        if (
            len(argv) not in (5, 6)
            or argv[2:5] != ["_exec", str(path), name]
            or path.is_symlink()
            or not path.is_file()
            or path.read_bytes() != settings
        ):
            raise RuntimeError(f"{name}: launch settings differ from the service plan")
        launcher = Path(argv[1])
        if launcher not in checked:
            if (
                launcher.parent != RUN / "programs"
                or launcher.is_symlink()
                or not launcher.is_file()
                or launcher.name
                != f"launcher-{hashlib.sha256(launcher.read_bytes()).hexdigest()}.py"
            ):
                raise RuntimeError(f"{name}: invalid supervisor launcher")
            checked.add(launcher)
        if plan["default"]:
            release = Path(service["release"])
            if (
                release.parent != ROOT / "releases"
                or not re.fullmatch("[0-9a-f]{40}", release.name)
                or release.resolve(strict=True) != release
            ):
                raise RuntimeError(f"{name}: invalid supervisor release")
        programs[name] = (command, service["directory"])
    return programs


def verify_configuration(api, plan, *, reload):
    # getAllConfigInfo reports the last *read* options. Even inuse=true can
    # describe an old active group. Only an empty diff after replacement
    # proves the options and the active group definitions still agree.
    if reload and any(api.reloadConfig()[0]):
        raise RuntimeError("supervisord has unapplied group changes")
    if api.getAllConfigInfo() != launch_commands(plan):
        raise RuntimeError("supervisord launch commands differ from the service plan")


def publish_configuration(api, plan):
    """Publish a rendered plan after all groups match and before any migrations."""
    if "supervisor_config" not in plan:
        return  # No staged snapshot to commit for an unrendered plan.
    verify_configuration(api, plan, reload=True)
    manager = api.manager_identity()
    expected = plan if "manager" in plan["supervisor_config"] else {"candidate": plan}
    if json.loads(SNAPSHOT.read_bytes()) != expected:
        raise RuntimeError("supervisord candidate changed during reload")
    plan["supervisor_config"]["manager"] = manager
    atomic(SNAPSHOT, json.dumps(plan, indent=2))


def require_current_snapshot(api, plan):
    if (
        api.manager_identity() != plan["supervisor_config"]["manager"]
        or json.loads(SNAPSHOT.read_bytes()) != plan
    ):
        raise RuntimeError("supervisord plan or manager changed during verification")


def require_configuration(api, plan):
    manager = plan.get("supervisor_config", {}).get("manager")
    if not manager or manager != api.manager_identity():
        raise RuntimeError(
            "unconfirmed supervisor configuration; check the deployment and run ensure-up"
        )
    verify_configuration(api, plan, reload=True)
    require_current_snapshot(api, plan)


def daemon_environment():
    env = {k: os.environ[k] for k in INHERIT if k in os.environ}
    env["FERTILE_ROOT"] = str(ROOT)
    return env


def wait_daemon(process=None):
    deadline = time.monotonic() + 10
    while time.monotonic() < deadline:
        try:
            if daemon_pid():
                return
        except ManagerUnavailable:
            pass  # The child may create its pidfile before accepting requests.
        if process is not None and process.poll() is not None:
            break
        time.sleep(0.1)
    raise RuntimeError("supervisord did not open its private socket")


def start_daemon():
    if daemon_pid():
        return
    subprocess.run([BINDIR / "supervisord", "-c", CONF], env=daemon_environment(), check=True)
    wait_daemon()


def container_command(python=sys.executable):
    tini = shutil.which("tini")
    if not tini:
        raise ValueError("install tini in the container image before using fertile container")
    return [tini, "-s", "--", python, str(SCRIPTS / "supervision.py"), "_container"]


def run_container():
    from hot_upgrade import require_clear

    stopping = False

    def stop(_signal, _frame):
        nonlocal stopping
        stopping = True

    signal.signal(signal.SIGTERM, stop)
    signal.signal(signal.SIGINT, stop)
    process = None
    try:
        with lock():
            require_clear(ROOT)
            if daemon_pid():
                raise RuntimeError(
                    "stop the existing supervisord instance before starting the container"
                )
            plan = prepare_supervisor_plan()
            if stopping:
                return 0
            process = subprocess.Popen(
                [BINDIR / "supervisord", "-n", "-c", CONF], env=daemon_environment()
            )
            wait_daemon(process)
            if not stopping:
                reconcile(plan)
        while not stopping:
            try:
                code = process.wait(timeout=0.2)
                return code if code >= 0 else 128 - code
            except subprocess.TimeoutExpired:
                continue
        return 0
    finally:
        if process is not None and process.poll() is None:
            try:
                with lock():
                    down()
            finally:
                if process.poll() is None:
                    process.terminate()
                    try:
                        process.wait(timeout=35)
                    except subprocess.TimeoutExpired:
                        process.kill()
                        process.wait()


def stop_postgres(api, pid):
    """Promote smart shutdown to PostgreSQL's fast, transactional shutdown."""
    binary = shutil.which("postgres")
    if not binary or not pid:
        return False
    try:
        fd = os.pidfd_open(pid)
    except ProcessLookupError:
        return False
    try:
        proc = Path(f"/proc/{pid}")
        try:
            is_postmaster = os.path.samefile(proc / "exe", binary)
            parent = int((proc / "stat").read_text().rsplit(")", 1)[1].split()[1])
        except FileNotFoundError:
            return False
        if (
            not is_postmaster
            or parent != api.getPID()
            or api.getProcessInfo("postgres")["pid"] != pid
        ):
            return False
        # First ask supervisord to stop it: the autorestart policy must already
        # see an intentional stop before the postmaster receives fast shutdown.
        api.stopProcess("postgres", False)
        info = api.getProcessInfo("postgres")
        if info["statename"] == "STOPPING" and info["pid"] == pid:
            try:
                signal.pidfd_send_signal(fd, signal.SIGINT)
            except ProcessLookupError:
                pass
        deadline = time.monotonic() + 30
        while time.monotonic() < deadline:
            info = api.getProcessInfo("postgres")
            if info["statename"] == "STOPPED":
                if info["exitstatus"] != 0:
                    raise RuntimeError(f"postgres shutdown exited with {info['exitstatus']}")
                return True
            time.sleep(0.05)
        raise RuntimeError("postgres did not complete clean shutdown within 30 seconds")
    finally:
        os.close(fd)


def stop_group(api, name):
    if name in EXTERNAL_PROGRAMS:
        raise ValueError(f"{name} is external to the fertile supervisor")
    info = api.getProcessInfo(name)
    state = info["statename"]
    if name == "postgres" and state == "RUNNING" and stop_postgres(api, info["pid"]):
        return
    if state in ("STARTING", "RUNNING", "BACKOFF", "STOPPING"):
        try:
            api.stopProcess(name, True)
        except Fault as error:
            if error.faultCode != 70:  # supervisor NOT_RUNNING
                raise


def down():
    pid = daemon_pid()
    if not pid:
        return
    api = connection()
    infos = active_programs(api)
    order = list(snapshot_plan()["services"]) if SNAPSHOT.exists() else []
    names = {info["name"] for info in infos} - EXTERNAL_PROGRAMS
    for name in reversed(list(dict.fromkeys([*order, *sorted(names - set(order))]))):
        if name in names:
            stop_group(api, name)
    # Supervisor rejects RPCs while shutting down. Wait for the original process,
    # not an arbitrary RPC failure or a recycled PID.
    fd = os.pidfd_open(pid)
    try:
        if api.getPID() != pid:
            raise RuntimeError("supervisord identity changed before shutdown")
        poller = select.poll()
        poller.register(fd, select.POLLIN)
        api.shutdown()
        if not poller.poll(35_000):
            raise RuntimeError("supervisord shutdown timed out")
    finally:
        os.close(fd)
    if daemon_pid():
        raise RuntimeError("another supervisord is running after shutdown")


def prepare_web(plan):
    services = plan["services"]
    pg = services.get("postgres")
    if not plan["default"] or not pg or pg["skip"]:
        return
    web = services["web"]
    if web.get("pinned"):
        return
    release = Path(web.get("release", plan["release"]))
    database = plan.get("web_database")
    if database is None:  # restart may load a snapshot written by an older CLI
        if web.get("env_file") and "DATABASE_URL" in read_env(
            ROOT / "secrets" / web["env_file"], secret=True
        ):
            return
        database = (
            "managed" if (release / "fertile/scripts/prepare-web-db.sql").is_file() else "legacy"
        )
    if database == "external":
        return
    web_db = web["env"].get("FERTILE_WEB_DATABASE", "web")
    validate_web_database(web_db)
    admin = {**pg["env"], "PGUSER": getpwuid(os.getuid()).pw_name, "PGDATABASE": "postgres"}
    for _ in range(50):
        if subprocess.run(["pg_isready", "-q"], env=admin).returncode == 0:
            break
        time.sleep(0.1)
    if web_db != "web":
        exists = subprocess.check_output(
            [
                "psql",
                "-XAt",
                "-v",
                "ON_ERROR_STOP=1",
                "-c",
                f"SELECT 1 FROM pg_database WHERE datname='{web_db}'",
            ],
            env=admin,
            text=True,
        )
        if exists.strip() != "1":
            raise ValueError("restore the configured FERTILE_WEB_DATABASE before starting web")
    if database == "legacy":
        if web_db != "web":
            return
        exists = subprocess.check_output(
            [
                "psql",
                "-XAt",
                "-v",
                "ON_ERROR_STOP=1",
                "-c",
                "SELECT 1 FROM pg_database WHERE datname='web'",
            ],
            env=admin,
            text=True,
        )
        if exists.strip() != "1":
            subprocess.run(["createdb", "web"], env=admin, check=True)
        return
    provision = (
        release / "fertile/scripts/prepare-web-db.sql"
        if web_db == "web"
        else SCRIPTS / "prepare-web-db.sql"
    )
    subprocess.run(
        [
            "psql",
            "-X",
            "-q",
            "-v",
            "ON_ERROR_STOP=1",
            "-v",
            f"web_database={web_db}",
            "-f",
            provision,
        ],
        env=admin,
        check=True,
    )
    admin["PGDATABASE"] = web_db
    # The initial web migration creates app and blog. Permission is limited to this
    # database and ends before the API starts. A retried ensure recovers an interrupted grant.
    revoke = [
        "psql",
        "-Xq",
        "-v",
        "ON_ERROR_STOP=1",
        "-c",
        f'REVOKE CREATE ON DATABASE "{web_db}" FROM fertile_web',
    ]
    subprocess.run(revoke, env=admin, check=True)
    initial = (
        subprocess.check_output(
            [
                "psql",
                "-XAt",
                "-c",
                "SELECT to_regnamespace('app') IS NULL AND to_regnamespace('blog') IS NULL",
            ],
            env=admin,
            text=True,
        ).strip()
        == "t"
    )
    try:
        if initial:
            subprocess.run(
                [
                    "psql",
                    "-Xq",
                    "-v",
                    "ON_ERROR_STOP=1",
                    "-c",
                    f'GRANT CREATE ON DATABASE "{web_db}" TO fertile_web',
                ],
                env=admin,
                check=True,
            )
        subprocess.run(
            [release / "bin/web", "migrate"],
            cwd=web["directory"],
            env={
                k: v
                for k, v in web["env"].items()
                if k not in WEB_ONLY_SETTINGS and k != GUEST_DIRECTORY
            },
            check=True,
        )
    finally:
        if initial:
            subprocess.run(revoke, env=admin, check=True)
    subprocess.run(
        ["psql", "-Xq", "-v", "ON_ERROR_STOP=1", "-v", "finish=1", "-f", provision],
        env=admin,
        check=True,
    )


def prepare_notifier(plan):
    service = plan["services"]["web-notifier"]
    local_environment(service)
    if plan["web_database"] == "external":
        # External provisioning and migrations are performed using the web
        # administrator workflow before the notifier is enabled.
        return
    env = {**service["env"], "PGCONNECT_TIMEOUT": "3"}
    if plan["web_database"] == "managed":
        env["PGUSER"] = "fertile_web"
    sql = (
        "SELECT EXISTS (SELECT 1 FROM pg_attribute "
        "WHERE attrelid = to_regclass('app.notification_outbox') "
        "AND attname = 'replaces_id' AND NOT attisdropped)"
    )
    check = subprocess.run(
        ["psql", "-XAtq", "-v", "ON_ERROR_STOP=1", "-c", sql],
        env=env,
        capture_output=True,
        text=True,
        timeout=5,
    )
    if check.returncode or check.stdout.strip() != "t":
        raise RuntimeError("web-notifier requires the web W3 database migrations")


def check_queue_compatibility(plan, *, release=None):
    if release is None:
        from_service = plan.get("services", {}).get("finance-api", {})
        release = Path(from_service.get("release", plan["release"]))
    if (
        not plan["default"]
        or (release / "finance/python/fertile_finance/backtest_research.py").is_file()
    ):
        return
    queue = Path(plan["data"]) / "finance-state/backtests/jobs.sqlite3"
    if not queue.is_file():
        return
    try:
        with closing(sqlite3.connect(queue.as_uri() + "?mode=ro", uri=True, timeout=3)) as db:
            incompatible = db.execute(
                "SELECT 1 FROM jobs WHERE json_extract(request, '$.strategy') IS NOT 'DemoStrategy' LIMIT 1"
            ).fetchone()
    except sqlite3.Error as error:
        raise ValueError("Could not verify legacy backtest queue compatibility") from error
    if incompatible:
        raise ValueError(
            "This bundle cannot read the existing research queue. Retain it and select a compatible data snapshot."
        )


def prepare_data_root(plan):
    if not plan["default"]:
        return
    data = Path(plan["data"])
    if plan["create_data"] and data == ROOT / "data/replay" and (ROOT / "data").is_dir():
        data.mkdir(exist_ok=True)
    if not data.is_dir():
        raise ValueError(f"configured data root is unavailable: {data}")


def check_observer_restart(name, service, plan):
    current = plan["services"].get(name)
    if (
        not current
        or current["skip"]
        or (
            name == "finance-strategy-sync"
            and (
                service["command"] != current["command"]
                or service.get("strategy_mode") != current.get("strategy_mode")
                or service.get("strategy_database_version")
                != current.get("strategy_database_version")
                or service.get("strategy_overrides") != current.get("strategy_overrides")
            )
        )
        or any(
            current.get(key) != service.get(key)
            for key in (
                "accounts_version",
                "accounts_generation",
                "option_generation",
                "ibkr_selection",
                "source",
                "release",
                "volumes",
            )
        )
        or any(
            current["env"].get(key) != service["env"].get(key)
            for key in (
                *OBSERVATION_SETTINGS,
                "FERTILE_ENABLE_ACCOUNTS",
                "FERTILE_ACCOUNTS_PROBE",
                "FERTILE_OPTION_PROBE",
                "FERTILE_LOG_PROBE",
                "FINANCE_ACCOUNTS_GENERATION",
                "FINANCE_ACCOUNTS_FILE",
                "FINANCE_ACCOUNTS_ROOT",
                "FINANCE_ACCOUNTS_SDK",
                "FERTILE_DATA_ROOT",
                "FERTILE_RESEARCH_ROOT",
                "FERTILE_MARKET_SOURCE",
                *IB_RUNTIME_SETTINGS,
            )
        )
    ):
        raise ValueError("observation settings changed. Run fertile ensure first")
    preflight_observer(name, current)
    if name == "finance-options":
        preflight_option_radar(plan)
    if name == "finance-api" and current.get("option_generation"):
        preflight_observer("finance-options", plan["services"]["finance-options"])
    if name in ("web", "finance-api") and current["env"].get("FERTILE_ENABLE_ACCOUNTS") == "1":
        preflight_account_worker(plan)


def preflight_option_radar(plan):
    services = plan["services"]
    api, writer = services.get("finance-api"), services.get("finance-options")
    if (
        not api
        or not writer
        or api["skip"]
        or writer["skip"]
        or not api["env"].get("FINANCE_MARKET_RADAR_FILE")
        or not api.get("option_generation")
        or api.get("option_generation") != writer.get("option_generation")
        or api["env"]["FERTILE_DATA_ROOT"] != writer["env"]["FERTILE_DATA_ROOT"]
    ):
        raise ValueError("option history requires a matching private market radar")
    preflight_market_radar(api)


def preflight_account_worker(plan):
    writer = plan["services"].get("finance-accounts")
    if not writer or writer.get("skip") or not writer["env"].get("FINANCE_ACCOUNTS_GENERATION"):
        raise ValueError("private accounts worker unavailable")
    api = plan["services"].get("finance-api")
    if api and api["env"].get("FERTILE_ENABLE_ACCOUNTS") == "1":
        env = api["env"]
        if env.get("FINANCE_ACCOUNTS_ROOT", env["FERTILE_DATA_ROOT"]) != writer["env"][
            "FERTILE_DATA_ROOT"
        ] or api.get("accounts_generation") != writer.get("accounts_generation"):
            raise ValueError("private account service plans disagree")
    preflight_observer("finance-accounts", writer)


def prepare_supervisor_plan():
    plan = build_plan()
    check_queue_compatibility(plan)
    if daemon_pid():
        active_programs(connection())
    svc = plan["services"]
    if plan["default"]:
        prepare_data_root(plan)
        if svc.get("finance-options", {}).get("option_writer"):
            preflight_option_radar(plan)
        else:
            preflight_market_radar(svc.get("finance-api", {}))
        for name in ("finance-accounts", "finance-options", "diagnostics"):
            preflight_observer(name, svc.get(name))
        if "postgres" in svc and not svc["postgres"]["skip"]:
            subprocess.run(
                [Path(plan["release"]) / "fertile/scripts/postgres.sh", "init"],
                env=svc["postgres"]["env"],
                check=True,
            )
    render(plan, reuse=True)
    return plan


def await_postgres(service):
    env = {**service["env"], "PGDATABASE": "postgres"}
    for _ in range(100):
        if subprocess.run(["pg_isready", "-q"], env=env).returncode == 0:
            return
        time.sleep(0.1)
    raise RuntimeError("PostgreSQL did not become ready")


def ensure():
    plan = prepare_supervisor_plan()
    start_daemon()
    reconcile(plan)


def reconcile(plan):
    svc = plan["services"]
    api = connection()
    api.manager_identity()
    added, changed, removed = api.reloadConfig()[0]
    if added or changed or removed:
        stage_configuration(plan)
    for name in reversed(list(dict.fromkeys([*svc, *removed]))):
        if name in changed or name in removed:
            if name not in EXTERNAL_PROGRAMS:
                stop_group(api, name)
            api.removeProcessGroup(name)
    # Recheck once the replaced API can no longer accept jobs. A concurrent
    # submission must not get stranded in a queue served by an older parser.
    check_queue_compatibility(plan)
    for name, service in svc.items():
        if not service["skip"] and (name in added or name in changed):
            api.addProcessGroup(name)
    publish_configuration(api, plan)
    failures = []
    for name, service in svc.items():
        if service["skip"]:
            print(f"{name}: {service['skip']}")
            continue
        state = api.getProcessInfo(name)["statename"]
        if state in ("RUNNING", "STARTING", "BACKOFF"):
            continue
        if state == "FATAL":
            failures.append(f"{name}: FATAL; inspect logs, then run fertile restart {name}")
            continue
        try:
            if name == "web":
                prepare_web(plan)
            elif service.get("role") == "notifier":
                prepare_notifier(plan)
            api.startProcess(name, True)
            if service.get("startup") == "postgres":
                await_postgres(service)
        except (Fault, OSError, RuntimeError, subprocess.CalledProcessError) as error:
            failures.append(f"{name}: {error}")
    if failures:
        raise RuntimeError("; ".join(failures))


HTTP_TIMEOUT = 2


def http_status(url, user_agent, timeout: float = HTTP_TIMEOUT):
    if not url:
        return None
    try:
        # Probe exactly the configured endpoint and bypass ambient HTTP proxies.
        request = Request(url, headers={"User-Agent": user_agent})
        with build_opener(local=True).open(request, timeout=timeout) as response:
            return response.status
    except HTTPError as error:
        with error:
            return error.code
    except (OSError, URLError, HTTPException, ValueError):
        return 0


def option_plan_changed(service):
    from runtime_root import option_history_enabled, read_settings

    try:
        settings = read_settings(ROOT / "config/runtime.env")
        settings.update(service.get("option_overrides", {}))
        if not option_history_enabled(settings):
            return bool(service.get("option_generation"))
        source, data = market_data(settings)
        check_option_generation(service)
        return service["env"]["FERTILE_MARKET_SOURCE"] != source or service["env"][
            "FERTILE_DATA_ROOT"
        ] != str(data)
    except (OSError, ValueError, KeyError):
        return True


def account_plan_changed(service):
    """Compare active, pinned account readers and writer with current settings."""
    from runtime_root import account_generation, account_mode, account_root, read_settings

    try:
        settings = read_settings(ROOT / "config/runtime.env")
        settings.update(service.get("account_overrides", {}))
        mode = account_mode(ROOT, settings, Path(service["release"]))
        pinned = service.get("accounts_generation")
        if mode == "off":
            return pinned is not None
        source, data = market_data(settings)
        env = service["env"]
        managed = mode in ("managed", "mixed")
        if managed:
            root = str(account_root(ROOT, settings))
            if "FINANCE_ACCOUNTS_ROOT" in env and env["FINANCE_ACCOUNTS_ROOT"] != root:
                return True
            if "--managed" in service["command"]:
                data = Path(root)
        return (
            not pinned
            or mode != service.get("account_mode", "manual")
            or pinned != account_generation(ROOT, source, mode)
            or env.get("FERTILE_MARKET_SOURCE") != source
            or env.get("FERTILE_DATA_ROOT", str(data)) != str(data)
            or (mode != "managed" and bool(check_secret(ROOT / "secrets/accounts.json")))
        )
    except (OSError, ValueError, KeyError):
        return True


def report():
    # Read the version in the controller. Rendered _exec launchers have no VERSION file.
    user_agent = (
        "fertile-supervision/" + (SCRIPTS.parent / "VERSION").read_text(encoding="utf-8").strip()
    )
    if SNAPSHOT.exists():
        plan = snapshot_plan()
    elif not (ROOT / "current").exists() and not os.environ.get("FERTILE_SERVICE_MANIFEST"):
        rows = yaml.safe_load((SCRIPTS.parent / "deploy/services.yaml").read_text())["services"]
        plan = {
            "services": {
                row["name"]: {
                    "enabled": row.get("enabled", True),
                    "skip": "missing_release",
                    "live_url": None,
                    "ready_url": None,
                }
                for row in rows
            }
        }
    else:
        plan = build_plan()
    pid = daemon_pid()
    api = connection()
    rows = api.getAllProcessInfo() if pid else []
    infos = {row["name"]: row for row in rows}
    binding = plan.get("supervisor_config", {})
    confirmed = not pid and not binding
    if pid and binding.get("manager", {}).get("pid") == pid:
        try:
            if api.manager_identity(pid) == binding["manager"]:
                verify_configuration(api, plan, reload=False)
                confirmed = set(infos) == set(binding["commands"])
        except (OSError, RuntimeError, ValueError, KeyError, TypeError, Fault):
            confirmed = False
    if not confirmed:
        # Keep names stable while groups are being replaced. Only the manager
        # can supply a PID or process state during this window.
        plan = {
            "services": {
                name: dict(
                    enabled=True,
                    skip="" if name in infos or not pid else "UNCONFIRMED",
                    live_url=None,
                    ready_url=None,
                )
                for name in dict.fromkeys([*plan["services"], *infos])
            }
        }
    services = {}
    with ThreadPoolExecutor(max_workers=12) as pool:
        pending = {}
        for name, svc in plan["services"].items():
            if name in EXTERNAL_PROGRAMS:
                continue
            info = infos.get(name, {})
            state = svc["skip"] or info.get("statename", "STOPPED")
            if (
                confirmed
                and name in ("finance-options", "finance-api")
                and info.get("pid")
                and option_plan_changed(svc)
            ):
                state = "CONFIG_DRIFT"
            if (
                confirmed
                and name in ("finance-accounts", "finance-api", "web")
                and info.get("pid")
                and account_plan_changed(svc)
            ):
                state = "CONFIG_DRIFT"
            if (
                confirmed
                and name == "finance-strategy-sync"
                and (
                    info.get("pid")
                    or (
                        svc["skip"] == "disabled"
                        and svc.get("strategy_mode") in ("auto_pull", "disabled", "isolated")
                    )
                )
                and strategy_plan_changed(svc)
            ):
                state = "CONFIG_DRIFT"
            services[name] = dict(
                enabled=svc["enabled"],
                state=state,
                pid=info.get("pid", 0),
                live=None,
                ready=None,
                live_url=svc["live_url"],
                ready_url=svc["ready_url"],
                release=svc.get("release", plan.get("release")),
            )
            if "strategy_mode" in svc:
                services[name]["strategy_mode"] = svc["strategy_mode"]
            if name == "ib-gateway" and not svc["skip"] and state == "RUNNING":
                try:
                    gateway = json.loads((RUN / "ibgateway/state.json").read_text())
                    app_state = gateway.get("state") if isinstance(gateway, dict) else None
                    if app_state in (
                        "startup",
                        "ready",
                        "backoff",
                        "needs_credentials",
                        "needs_attention",
                        "waiting_for_2fa",
                    ):
                        services[name]["application_state"] = app_state
                        if app_state == "waiting_for_2fa":
                            services[name]["application_code"] = "ib_key_confirmation_required"
                        elif gateway.get("code") == "login_or_2fa":
                            services[name]["application_code"] = "login_or_2fa"
                except (OSError, ValueError):
                    pass  # Process startup may precede the first published state.
            if not svc["skip"] and state != "CONFIG_DRIFT":
                for check in ("live", "ready"):
                    pending[name, check] = pool.submit(http_status, svc[check + "_url"], user_agent)
        for (name, check), result in pending.items():
            services[name][check] = result.result()
    if pid and confirmed:
        try:
            require_current_snapshot(api, plan)
        except (OSError, RuntimeError, ValueError, Fault):
            # A replacement during HTTP probes invalidates the sample's origin.
            confirmed = False
            for service in services.values():
                service.update(release=None, live=None, ready=None, live_url=None, ready_url=None)
    from runtime_root import deployment_identity

    return dict(
        supervisor=("RUNNING" if confirmed else "UNCONFIRMED") if pid else "STOPPED",
        supervisor_pid=pid,
        services=services,
        deployment=observation_source(plan, services) if confirmed else deployment_identity(None),
    )


def observation_source(plan, services):
    """Use the same effective plan as the probes, including individual release pins."""
    from runtime_root import deployment_identity

    agreed = None
    for name, item in services.items():
        if not item["enabled"] or item["state"] == "disabled":
            continue
        service = plan["services"][name]
        env = service.get("env")
        if not isinstance(env, dict):
            env = {}
        path = service.get("release")
        release = Path(path) if isinstance(path, str) else None
        identity = deployment_identity(
            {
                "profile": env.get("FERTILE_PROFILE"),
                "market_source": env.get("FERTILE_MARKET_SOURCE"),
                "release": release.name
                if release and release.parent == ROOT / "releases"
                else None,
            }
        )
        if agreed is None:
            agreed = identity
        else:
            for key, value in identity.items():
                if agreed[key] != value:
                    agreed[key] = None
    return agreed if agreed is not None else deployment_identity(None)


def switch(link, target):
    with tempfile.TemporaryDirectory(dir=ROOT) as staging:
        temp = Path(staging) / "current"
        temp.symlink_to(target, target_is_directory=True)
        os.replace(temp, link)


def rollback(ref, switch_only=False):
    if switch_only and daemon_pid():
        raise RuntimeError("stop supervisord with fertile down before switching a release")
    if not re.fullmatch("[0-9a-f]{7,40}", ref):
        raise ValueError("expected a built commit")
    matches = [
        p
        for p in (ROOT / "releases").glob(ref + "*")
        if re.fullmatch("[0-9a-f]{40}", p.name) and not p.is_symlink() and p.is_dir()
    ]
    if len(matches) != 1:
        raise ValueError("no unique built release for that commit")
    target, previous = matches[0], release_path()
    for item in (
        "fertile/scripts/fertile",
        "fertile/deploy/services.yaml",
        "bin/web",
        "bin/finance-api",
    ):
        if not (target / item).is_file():
            raise ValueError(f"incomplete rollback release: {item}")
    recorded = json.loads((target / "manifest.json").read_text())
    components = recorded["components"]
    subprocess.run(
        [
            sys.executable,
            SCRIPTS / "release-manifest.py",
            "verify",
            target,
            target.name,
            *(components[k] for k in ("finance", "web", "frontend")),
        ],
        check=True,
    )
    if target == previous:
        if not switch_only:
            ensure()
        return
    current = build_plan()
    check_queue_compatibility(current, release=target)
    # Even a switch-only rollback must not strand an enabled private reader
    # on a release predating its writer or diagnostics contract.
    settings = runtime_settings()
    strategy = current.get("services", {}).get("finance-strategy-sync", {})
    account_writer = current.get("services", {}).get("finance-accounts", {})
    auto_pull = strategy.get("strategy_mode") == "auto_pull" and strategy["skip"] != "disabled"
    if (
        account_writer.get("accounts_generation")
        or settings.get("FERTILE_ENABLE_ACCOUNTS") == "1"
        or settings.get("FERTILE_ENABLE_OPTION_HISTORY") == "1"
        or settings.get("FERTILE_ENABLE_STRATEGY_SYNC") == "1"
        or auto_pull
        or settings.get("FERTILE_LOG_REMOTE")
        or settings.get("FERTILE_RUN_MODE", "normal") != "normal"
    ):
        candidate = build_plan(release=target, use_pins=True)
        if account_writer.get("account_mode") in ("managed", "mixed") and candidate["services"].get(
            "finance-accounts", {}
        ).get("account_mode") not in ("managed", "mixed"):
            raise ValueError("selected release lacks managed account support")
        if auto_pull and (
            candidate["services"].get("finance-strategy-sync", {}).get("strategy_mode")
            != "auto_pull"
        ):
            raise ValueError("selected release has no automatic strategy sync service")
        if settings.get("FERTILE_ENABLE_OPTION_HISTORY") == "1":
            preflight_option_radar(candidate)
        for name in ("finance-accounts", "finance-options", "diagnostics"):
            preflight_observer(name, candidate["services"].get(name))
    # Reconcile only changed groups, including when reversing a failed switch.
    switch(ROOT / "current", target)
    if switch_only:
        return
    try:
        ensure()
    except Exception:
        switch(ROOT / "current", previous)
        ensure()
        raise


@contextmanager
def lock():
    RUN.mkdir(parents=True, exist_ok=True)
    LOGS.mkdir(parents=True, exist_ok=True)
    with (RUN / "control.lock").open("a") as handle:
        fcntl.flock(handle, fcntl.LOCK_EX)
        yield


def main():
    parser = argparse.ArgumentParser(prog="fertile")
    sub = parser.add_subparsers(dest="action", required=True)
    for action in ("up", "down", "ensure", "ensure-up", "container", "_container"):
        sub.add_parser(action)
    sub.add_parser("status").add_argument("--json", action="store_true")
    sub.add_parser("data-root", help="print the effective finance data root for this environment")
    for action in ("logs", "restart", "stop"):
        sub.add_parser(action).add_argument("name")
    rollback_cmd = sub.add_parser("rollback")
    rollback_cmd.add_argument("ref")
    rollback_cmd.add_argument(
        "--switch-only",
        action="store_true",
        help="switch the verified release with supervisord stopped",
    )
    args = parser.parse_args()
    if args.action in {"container", "_container"}:
        if (RUN / "restore-journal.json").exists():
            raise RuntimeError(
                "unfinished restore; run scripts/restore.sh before starting services"
            )
        if args.action == "_container":
            return run_container()
        command = container_command()
        os.execv(command[0], command)
    if args.action == "data-root":
        _, data = market_data(runtime_settings())
        print(data)
        return
    if args.action == "status":
        data = report()
        if args.json:
            print(json.dumps(data))
        else:
            print(f"supervisord {data['supervisor']} pid={data['supervisor_pid']}")
            for name, item in data["services"].items():
                extra = " " + item["application_state"] if "application_state" in item else ""
                if "application_code" in item:
                    extra += " (" + item["application_code"] + ")"
                if "strategy_mode" in item:
                    extra += " strategy_mode=" + item["strategy_mode"]
                print(
                    f"{name:24} {item['state']:24} pid={item['pid']} live={item['live']} ready={item['ready']}{extra}"
                )
        return
    if args.action == "logs":
        if not NAME.fullmatch(args.name):
            raise ValueError("invalid service name")
        os.execlp("tail", "tail", "-n", "100", str(LOGS / args.name / "stdout.log"))
    with lock():
        if args.action not in ("down", "stop") and (RUN / "restore-journal.json").exists():
            raise RuntimeError(
                "unfinished restore; run scripts/restore.sh to recover before starting services"
            )
        if args.action not in ("down", "stop"):
            from hot_upgrade import require_clear

            require_clear(ROOT)
        if args.action in ("up", "ensure", "ensure-up"):
            ensure()
        elif args.action == "down":
            down()
        elif args.action == "rollback":
            if daemon_pid():
                active_programs(connection())
            rollback(args.ref, args.switch_only)
        else:
            if args.name in EXTERNAL_PROGRAMS:
                raise ValueError(f"{args.name} is external to the fertile supervisor")
            if not daemon_pid():
                if args.action == "stop":
                    return
                raise ValueError("supervisord is stopped; follow the Ruler runbook restart checks")
            plan = snapshot_plan()
            api = connection()
            require_configuration(api, plan)
            svc = plan["services"].get(args.name)
            if not svc or svc["skip"]:
                raise ValueError(f"service unavailable: {args.name}")
            if args.name == "finance-api" and args.action == "restart":
                requested = runtime_settings().get("FERTILE_ENABLE_MARKET_RADAR", "0")
                active = "1" if svc["env"].get("FINANCE_MARKET_RADAR_FILE") else "0"
                if requested != active:
                    raise ValueError("market radar setting changed. Run fertile ensure first")
                preflight_market_radar(svc)
            if args.action == "restart" and args.name in (
                "finance-strategy-sync",
                "finance-accounts",
                "finance-options",
                "diagnostics",
                "finance-api",
                "web",
                "healthwatch",
            ):
                check_observer_restart(args.name, svc, build_plan())
            stop_group(api, args.name)
            if args.action == "stop":
                return
            require_current_snapshot(api, plan)
            if args.name == "web":
                prepare_web(plan)
            elif svc.get("role") == "notifier":
                prepare_notifier(plan)
            api.startProcess(args.name, True)


if __name__ == "__main__":
    try:
        if IS_CHILD_LAUNCHER:
            run_child(*sys.argv[2:])
        else:
            sys.exit(main())
    except (
        OSError,
        ValueError,
        RuntimeError,
        KeyError,
        subprocess.CalledProcessError,
        Fault,
    ) as exc:
        sys.exit(f"fertile: {exc}")
