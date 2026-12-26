"""Read the private IBKR configuration shared by Gateway and finance."""

from contextlib import contextmanager
from dataclasses import dataclass, field, replace
import os
import re
import stat


UNIFIED_SECRET = "ibkr.env"
LEGACY_SECRET = "ibkr-paper.env"
CHANNEL_SECRETS = {
    "paper": "ibkr-paper-channel.env",
    "live": "ibkr-live-channel.env",
}
GATEWAY_ADDRESS = "IB_GATEWAY_ADDRESS"
AUTO_RESTART_TIME = "IB_GATEWAY_AUTO_RESTART_TIME"
LOGIN_KEYS = {"IBKR_USERNAME", "IBKR_PASSWORD"}
ACCOUNT_KEYS = {"IB_ACCOUNT_MODE", "IB_ALLOWED_ACCOUNT", "IB_PAPER_ACCOUNT_PREFIX"}
PORTS = {"paper": 4002, "live": 4001}
DEDICATED_PORTS = {"paper": 4003, "live": 4004}


class GatewayError(RuntimeError):
    """The message is a fixed code safe for operator logs."""


@dataclass(frozen=True)
class IbkrConfig:
    mode: str
    allowed_account: str | None = field(repr=False)
    address: str
    port: int
    restart_time: str
    secret_version: tuple[int, int, int] | None
    values: dict[str, str] = field(repr=False)


def gateway_settings(root):
    """Read only the non-secret Gateway overrides from runtime.env and the environment."""
    keys = (GATEWAY_ADDRESS, AUTO_RESTART_TIME)
    settings = {}
    try:
        fd = os.open(root / "config/runtime.env", os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    except FileNotFoundError:
        pass
    except OSError:
        raise GatewayError("invalid_runtime_configuration") from None
    else:
        try:
            with os.fdopen(fd) as stream:
                if not stat.S_ISREG(os.fstat(fd).st_mode):
                    raise GatewayError("invalid_runtime_configuration")
                from runtime_root import parse_settings

                settings = parse_settings(stream, keys=keys)
        except (OSError, ValueError):
            raise GatewayError("invalid_runtime_configuration") from None
    settings.update({key: os.environ[key] for key in keys if key in os.environ})
    return settings


@contextmanager
def _open_secret(root, *, channel=None):
    # Open relative to the verified directory descriptor to avoid following a
    # replaced secrets directory between the path check and the file open.
    if channel is not None and channel not in CHANNEL_SECRETS:
        raise GatewayError("invalid_account_mode")
    flags = os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK
    try:
        directory = os.open(root / "secrets", flags | os.O_DIRECTORY)
    except FileNotFoundError:
        raise GatewayError("needs_credentials") from None
    except OSError:
        raise GatewayError("invalid_credentials_permissions") from None
    try:
        if channel is not None:
            name = CHANNEL_SECRETS[channel]
            try:
                fd = os.open(name, flags, dir_fd=directory)
            except FileNotFoundError:
                raise GatewayError("needs_credentials") from None
            except OSError:
                raise GatewayError("invalid_credentials_permissions") from None
        else:
            name = UNIFIED_SECRET
            try:
                try:
                    fd = os.open(name, flags, dir_fd=directory)
                except FileNotFoundError:
                    name = LEGACY_SECRET
                    fd = os.open(name, flags, dir_fd=directory)
            except FileNotFoundError:
                raise GatewayError("needs_credentials") from None
            except OSError:
                raise GatewayError("invalid_credentials_permissions") from None
    finally:
        os.close(directory)
    with os.fdopen(fd, "rb") as stream:
        info = os.fstat(fd)
        if (
            not stat.S_ISREG(info.st_mode)
            or stat.S_IMODE(info.st_mode) != 0o600
            or info.st_uid != os.getuid()
        ):
            raise GatewayError("invalid_credentials_permissions")
        yield stream, name, (info.st_dev, info.st_ino, info.st_mtime_ns)


def check_ibkr_secret(root, *, channel=None):
    """Check file metadata without reading credentials."""
    with _open_secret(root, channel=channel):
        pass


def _read_secret(stream, name):
    try:
        data = stream.read(8193)
        if len(data) > 8192 or b"\0" in data:
            raise GatewayError("invalid_credentials_file")
        lines = data.decode().splitlines()
    except (OSError, UnicodeError):
        raise GatewayError("invalid_credentials_file") from None
    allowed = LOGIN_KEYS | (
        {"IB_ACCOUNT_MODE", "IB_ALLOWED_ACCOUNT"}
        if name in {UNIFIED_SECRET, *CHANNEL_SECRETS.values()}
        else set()
    )
    values = {}
    for line in lines:
        if not line or line.startswith("#"):
            continue
        key, sep, value = line.partition("=")
        if not sep or key not in allowed or key in values:
            raise GatewayError("invalid_credentials_file")
        values[key] = value
    if not all(values.get(key) for key in LOGIN_KEYS):
        raise GatewayError("invalid_credentials_file")
    return values


def load_ibkr(
    root,
    *,
    address=None,
    restart_time=None,
    read=True,
    required=True,
    channel=None,
):
    try:
        with _open_secret(root, channel=channel) as (stream, name, version):
            values = _read_secret(stream, name)
    except GatewayError as error:
        if required or str(error) != "needs_credentials":
            raise
        values, version = {}, None

    mode = values.get("IB_ACCOUNT_MODE", channel or "paper")
    if mode not in PORTS or (channel is not None and mode != channel):
        raise GatewayError("invalid_account_mode")
    account = values.get("IB_ALLOWED_ACCOUNT") or None
    if (mode == "live" or (channel is not None and version is not None)) and account is None:
        raise GatewayError("missing_allowed_account")
    pattern = r"U[0-9]+" if mode == "live" else r"DU[A-Za-z0-9]+"
    if account is not None and not re.fullmatch(pattern, account):
        raise GatewayError("invalid_allowed_account")
    port = PORTS[mode]
    if address is not None:
        match = re.fullmatch(
            r"(?:127\.0\.0\.1|localhost):([0-9]{1,5})", address, re.IGNORECASE | re.ASCII
        )
        if not match or not 1 <= int(match[1]) <= 65535:
            raise GatewayError("invalid_gateway_address")
        if int(match[1]) != port:
            raise GatewayError("invalid_gateway_port")
    restart_time = "23:45" if restart_time is None else restart_time
    if not re.fullmatch(r"(?:[01][0-9]|2[0-3]):[0-5][0-9]", restart_time):
        raise GatewayError("invalid_restart_time")
    login = {key: values[key] for key in LOGIN_KEYS if key in values} if read else {}
    return IbkrConfig(mode, account, f"127.0.0.1:{port}", port, restart_time, version, login)


def load_dual_channels(root, *, read=True, restart_time=None) -> dict[str, IbkrConfig]:
    """Load configured Paper and Live channel profiles and enforce distinct IBKR logins."""
    loaded: dict[str, IbkrConfig] = {}
    full_logins: dict[str, IbkrConfig] = {}
    for ch in ("paper", "live"):
        secret_file = root / "secrets" / CHANNEL_SECRETS[ch]
        if not os.path.lexists(secret_file):
            continue
        full_cfg = load_ibkr(root, read=True, channel=ch, restart_time=restart_time)
        if not full_cfg.values["IBKR_USERNAME"].strip():
            raise GatewayError("invalid_credentials_file")
        full_logins[ch] = full_cfg
        loaded[ch] = full_cfg if read else replace(full_cfg, values={})
    if "paper" in full_logins and "live" in full_logins:
        paper_user = full_logins["paper"].values["IBKR_USERNAME"].strip()
        live_user = full_logins["live"].values["IBKR_USERNAME"].strip()
        if paper_user.casefold() == live_user.casefold():
            raise GatewayError("duplicate_channel_login")
        if full_logins["paper"].allowed_account == full_logins["live"].allowed_account:
            raise GatewayError("invalid_allowed_account")
    return loaded
