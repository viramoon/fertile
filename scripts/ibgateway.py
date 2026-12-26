"""Run the loopback-only, read-only Gateway with a persistent login budget."""

import configparser
import errno
import io
import fcntl
import hashlib
import json
import os
from pathlib import Path
import re
import secrets
import signal
import socket
import subprocess
import sys
import tempfile
from threading import Event, Thread
import time
from contextlib import contextmanager

from ibkr_config import (
    AUTO_RESTART_TIME,
    GATEWAY_ADDRESS,
    GatewayError,
    check_ibkr_secret,
    gateway_settings,
    load_dual_channels,
    load_ibkr,
)
from runtime_root import resolve_root

ROOT = resolve_root().resolve()
CHANNEL: str | None = None
RUN = ROOT / "run/ibgateway"
DATA = ROOT / "data/ibgateway"
LOG = ROOT / "logs/ibgateway"
STATE = RUN / "state.json"
INI = RUN / "config.ini"
POLICY = ROOT / "tools/ibgateway/loopback.so"
DISPLAY = ":87"
BUDGET = 3


def select_channel(channel: str | None) -> None:
    global CHANNEL, RUN, DATA, LOG, STATE, INI, DISPLAY
    if channel is None:
        return
    if channel not in ("paper", "live"):
        raise GatewayError("invalid_account_mode")
    CHANNEL = channel
    suffix = "-live" if channel == "live" else "-paper"
    RUN = ROOT / f"run/ibgateway{suffix}"
    DATA = ROOT / f"data/ibgateway{suffix}-channel"
    LOG = ROOT / f"logs/ibgateway{suffix}"
    STATE = RUN / "state.json"
    INI = RUN / "config.ini"
    DISPLAY = ":88" if channel == "live" else ":87"


LOGIN_TIMEOUT = 150
LIVE_2FA_TIMEOUT = 180
WAITING_FOR_2FA = "waiting_for_2fa"
CONFIRMATION_REQUIRED = "ib_key_confirmation_required"
PROBE_ERRORS = {
    b"IB_ACCOUNT_MODE_INVALID": "invalid_account_mode",
    b"IB_ALLOWED_ACCOUNT_REQUIRED": "missing_allowed_account",
    b"IB_ALLOWED_ACCOUNT_INVALID": "invalid_allowed_account",
    b"IB_GATEWAY_ADDRESS_INVALID": "invalid_gateway_address",
    b"IB_GATEWAY_PORT_MODE_MISMATCH": "invalid_gateway_port",
    b"IB_MANAGED_ACCOUNT_REJECTED": "invalid_account_identity",
    b"IB_API_NOT_READ_ONLY": "invalid_readonly_api",
}
PERMANENT_PROBE_ERRORS = {*PROBE_ERRORS.values(), "unsafe_listener"}
IBC_LINE = re.compile(
    rb"[0-9]{4}-[0-9]{2}-[0-9]{2} [0-9]{2}:[0-9]{2}:[0-9]{2}:[0-9]{3} IBC: ([^\r\n]*)\r?\n"
)
IBC_2FA = {
    b"Second Factor Authentication initiated",
    b"Login frame has now become SecondFactorAuthenticationDialog",
    b"detected dialog entitled: Second Factor Authentication; event=Opened",
}
IBC_READONLY = re.compile(rb"Read-Only API checkbox is (?:already|now) set to: (true|false)")


def write_private(path, data):
    with tempfile.NamedTemporaryFile(dir=path.parent, mode="w", delete=False) as f:
        tmp = Path(f.name)
        try:
            f.write(data)
            f.flush()
            os.fsync(f.fileno())
        except BaseException:
            tmp.unlink(missing_ok=True)
            raise
    tmp.replace(path)


def state(name, attempts=0, code=None):
    result = dict(state=name, attempts=attempts, time=int(time.time()))
    if code:
        result["code"] = code
    write_private(STATE, json.dumps(result) + "\n")
    if code:
        with (LOG / "events.jsonl").open("a") as f:
            print(json.dumps(result), file=f)
    return result


def read_state():
    try:
        return json.loads(STATE.read_text())
    except FileNotFoundError:
        return {"state": "stopped", "attempts": 0}


@contextmanager
def locked(name, blocking=True):
    with (RUN / name).open("a") as f:
        fcntl.flock(f, fcntl.LOCK_EX | (0 if blocking else fcntl.LOCK_NB))
        yield


def configuration(read=True):
    settings = gateway_settings(ROOT)
    if CHANNEL is not None:
        dual = load_dual_channels(ROOT, read=read, restart_time=settings.get(AUTO_RESTART_TIME))
        if CHANNEL not in dual:
            raise GatewayError("needs_credentials")
        return dual[CHANNEL]
    return load_ibkr(
        ROOT,
        address=settings.get(GATEWAY_ADDRESS),
        restart_time=settings.get(AUTO_RESTART_TIME),
        read=read,
    )


def property_value(value):
    # Preserve literal spaces, backslashes and non-ASCII without shell interpolation.
    raw = value.encode("utf-16-be")
    return "".join("\\u%04x" % int.from_bytes(raw[n : n + 2], "big") for n in range(0, len(raw), 2))


def ibc_properties(config):
    hour, minute = map(int, config.restart_time.split(":"))
    properties = {
        "IbLoginId": property_value(config.values["IBKR_USERNAME"]),
        "IbPassword": property_value(config.values["IBKR_PASSWORD"]),
        "TradingMode": config.mode,
        "ReadOnlyApi": "yes",
        "OverrideTwsApiPort": str(config.port),
        # IBC dismisses the new session with this action and leaves the existing one in place.
        "ExistingSessionDetectedAction": "secondary",
        "AcceptIncomingConnectionAction": "reject",
        "ReloginAfterSecondFactorAuthenticationTimeout": "no",
        "ExitAfterSecondFactorAuthenticationTimeout": "yes",
        "SecondFactorAuthenticationTimeout": str(
            LIVE_2FA_TIMEOUT if config.mode == "live" else 120
        ),
        "AutoRestartTime": f"{hour % 12 or 12:02d}:{minute:02d} {'AM' if hour < 12 else 'PM'}",
        "LogStructureWhen": "never",
        "CommandServerPort": "0",
    }
    return "".join(f"{key}={val}\n" for key, val in properties.items())


def verify_readonly(config):
    # Verify the exact private file Java will read, including duplicate or escaped property names.
    try:
        actual = INI.read_bytes()
    except OSError:
        raise GatewayError("invalid_readonly_api") from None
    if (
        actual.splitlines().count(b"ReadOnlyApi=yes") != 1
        or actual != ibc_properties(config).encode()
    ):
        raise GatewayError("invalid_readonly_api")


def settings_dir(config):
    if CHANNEL is not None:
        return DATA
    return DATA.with_name("ibgateway-live") if config.mode == "live" else DATA


def configure(config):
    write_private(INI, ibc_properties(config))
    directory = settings_dir(config)
    directory.mkdir(mode=0o700, parents=True, exist_ok=True)
    jts = directory / "jts.ini"
    cfg = configparser.RawConfigParser(strict=False)
    cfg.optionxform = str
    cfg.read(jts)
    for section, options in {
        "IBGateway": {"TrustedIPs": "127.0.0.1", "ApiOnly": "true"},
        "Logon": {"Locale": "en", "TimeZone": "UTC", "UseSSL": "true"},
    }.items():
        if not cfg.has_section(section):
            cfg.add_section(section)
        for key, value in options.items():
            cfg.set(section, key, value)
    output = io.StringIO()
    cfg.write(output, space_around_delimiters=False)
    write_private(jts, output.getvalue())


def listeners(port=4002):
    result = []
    for name in ("tcp", "tcp6"):
        path = Path("/proc/net") / name
        if name == "tcp6" and not path.exists():
            continue
        for line in path.read_text().splitlines()[1:]:
            fields = line.split()
            addr, raw_port = fields[1].split(":")
            listening_port = int(raw_port, 16)
            if fields[3] != "0A" or listening_port not in (4001, 4002):
                continue
            if addr != "0100007F" or name != "tcp":
                raise GatewayError("unsafe_listener")
            if listening_port != port:
                if CHANNEL is not None:
                    continue
                raise GatewayError("unsafe_listener")
            result.append(addr)
    return bool(result)


def probe(config=None):
    config = config if config is not None else configuration()
    if not listeners(config.port):
        raise GatewayError("not_listening")
    verify_readonly(config)
    env = {name: val for name, val in os.environ.items() if not name.startswith(("IBKR_", "IB_"))}
    env.update(
        IB_GATEWAY_ADDRESS=config.address,
        IB_ACCOUNT_MODE=config.mode,
        IB_LIVE_TEST="1",
        FINANCE_CONFIG_DIR=str(ROOT / "current/finance/config"),
    )
    if config.allowed_account is not None:
        env["IB_ALLOWED_ACCOUNT"] = config.allowed_account
    with locked("probe.lock"):
        try:
            proc = subprocess.run(
                [ROOT / "current/bin/finance-ib", "probe"], env=env, capture_output=True, timeout=12
            )
            if proc.returncode:
                # Only recognize finance's fixed diagnostic tokens and never show its output.
                error = re.match(
                    rb"(?:IBKR probe failed after [0-9]+ ms: (?:configuration: )?)?(IB_[A-Z_]+):",
                    proc.stderr,
                )
                raise GatewayError(PROBE_ERRORS.get(error[1] if error else None, "probe_failed"))
            report = json.loads(proc.stdout)
        except (subprocess.SubprocessError, ValueError, OSError):
            raise GatewayError("probe_failed") from None
    if not isinstance(report, dict):
        raise GatewayError("probe_failed")
    accounts = report.get("managed_accounts")
    prefix = "U" if config.mode == "live" else "DU"
    masked_pattern = (
        r"U\*{3}(?:[0-9]{3})?" if config.mode == "live" else r"DU\*{3}(?:[A-Za-z0-9]{3})?"
    )
    if (
        not isinstance(accounts, list)
        or not accounts
        or not all(
            isinstance(account, str) and re.fullmatch(masked_pattern, account)
            for account in accounts
        )
    ):
        raise GatewayError("invalid_account_identity")
    if config.allowed_account is not None:
        suffix = config.allowed_account.removeprefix(prefix)
        masked = prefix + "***" + (suffix[-3:] if len(suffix) > 3 else "")
        if accounts != [masked]:
            raise GatewayError("invalid_account_identity")
    server_time = report.get("server_time_unix")
    if type(server_time) is not int or server_time <= 0:
        raise GatewayError("invalid_server_time")
    return {
        "state": "ready",
        "address": config.address,
        "account_mode": config.mode,
        "account_prefix": prefix,
        "accounts": len(accounts),
        "server_time_unix": server_time,
    }


def display_environment():
    env = {
        name: os.environ[name]
        for name in ("HOME", "PATH", "LANG", "LC_ALL", "LC_CTYPE")
        if name in os.environ
    }
    return dict(env, DISPLAY=DISPLAY, XAUTHORITY=str(RUN / "Xauthority"), TZ="UTC")


def xvfb():
    configuration(read=False)
    if Path("/tmp/.X11-unix/X" + DISPLAY[1:]).exists():
        raise GatewayError("display_in_use")
    cookie = RUN / "Xauthority"
    write_private(cookie, "")
    # xauth reads the cookie on stdin; shell history and process arguments stay clean.
    subprocess.run(
        ["xauth", "-q", "-f", str(cookie)],
        input=f"add {DISPLAY} . {secrets.token_hex(16)}\n",
        text=True,
        check=True,
    )
    os.execvpe(
        "Xvfb",
        ["Xvfb", DISPLAY, "-screen", "0", "1024x768x24", "-nolisten", "tcp", "-auth", str(cookie)],
        display_environment(),
    )


def stop_group(child):
    # ibcstart.sh launches a shell and a Java process. Clean the whole group.
    try:
        os.killpg(child.pid, signal.SIGTERM)
        child.wait(timeout=3)
    except (ProcessLookupError, subprocess.TimeoutExpired):
        pass
    try:
        os.killpg(child.pid, signal.SIGKILL)
    except ProcessLookupError:
        pass
    child.wait()


def verify_bind(port=4002):
    # Exercise the *child's* dynamic loader and kernel bind result before giving IBC credentials.
    with socket.socket() as sock:
        sock.bind(("0.0.0.0", port))
        if sock.getsockname() != ("127.0.0.1", port):
            raise GatewayError("invalid_loopback_policy")
    inactive = 4001 if port == 4002 else 4002
    for family, host, forbidden in (
        (socket.AF_INET, "0.0.0.0", inactive),
        (socket.AF_INET6, "::", port),
        (socket.AF_INET6, "::", inactive),
    ):
        try:
            with socket.socket(family) as sock:
                sock.bind((host, forbidden))
        except OSError as err:
            if err.errno == errno.EACCES or (
                family == socket.AF_INET6 and err.errno == errno.EAFNOSUPPORT
            ):
                continue
            raise
        raise GatewayError("invalid_loopback_policy")


def group_identity(pid):
    try:
        proc = Path("/proc") / str(pid)
        if proc.stat().st_uid != os.getuid():
            return None
        # Fields after comm start at process state; require our recorded session leader.
        fields = (proc / "stat").read_text().rsplit(")", 1)[1].split()
        if int(fields[2]) == pid and int(fields[3]) == pid:
            return fields[19]
    except (FileNotFoundError, ProcessLookupError):
        pass
    return None


def reap_previous_group():
    marker = RUN / "process.json"
    if not marker.exists():
        return
    previous = json.loads(marker.read_text())
    pid = previous["pid"]
    try:
        os.killpg(pid, 0)
    except ProcessLookupError:
        marker.unlink()
        return
    if not previous["start"] or group_identity(pid) != previous["start"]:
        raise GatewayError("orphaned_gateway_group")
    os.killpg(pid, signal.SIGTERM)
    time.sleep(1)
    try:
        os.killpg(pid, signal.SIGKILL)
    except ProcessLookupError:
        pass
    marker.unlink()


def startup():
    with locked("launcher.lock", blocking=False):
        try:
            reap_previous_group()
            gateway_loop()
        finally:
            INI.unlink(missing_ok=True)


class LiveSignals:
    def __init__(self):
        self.confirmation = Event()
        self.rejected = Event()
        self.readonly_rejected = Event()
        self.readonly_generation = None


def read_ibc_signals(stream, signals):
    # IBC can write credentials and account identifiers. Consume bounded lines,
    # recognize only exact vendor/launcher markers, and discard every byte.
    at_line_start = True
    generation = None
    readonly = False
    with stream:
        while line := stream.readline(4096):
            if at_line_start:
                if start := re.fullmatch(rb"fertile_ib_java_started ([1-9][0-9]{0,8}\n)", line):
                    generation = start[1].decode("ascii")
                    readonly = False
                elif line == b"fertile_ib_java_start_rejected\n":
                    signals.rejected.set()
                elif line == b"fertile_ib_java_readonly_rejected\n":
                    signals.readonly_rejected.set()
                elif entry := IBC_LINE.fullmatch(line):
                    message = entry[1]
                    if message in IBC_2FA:
                        signals.confirmation.set()
                    elif setting := IBC_READONLY.fullmatch(message):
                        readonly = setting[1] == b"true"
                        if not readonly:
                            signals.readonly_rejected.set()
                    elif message == b"could not find Read-Only API checkbox":
                        signals.readonly_rejected.set()
                    elif readonly and message == b"Configuration tasks completed":
                        signals.readonly_generation = generation
            at_line_start = line.endswith(b"\n")


def java_generation(directory):
    try:
        value = (directory / "generation").read_text()
    except FileNotFoundError:
        return None
    if not re.fullmatch(r"[1-9][0-9]{0,8}\n", value):
        raise GatewayError("invalid_java_generation")
    return value


def live_readiness():
    try:
        marker = json.loads((RUN / "process.json").read_text())
        name = marker.get("java_guard") if isinstance(marker, dict) else None
        if not isinstance(name, str) or not re.fullmatch(r"java-[a-z0-9_]{8}", name):
            return None
        directory = RUN / name
        generation = java_generation(directory)
        if generation and (directory / "restart-allowed").read_text() == generation:
            return name, generation
    except (FileNotFoundError, ValueError):
        pass  # A warm restart consumes the permit before advancing the generation.
    return None


def monitor_ibc(child, config, attempts, java_guard, signals):
    # A prompt isn't a failed login. Retain the prior budget even when the
    # prompt times out or the vendor process exits while it is pending.
    before_login = attempts - 1
    waiting_until = None
    ready_generation = None
    starting_generation = None
    deadline = time.monotonic() + LOGIN_TIMEOUT
    while child.poll() is None:
        if signals.readonly_rejected.is_set():
            raise GatewayError("invalid_readonly_api")
        if signals.rejected.is_set():
            break
        if signals.confirmation.is_set() and waiting_until is None:
            state(WAITING_FOR_2FA, before_login, CONFIRMATION_REQUIRED)
            waiting_until = time.monotonic() + LIVE_2FA_TIMEOUT
        current = configuration(read=False)
        if (
            config.secret_version,
            config.mode,
            config.allowed_account,
            config.address,
            config.restart_time,
        ) != (
            current.secret_version,
            current.mode,
            current.allowed_account,
            current.address,
            current.restart_time,
        ):
            raise GatewayError("ibkr_configuration_changed")
        generation = java_generation(java_guard) if java_guard else None
        if ready_generation is not None and generation != starting_generation:
            starting_generation = generation
            if waiting_until is None:
                state("startup", attempts)
        if java_guard and (generation is None or generation != signals.readonly_generation):
            verify_readonly(config)
            listeners(config.port)
            if time.monotonic() >= (waiting_until if waiting_until is not None else deadline):
                break
            time.sleep(5)
            continue
        try:
            probe(config)
        except GatewayError as err:
            if str(err) in PERMANENT_PROBE_ERRORS:
                raise
        else:
            if not java_guard or (
                generation is not None and generation == java_generation(java_guard)
            ):
                if attempts or waiting_until is not None or generation != ready_generation:
                    attempts = before_login = 0
                    waiting_until = None
                    signals.confirmation.clear()
                    state("ready")
                if java_guard and generation != ready_generation:
                    write_private(java_guard / "restart-allowed", generation)
                    ready_generation = starting_generation = generation
                # A warm daily restart can take as long as the initial live handshake.
                deadline = time.monotonic() + (LOGIN_TIMEOUT if java_guard else 45)
        if time.monotonic() >= (waiting_until if waiting_until is not None else deadline):
            break
        time.sleep(5)
    return attempts, before_login


def run_ibc(config, attempts, args, env, java, java_guard):
    signals = LiveSignals()
    if java_guard:
        (java_guard / "java").symlink_to(Path(__file__).resolve().with_name("ibgateway-java"))
        env.update(
            FERTILE_IB_REAL_JAVA=str(java),
            FERTILE_IB_JAVA_GUARD_DIR=str(java_guard),
            FERTILE_IB_INI_SHA256=hashlib.sha256(ibc_properties(config).encode()).hexdigest(),
        )
    args.append(f"--java-path={java_guard or java.parent}")
    with locked("login.lock"):
        verify_readonly(config)
        state("startup", attempts + 1)
        child = subprocess.Popen(
            args,
            env=env,
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE if java_guard else subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            start_new_session=True,
        )
        marker = RUN / "process.json"
        reader = None
        try:
            if java_guard:
                reader = Thread(target=read_ibc_signals, args=(child.stdout, signals), daemon=True)
                reader.start()
            process = {"pid": child.pid, "start": group_identity(child.pid)}
            if java_guard:
                process["java_guard"] = java_guard.name
            write_private(marker, json.dumps(process))
            attempts, before_login = monitor_ibc(child, config, attempts + 1, java_guard, signals)
        finally:
            stop_group(child)
            if reader is not None:
                reader.join(timeout=1)
            marker.unlink(missing_ok=True)
            INI.unlink(missing_ok=True)
        if signals.readonly_rejected.is_set():
            raise GatewayError("invalid_readonly_api")
        if signals.confirmation.is_set() or (java_guard and child.returncode == 87):
            # Also handle a vendor process that exits before the poll loop sees its prompt.
            if read_state()["state"] != WAITING_FOR_2FA:
                state(WAITING_FOR_2FA, before_login, CONFIRMATION_REQUIRED)
        elif java_guard:
            state("needs_attention", max(attempts, 1), "live_login_failed")
    return max(attempts, 1)


def gateway_loop():
    while True:
        info = read_state()
        attempts = int(info.get("attempts", 0))
        if info["state"] in ("needs_attention", WAITING_FOR_2FA):
            # Stay alive while parked, including after a supervisor restart.
            time.sleep(5)
            continue
        if attempts >= BUDGET:
            state("needs_attention", attempts, "login_or_2fa")
            continue
        config = configuration()
        if config.mode == "live" and attempts:
            state("needs_attention", attempts, "live_login_failed")
            continue
        if listeners(config.port):
            raise GatewayError("port_in_use")
        gw_ver = os.environ.get("IB_GATEWAY_VERSION", "")
        ibc_ver = os.environ.get("IBC_VERSION", "")
        java = ROOT / "tools/ibgateway" / gw_ver / "jre/bin/java"
        ibc = ROOT / "tools/ibc" / ibc_ver
        if not all(
            path.is_file()
            for path in (
                java,
                ibc / "scripts/ibcstart.sh",
                ibc / "IBC.jar",
                ROOT / "current/bin/finance-ib",
                POLICY,
            )
        ):
            raise GatewayError("needs_installation")
        # An ignored or broken LD_PRELOAD must prevent login, even when the file exists.
        env = dict(
            display_environment(), LD_PRELOAD=str(POLICY), FERTILE_IB_API_PORT=str(config.port)
        )
        if config.mode == "paper":
            env["JAVA_TOOL_OPTIONS"] = "-Djava.net.preferIPv4Stack=true"
        checked = subprocess.run(
            [sys.executable, __file__, "--verify-bind", str(config.port)],
            env=env,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        )
        if checked.returncode:
            raise GatewayError("invalid_loopback_policy")
        configure(config)
        for _ in range(15):
            x_ready = subprocess.run(
                ["xdpyinfo"], env=env, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL
            )
            if not x_ready.returncode:
                break
            time.sleep(1)
        else:
            raise GatewayError("xvfb_unavailable")
        args = [
            ibc / "scripts/ibcstart.sh",
            gw_ver,
            "--gateway",
            f"--tws-path={ROOT}/tools",
            f"--tws-settings-path={settings_dir(config)}",
            f"--ibc-path={ibc}",
            f"--ibc-ini={INI}",
            f"--mode={config.mode}",
            "--on2fatimeout=exit",
        ]
        if config.mode == "live":
            with tempfile.TemporaryDirectory(prefix="java-", dir=RUN) as guard:
                run_ibc(config, attempts, args, env, java, Path(guard))
        else:
            attempts = run_ibc(config, attempts, args, env, java, None)
            if attempts >= BUDGET:
                state("needs_attention", attempts, "login_or_2fa")
                continue
            state("backoff", attempts, "gateway_disconnected")
            time.sleep(5 if attempts == 1 else 20)


def main(command):
    os.umask(0o077)
    for path in (RUN, DATA, LOG):
        path.mkdir(mode=0o700, parents=True, exist_ok=True)
    try:
        if command == "reset":
            with locked("login.lock", blocking=False):
                if read_state().get("state") not in ("needs_attention", WAITING_FOR_2FA):
                    raise GatewayError("reset_requires_attention_state")
                print(json.dumps(state("stopped")))
        elif command == "status":
            check_ibkr_secret(ROOT, channel=CHANNEL)
            print(json.dumps(read_state()))
        elif command == "check":
            config = configuration()
            current = read_state()
            if current["state"] in ("needs_attention", WAITING_FOR_2FA):
                print(json.dumps(current))
                return 1
            if config.mode == "live":
                if current["state"] != "ready":
                    print(json.dumps(current))
                    return 1
                generation = live_readiness()
                if generation is None:
                    raise GatewayError("gateway_restarting")
            report = probe(config)
            if config.mode == "live" and generation != live_readiness():
                raise GatewayError("gateway_restarting")
            print(json.dumps(report))
        elif command == "xvfb":
            xvfb()
        elif command == "run":
            configuration(read=False)
            startup()
        else:
            print(
                "Usage: ibgateway.sh [--channel paper|live] {xvfb|run|check|status|reset}",
                file=sys.stderr,
            )
            return 2
    except BlockingIOError:
        print(json.dumps({"state": "already_running"}))
        return 1
    except (
        GatewayError,
        OSError,
        ValueError,
        configparser.Error,
        subprocess.SubprocessError,
    ) as err:
        name = str(err) if isinstance(err, GatewayError) else "invalid_runtime_configuration"
        if command == "run":
            if name == "needs_credentials":
                state(name)
            else:
                state("needs_attention", read_state().get("attempts", 0), name)
        print(json.dumps({"state": name, "code": name}))
        return 1
    return 0


if __name__ == "__main__":
    if sys.argv[1:2] == ["--verify-bind"] and sys.argv[2:] in ([], ["4001"], ["4002"]):
        verify_bind(int(sys.argv[2]) if len(sys.argv) == 3 else 4002)
        sys.exit(0)
    signal.signal(signal.SIGTERM, lambda *_: sys.exit(0))
    signal.signal(signal.SIGINT, lambda *_: sys.exit(0))
    argv = sys.argv[1:]
    if len(argv) == 3 and argv[0] == "--channel" and argv[1] in ("paper", "live"):
        select_channel(argv[1])
        argv = argv[2:]
    sys.exit(main(argv[0] if len(argv) == 1 else ""))
