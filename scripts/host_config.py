"""Private files for the opt-in host console. No paths or commands from HTTP."""

from contextlib import contextmanager
import fcntl
import hashlib
import json
import os
from pathlib import Path
import re
import secrets
import stat
import tempfile

from ibkr_config import CHANNEL_SECRETS, load_ibkr


class Refused(ValueError):
    """Only fixed error codes and safe field hints are returned to the browser."""

    def __init__(self, code="invalid", *, details=None, current_state=None):
        super().__init__(code)
        self.code = code
        self.details = list(details) if details else []
        self.current_state = current_state


def check(
    condition,
    code="invalid",
    *,
    field=None,
    label=None,
    reason=None,
    suggestion=None,
    details=None,
):
    if not condition:
        items = list(details) if details else []
        if field or label or reason or suggestion:
            item = {}
            if field:
                item["field"] = field
            if label:
                item["label"] = label
            if reason:
                item["reason"] = reason
            if suggestion:
                item["suggestion"] = suggestion
            items.append(item)
        raise Refused(code, details=items)


def unique(pairs):
    fields = dict(pairs)
    check(len(fields) == len(pairs))
    return fields


def decode(raw):
    obj = json.loads(raw, object_pairs_hook=unique)
    check(type(obj) is dict)
    return obj


def fields(obj, *expected):
    check(type(obj) is dict and set(obj) == set(expected))


def private_dir(path):
    check(path.is_absolute() and path.resolve() == path, "unsafe")
    path.mkdir(mode=0o700, exist_ok=True)
    info = path.lstat()
    check(
        stat.S_ISDIR(info.st_mode)
        and stat.S_IMODE(info.st_mode) == 0o700
        and info.st_uid == os.getuid(),
        "unsafe",
    )
    return path


def read(path, limit=65536):
    check(path.parent.resolve() == path.parent, "unsafe")
    with os.fdopen(os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK), "rb") as stream:
        info = os.fstat(stream.fileno())
        check(
            stat.S_ISREG(info.st_mode)
            and stat.S_IMODE(info.st_mode) == 0o600
            and info.st_uid == os.getuid()
            and info.st_nlink == 1
            and info.st_size <= limit,
            "unsafe",
        )
        data = stream.read(limit + 1)
    check(len(data) <= limit, "unsafe")
    return data


def drive_migration_state(directory):
    path = directory / "fresh-host-migration.json"
    if not os.path.lexists(path):
        return None
    try:
        state = decode(read(path, 256 * 1024))
        if isinstance(state, dict):
            return state
    except (OSError, ValueError):
        pass
    return {"state": "blocked", "business_writes_allowed": False}


def drive_write_blocked(directory):
    """Shared by UI, scheduled jobs and in-flight publishers. Unknown states stay read-only."""
    if os.path.lexists(directory / "drive-upgrade-paused.json"):
        return True
    state = drive_migration_state(directory)
    return state is not None and (
        state.get("state") not in ("ready_to_initialize_empty", "completed")
        or state.get("business_writes_allowed") is not True
    )


def sync(path):
    fd = os.open(path, os.O_DIRECTORY | os.O_NOFOLLOW | os.O_RDONLY)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


def write(path, value):
    private_dir(path.parent)
    if os.path.lexists(path):
        read(path, 1024 * 1024)
    with tempfile.NamedTemporaryFile(dir=path.parent, delete=False) as out:
        tmp = Path(out.name)
        try:
            out.write(value)
            out.flush()
            os.fsync(out.fileno())
            os.replace(tmp, path)
            sync(path.parent)
        finally:
            tmp.unlink(missing_ok=True)


@contextmanager
def exclusive(path, *, create=False):
    flags = os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK
    with os.fdopen(os.open(path, flags | (os.O_CREAT if create else 0), 0o600), "rb") as handle:
        info = os.fstat(handle.fileno())
        check(
            stat.S_ISREG(info.st_mode) and info.st_uid == os.getuid() and info.st_nlink == 1,
            "unsafe",
        )
        try:
            fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            raise Refused("busy") from None
        yield


def admin_token(directory):
    rows = [
        s
        for s in read(directory / "web.env", 8192).decode().splitlines()
        if s.strip() and not s.lstrip().startswith("#")
    ]
    check(
        len(rows) == 1 and re.fullmatch(r"WEB_ADMIN_TOKEN=[A-Za-z0-9._~+/-]{32,512}=*", rows[0]),
        "admin",
    )
    return rows[0].partition("=")[2]


def plain_output(environ=None):
    env = os.environ if environ is None else environ
    if env.get("FERTILE_PLAIN_TERMINAL") == "1" or env.get("TERM") in ("dumb", "linux"):
        return True
    for key in ("LC_ALL", "LC_CTYPE", "LANG"):
        if env.get(key):
            return not re.search(r"utf-?8", env[key], re.IGNORECASE)
    return False


def initialize(directory, action, terminal):
    """Called by the local service user only. Never print a stored token."""
    marker = directory / "host-setup.enabled"
    if action in ("disable", "rotate"):
        session = private_dir(directory.parent / "strategy-session")
        (session / "signals.enabled").unlink(missing_ok=True)
        if action == "disable":
            (session / "ib.enabled").unlink(missing_ok=True)
        sync(session)
    if action == "disable":
        marker.unlink(missing_ok=True)
        sync(directory)
        return
    check(action in ("initialize", "rotate", "production"))
    path = directory / "web.env"
    if action == "rotate" or not os.path.lexists(path):
        check(action == "production" or terminal.isatty(), "tty")
        token = secrets.token_urlsafe(36)
        write(path, f"WEB_ADMIN_TOKEN={token}\n".encode())
        if terminal.isatty():
            plain = plain_output()
            print(
                "Security tip: cloud web consoles may block text selection and garble non-ASCII "
                "output. Connect over SSH from macOS Terminal or Windows Terminal to copy and "
                "save this key safely; avoid screenshots, online OCR and terminal logs."
                if plain
                else "安全提示：云主机网页控制台可能无法选中复制密钥，中文提示也可能乱码；请使用 "
                "macOS 终端或 Windows Terminal 通过 SSH 安全复制并保存密钥，避免截图、在线 OCR 和日志泄露。",
                file=terminal,
                flush=True,
            )
            if action == "rotate":
                print(
                    "Rotation impact: rotating the admin key stops current host-setup sessions "
                    "and child processes, restarts Web, invalidates previous login sessions, "
                    "and clears the signal auto-start selection."
                    if plain
                    else "轮换影响：轮换管理密钥会停用当前配置会话及其子进程、重启 Web 服务、"
                    "使旧会话失效并清除信号自启选择。",
                    file=terminal,
                    flush=True,
                )
            print(
                f"Save this admin key now (shown once)  {token}"
                if plain
                else f"请保存管理员密钥（仅本次显示）  {token}",
                file=terminal,
                flush=True,
            )
    admin_token(directory)
    if action == "production":
        private_dir(directory.parent / "run/production")
        write(directory / "production.enabled", b"production-v1\n")
    if not marker.exists() or read(marker) != b"primary-v1\n":
        write(marker, b"primary-v1\n")


def ibkr_values(values):
    fields(values, "mode", "account", "username", "password")
    mode = values["mode"]
    check(mode in ("paper", "live"), "account")
    for value in values.values():
        check(type(value) is str and 0 < len(value) <= 512 and value.isprintable(), "account")
    check(
        re.fullmatch(r"DU[A-Za-z0-9]+" if mode == "paper" else r"U[0-9]+", values["account"]),
        "account",
    )
    return (
        (
            "IB_ACCOUNT_MODE={mode}\nIB_ALLOWED_ACCOUNT={account}\n"
            "IBKR_USERNAME={username}\nIBKR_PASSWORD={password}\n"
        )
        .format(**values)
        .encode()
    )


def theta_value(key):
    check(isinstance(key, str) and re.fullmatch(r"[A-Za-z0-9._~+/=-]{8,2048}", key), "theta")
    return f"THETADATA_API_KEY={key}\n".encode()


def databento_value(key):
    check(isinstance(key, str) and re.fullmatch(r"[A-Za-z0-9._~+/=-]{8,256}", key), "databento")
    return key.encode("ascii")


class Config:
    def __init__(self, root):
        self.root = root
        self.directory = private_dir(root / "secrets")
        self.ib = self.directory / "ibkr.env"
        self.market_selection = self.directory / "ibkr-market-channel"
        self.theta = private_dir(self.directory / "thetadata") / ".env"
        self.databento = self.directory / "databento-key"
        self.smtp = self.directory / "web-smtp.json"
        self.production = self.directory / "production.json"
        self.market_paths = {
            "databento": self.databento,
            "ibkr": self.ib,
            "theta": self.theta,
            "production": self.production,
        }
        self.paths = {**self.market_paths, "smtp": self.smtp}
        self.execution_files: tuple[Path, ...] = ()
        self.journal = self.directory / ".setup-rollback"

    @property
    def market_channel(self):
        if not os.path.lexists(self.market_selection):
            return None
        channel = read(self.market_selection, 16).decode().strip()
        check(channel in CHANNEL_SECRETS, "account")
        return channel

    @property
    def market_ib(self):
        channel = self.market_channel
        return self.directory / CHANNEL_SECRETS[channel] if channel else self.ib

    def available(self):
        return {key: os.path.lexists(path) for key, path in self.paths.items()}

    def export(self, *, replacements=None):
        values = dict(replacements or {})
        if "ibkr" not in values and os.path.lexists(self.ib):
            read(self.ib, 8192)
            cfg = load_ibkr(self.root)
            values["ibkr"] = dict(
                mode=cfg.mode,
                account=cfg.allowed_account,
                username=cfg.values["IBKR_USERNAME"],
                password=cfg.values["IBKR_PASSWORD"],
            )
        if "theta" not in values and os.path.lexists(self.theta):
            raw = read(self.theta, 4096)
            key = raw.decode().removeprefix("THETADATA_API_KEY=").rstrip("\n")
            check(theta_value(key) == raw, "theta")
            values["theta"] = key
        if "databento" not in values and os.path.lexists(self.databento):
            values["databento"] = read(self.databento, 4096).decode()
        if "smtp" not in values and os.path.lexists(self.smtp):
            values["smtp"] = decode(read(self.smtp, 8192))
        if "production" not in values and self.production.exists():
            from production_policy import persisted

            values["production"] = persisted(decode(read(self.production)))
        self.validate(values)
        return values

    def validate(self, values):
        check(type(values) is dict and values and values.keys() <= self.paths.keys(), "snapshot")
        from production_policy import validate
        from host_smtp import serialize as smtp_value

        serializers = dict(
            databento=databento_value,
            ibkr=ibkr_values,
            theta=theta_value,
            production=validate,
            smtp=smtp_value,
        )
        from host_drive import snapshot_payload

        result = {k: serializers[k](v) for k, v in values.items()}
        check(all(len(raw) <= 65536 for raw in result.values()), "snapshot_size")
        snapshot_payload(values)
        return result

    def recover(self):
        if not os.path.lexists(self.journal):
            return
        before = decode(read(self.journal, 256 * 1024))
        check(before.keys() <= self.paths.keys(), "unsafe")
        for key, old in before.items():
            path = self.paths[key]
            if old is None:
                path.unlink(missing_ok=True)
                sync(path.parent)
            else:
                write(path, old.encode())
        self.journal.unlink()
        sync(self.directory)

    def save(self, values):
        # Caller holds the deployment and Gateway locks. Validate the entire
        # snapshot, including any old destination, before changing either file.
        changes = self.validate(values)
        self.export(replacements=values)
        check(not os.path.lexists(self.journal), "busy")
        previous = {}
        for key in changes:
            path = self.paths[key]
            previous[key] = read(path).decode() if os.path.lexists(path) else None
        write(self.journal, json.dumps(previous, ensure_ascii=False).encode())
        try:
            for key, raw in changes.items():
                write(self.paths[key], raw)
            if "ibkr" in changes:
                load_ibkr(self.root, read=False)
            self.journal.unlink()
            sync(self.directory)
        except Exception:
            self.recover()
            raise

    def revision(self):
        """No secret-derived hash in responses. Detect stale tabs and external edits."""
        versions = []
        for path in [
            *self.paths.values(),
            self.market_selection,
            *self.execution_files,
            self.directory / "web-smtp-primary.env",
            self.directory / "contract-archive.json",
            self.directory / "universe-policy.json",
            self.directory / "universe-rclone.conf",
            *(self.directory / name for name in CHANNEL_SECRETS.values()),
            self.directory / "research-dispatcher.json",
            self.directory / "research-dispatcher-rclone.conf",
            self.directory / "research-dispatcher-policy.json",
            self.root / "data/research-dispatcher/paused",
            self.root / "data/research-dispatcher/console-enabled",
            self.directory / "setup-rclone.conf",
            self.directory / "migration-state.json",
            self.directory / "plain-migration-config.json",
            self.directory / "databento-key",
            self.directory / "paper-strategies.conf",
            self.root / "config/runtime.env",
            self.root / "strategy-session/selection.json",
            self.root / "strategy-session/ib.enabled",
        ]:
            try:
                meta = path.lstat()
            except FileNotFoundError:
                versions.append(None)
            else:
                versions.append((meta.st_ino, meta.st_ctime_ns))
        return hashlib.sha256(json.dumps(versions).encode()).hexdigest()
