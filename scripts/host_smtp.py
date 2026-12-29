"""One private SMTP candidate. Only explicit tests send, and only to its owner."""

from email.utils import formatdate
from ipaddress import ip_address
import json
import os
import re
import secrets
import socket
import subprocess
import tempfile
import threading
import time

from host_config import Refused, check, decode, fields, read, sync, write
from runtime_root import read_settings

# Only the account created by this console can be replaced or removed here.
HEADER = "# fertile managed SMTP v1\n"
PORTS = {"implicit": 465, "starttls": 587}


def domain(name):
    return (
        len(name) <= 253
        and "." in name
        and name.rsplit(".", 1)[1].isalpha()
        and all(
            re.fullmatch(r"[a-zA-Z0-9](?:[a-zA-Z0-9-]{0,61}[a-zA-Z0-9])?", label)
            for label in name.split(".")
        )
    )


def serialize(value):
    fields(value, "host", "tls", "port", "from", "to", "username", "password")
    check(
        all(
            type(v) is str and v.isascii() and v.isprintable()
            for k, v in value.items()
            if k != "port"
        ),
        "smtp",
    )
    check(
        domain(value["host"])
        and value["host"].lower().rsplit(".", 1)[1] not in ("localhost", "local", "internal"),
        "smtp",
    )
    check(type(value["port"]) is int and PORTS.get(value["tls"]) == value["port"], "smtp")
    for address in (value["from"], value["to"]):
        local, _, name = address.partition("@")
        check(
            len(address) <= 254
            and len(local) <= 64
            and domain(name)
            and all(
                re.fullmatch(r"[A-Za-z0-9!#$%&'*+/=?^_`{|}~-]+", part) for part in local.split(".")
            ),
            "smtp",
        )
    check(0 < len(value["username"]) <= 512 and ":" not in value["username"], "smtp")
    check(0 < len(value["password"]) <= 2048, "smtp")
    return json.dumps(value, sort_keys=True).encode()


def credentials(account):
    return json.dumps({k: account[k] for k in ("username", "password")}).encode()


def notifier_env(account, path):
    lines = "".join(
        f"WEB_SMTP_{k.upper()}={account[k]}\n" for k in ("host", "port", "tls", "from", "to")
    )
    check(str(path).isprintable(), "unsafe")
    return (HEADER + lines + f"WEB_SMTP_CREDENTIAL_FILE={path}\n").encode()


def send_test(account):
    """Use the same TLS transport as web-notifier. No user-provided message or URL."""
    host, port = account["host"], account["port"]
    addresses = []
    for record in socket.getaddrinfo(host, port, type=socket.SOCK_STREAM):
        ip = ip_address(record[4][0])
        if not ip.is_global or ip.is_multicast:
            return "unreachable"
        addresses.append(f"[{ip}]" if ip.version == 6 else str(ip))
    if not addresses:
        return "unreachable"
    scheme = "smtps" if account["tls"] == "implicit" else "smtp"
    sender, recipient = account["from"], account["to"]
    message = (
        f"From: <{sender}>\r\nTo: <{recipient}>\r\nDate: {formatdate(usegmt=True)}\r\n"
        f"Message-ID: <{secrets.token_hex(16)}@web-notifier.invalid>\r\n"
        "Subject: Fertile SMTP test\r\n\r\nThis is a test of your Fertile email settings.\r\n"
    )
    options = {
        "url": f"{scheme}://{host}:{port}",
        "resolve": f"{host}:{port}:{','.join(addresses)}",
        "user": account["username"] + ":" + account["password"],
        "mail-from": sender,
        "mail-rcpt": recipient,
    }
    # Printable ASCII only. JSON quoting escapes both backslashes and quotes for curl.
    config = "".join(f"{key} = {json.dumps(value)}\n" for key, value in options.items())
    with tempfile.TemporaryFile() as mail:
        mail.write(message.encode())
        mail.seek(0)
        result = subprocess.run(
            [
                "/usr/bin/curl",
                "--disable",
                "--config",
                "-",
                "--silent",
                "--globoff",
                "--proto",
                "=smtp,smtps",
                "--ssl-reqd",
                "--tlsv1.2",
                "--max-time",
                "12",
                "--upload-file",
                f"/proc/self/fd/{mail.fileno()}",
                "--output",
                "/dev/null",
                "--write-out",
                "%{response_code}",
            ],
            env={},
            input=config.encode(),
            pass_fds=(mail.fileno(),),
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
            timeout=15,
        )
    if result.returncode == 0 and result.stdout == b"250":
        return "accepted"
    if result.returncode == 67:
        return "login_failed"
    if result.returncode in (35, 60, 64):
        return "tls_failed"
    if result.returncode in (6, 7):
        return "unreachable"
    return "unconfirmed"


class MailSetup:
    def __init__(self, config):
        self.config = config
        self.env = config.directory / "web-smtp-primary.env"
        self.worker = None
        self.tested = None
        self.result = "untested"
        self.next_test = 0.0

    def account(self):
        value = decode(read(self.config.smtp, 8192))
        serialize(value)
        return value

    def version(self):
        info = self.config.smtp.lstat()
        return info.st_ino, info.st_ctime_ns

    def active_file(self):
        if not os.path.lexists(self.env):
            return None
        raw = read(self.env).decode()
        prefix = f"WEB_SMTP_CREDENTIAL_FILE={self.config.directory}/"
        lines = raw.splitlines()
        check(
            raw.startswith(HEADER) and len(lines) == 7 and lines[-1].startswith(prefix),
            "smtp_manual",
        )
        name = lines[-1].removeprefix(prefix)
        check(re.fullmatch(r"web-smtp-[a-f0-9]{32}\.json", name), "smtp_manual")
        return self.config.directory / name

    def busy(self):
        return self.worker is not None and self.worker.is_alive()

    def status(self):
        try:
            active = self.active_file()
            saved = os.path.lexists(self.config.smtp)
            current = False
            if saved:
                account = self.account()
                current = bool(
                    active
                    and read(self.env) == notifier_env(account, active)
                    and read(active) == credentials(account)
                )
            test = self.result if saved and self.tested == self.version() else "untested"
            return dict(current=current, test=test, cooling=time.monotonic() < self.next_test)
        except (ValueError, OSError):
            return dict(current=False, test="unavailable")

    def run(self, account):
        try:
            self.result = send_test(account)
        except socket.gaierror:
            self.result = "unreachable"
        except Exception:
            self.result = "unconfirmed"

    def apply(self, args):
        check(not self.busy(), "busy")
        op = args.get("operation")
        if op == "save":
            fields(args, "operation", "account")
            self.active_file()
            self.config.save({"smtp": args["account"]})
            return
        fields(args, "operation")
        if op == "test":
            check(time.monotonic() >= self.next_test, "smtp_wait")
            version = self.version()
            account = self.account()
            check(version == self.version(), "changed")
            self.next_test = time.monotonic() + 60
            self.tested = version
            self.result = "testing"
            self.worker = threading.Thread(target=self.run, args=(account,), daemon=True)
            self.worker.start()
            return
        check(op == "apply")
        old = self.active_file()
        check(self.result == "accepted" and self.tested == self.version(), "smtp_test")
        account = self.account()
        check(self.tested == self.version(), "changed")
        path = self.config.directory / f"web-smtp-{secrets.token_hex(16)}.json"
        settings = notifier_env(account, path)
        # Publish last. A reader sees an intact credential reference or fails closed.
        try:
            write(path, credentials(account))
            write(self.env, settings)
        except OSError:
            # Directory sync can fail after rename. Keep a referenced credential.
            if self.active_file() != path:
                path.unlink(missing_ok=True)
            raise
        if old:
            old.unlink(missing_ok=True)
            sync(self.config.directory)

    def remove(self):
        check(not self.busy(), "busy")
        active = self.active_file()
        if active:
            runtime = read_settings(self.config.root / "config/runtime.env")
            check(runtime.get("FERTILE_ENABLE_WEB_NOTIFIER", "0") == "0", "smtp_stop")
            self.env.unlink()
            sync(self.config.directory)
            active.unlink(missing_ok=True)
        self.config.smtp.unlink(missing_ok=True)
        sync(self.config.directory)
