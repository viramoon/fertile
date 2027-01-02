"""Supervise Finance's existing execution commands. Never create a broker session here."""

from contextlib import suppress
from hashlib import sha256
import json
import os
from pathlib import Path
import re
import select
import signal
import subprocess
import time
from typing import Any

from host_config import Refused, check, decode, fields, private_dir, read, sync, write
from ibkr_config import PORTS
from production_references import cash_candidate
from runtime_root import (
    isolated_lab,
    read_settings,
    restored_strategy_data,
)


COMMAND = {"paper": "finance-execute", "live": "finance-execute-live"}


def encode(value):
    return (
        json.dumps(
            value, ensure_ascii=False, sort_keys=True, separators=(",", ":"), allow_nan=False
        )
        + "\n"
    ).encode()


def generation(path):
    info = path.lstat()
    return info.st_dev, info.st_ino, info.st_ctime_ns


def snapshot(path, limit):
    version = generation(path)
    raw = read(path, limit)
    check(version == generation(path), "changed")
    return raw, version


def contracts(value):
    check(
        type(value) is dict
        and 1 <= len(value) <= 512
        and all(
            type(symbol) is str
            and re.fullmatch(r"[A-Z][A-Z0-9-]{0,15}\.(XNYS|XNAS|ARCX|ARCA|NASDAQ|NYSE)", symbol)
            and cash_candidate(symbol.rpartition(".")[0])
            and type(contract) is int
            and 0 < contract < 2**31 - 1
            for symbol, contract in value.items()
        )
        and len(set(value.values())) == len(value),
        "route",
    )
    return value


class AccountWorkers:
    """One reader per channel. Only a fresh, explicit grant can replace it with a writer."""

    def __init__(self, strategy, ledger: Path, *, enabled: bool, requested: bool):
        self.s = strategy
        self.ledger = ledger
        self.routes = {ch: ledger.parent / f"routes-{ch}.json" for ch in PORTS}
        self.enabled = enabled
        self.lab = Path(strategy.settings.get("FERTILE_LAB_ROOT", ""))
        self.grant = self.lab / "execution-grant.json"
        self.requested = (
            enabled
            and requested
            and bool(strategy.settings.keys() & {"FERTILE_LAB_ROOT", "WEB_STRATEGY_LAB_PYTHON"})
        )
        self.booted = False
        self.children: dict[str, subprocess.Popen] = {}
        self.executing: set[str] = set()
        self.failures: dict[str, str] = {}
        self.retry: dict[str, float] = {}
        self.reason = ""

    def _runtime(self):
        check(self.enabled, "accounts_disabled")
        module = self.s.release / "finance/python/fertile_finance/runtime/account_execution.py"
        check(module.is_file() and not module.is_symlink(), "worker_version")
        current = self.s.root / "current"
        check(current.resolve() == self.s.release, "changed")
        check(self.s.settings == read_settings(self.s.root / "config/runtime.env"), "changed")
        check(
            not restored_strategy_data(self.s.root, self.s.settings)
            and not (self.s.root / "run/restore-journal.json").exists(),
            "changed",
        )
        lab = self.lab
        python = Path(self.s.settings.get("WEB_STRATEGY_LAB_PYTHON", ""))
        check(
            isolated_lab(self.s.root, self.ledger.parent.parent, lab)
            and lab.is_dir()
            and python.is_absolute()
            and python.is_file()
            and os.access(python, os.X_OK)
            and not python.is_relative_to(lab)
            and not python.resolve().is_relative_to(lab),
            "lab",
        )
        private_dir(lab)
        check(
            not lab.is_relative_to(self.ledger.parent)
            and not self.ledger.parent.is_relative_to(lab),
            "lab",
        )
        check(self.booted, "busy")

    def _quote(self):
        try:
            raw, version = snapshot(self.grant, 1048576)
            cfg = decode(raw)
            fields(cfg, "directory", "license", "version", "schema", "non_display_execution")
            check(
                cfg["non_display_execution"] is True
                and cfg["schema"] == "mbp-1"
                and re.fullmatch(r"[a-z0-9][a-z0-9_.-]{0,63}", cfg["license"])
                and re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_.@-]{0,159}", cfg["version"])
            )
            folder = Path(cfg["directory"])
            check(folder.is_absolute() and folder.is_dir() and folder.resolve() == folder)
            return sha256(raw).hexdigest(), version
        except (OSError, TypeError, ValueError, RecursionError):
            raise Refused("quote_grant") from None

    def save(self, channel, target, raw):
        self._runtime()
        check(isinstance(raw, str) and 0 < len(raw.encode()) <= 65536, "route")
        try:
            approved = contracts(decode(raw))
        except (ValueError, RecursionError):
            raise Refused("route") from None
        return self.save_derived(channel, target, approved, check_runtime=False)

    def save_derived(
        self,
        channel: str,
        target: str,
        raw_contracts: dict[str, int],
        *,
        check_runtime: bool = False,
    ) -> str:
        """Persist validated strategy-derived tradable targets into account-routes.v1."""
        if check_runtime:
            self._runtime()
        try:
            approved = contracts(raw_contracts)
        except (ValueError, RecursionError):
            raise Refused("route") from None
        digest, _ = self._quote()
        payload = encode(
            dict(
                schema="account-routes.v1",
                channel=channel,
                account_id=target,
                contracts=approved,
                quote_sha256=digest,
            )
        )
        path = self.routes[channel]
        if not path.exists() or read(path, 65536) != payload:
            write(path, payload)
        return sha256(payload).hexdigest()

    def remove(self, channel):
        path = self.routes[channel]
        read(path)
        path.unlink()
        sync(path.parent)

    def route(self, channel):
        try:
            raw, version = snapshot(self.routes[channel], 65536)
            obj = decode(raw)
            fields(obj, "schema", "channel", "account_id", "contracts", "quote_sha256")
            check(
                obj["schema"] == "account-routes.v1"
                and obj["channel"] == channel
                and type(obj["account_id"]) is str
                and re.fullmatch(r"[a-z][a-z0-9_-]{0,30}", obj["account_id"])
                and not re.search(r"(?:^|[^a-z])d?u[0-9]{4,}(?![a-z])", obj["account_id"])
                and type(obj["quote_sha256"]) is str
                and re.fullmatch(r"[0-9a-f]{64}", obj["quote_sha256"])
                and contracts(obj["contracts"])
            )
            return obj, sha256(raw).hexdigest(), version
        except (OSError, ValueError, RecursionError):
            raise Refused("route") from None

    def pin(self, channel, target):
        self._runtime()
        check(self.s.sdk.is_file(), "sdk")
        cfg, digest, version = self.route(channel)
        check(cfg["account_id"] == target, "route")
        quote, quote_version = self._quote()
        check(quote == cfg["quote_sha256"], "quote_grant")
        info = self.ledger.lstat()
        return (
            digest,
            version,
            quote_version,
            generation(self.s.sdk),
            generation(self.s.config.directory / "web.env"),
            generation(self.s.config.directory / "host-setup.enabled"),
            info.st_dev,
            info.st_ino,
        )

    def stop(self, channel):
        child = self.children.get(channel)
        if child is None:
            return
        # EOF revokes authority even if the host is killed before cleanup finishes.
        self.revoke(channel)
        try:
            if channel not in self.executing and child.poll() is None:
                with suppress(ProcessLookupError):
                    os.killpg(child.pid, signal.SIGTERM)
            child.wait(timeout=15 if channel in self.executing else 3)
        except subprocess.TimeoutExpired:
            with suppress(ProcessLookupError):
                os.killpg(child.pid, signal.SIGKILL)
            child.wait(timeout=3)
        if child.stdout:
            child.stdout.close()
        del self.children[channel]
        self.executing.discard(channel)

    def revoke(self, channel):
        child = self.children.get(channel)
        if child and child.stdin:
            with suppress(BrokenPipeError):
                child.stdin.close()

    def close(self):
        self.booted = False
        for channel in PORTS:
            self.revoke(channel)
        for channel in PORTS:
            self.stop(channel)
        self.retry.clear()
        self.failures.clear()

    def _start(self, channel, envelope: bytes | None = None):
        check(channel not in self.children, "busy")
        execute = envelope is not None
        env = dict(
            self.s.env,
            FERTILE_DATA_ROOT=str(self.ledger.parent.parent),
            FERTILE_ENABLE_ACCOUNTS="1",
            FERTILE_LAB_ROOT=str(self.lab),
        )
        if execute:
            env["FINANCE_EXECUTION_PYTHON"] = str(self.s.sdk)
        child = subprocess.Popen(
            [self.s.bin / COMMAND[channel], "--subaccounts", "--execute" if execute else "--watch"],
            env=env,
            cwd=self.s.release / "finance",
            start_new_session=True,
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE if execute else subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        )
        self.children[channel] = child
        if envelope is not None:
            self.executing.add(channel)
            assert child.stdin and child.stdout
            child.stdin.write(envelope)
            child.stdin.flush()
            check(
                select.select([child.stdout], [], [], 15)[0]
                and os.read(child.stdout.fileno(), 7) == b"ready\n"
                and child.poll() is None,
                "worker_start",
            )
            self.failures.pop(channel, None)

    def execute(self, channel, target, identity, account, pin, grant):
        self.stop(channel)
        check(pin == self.pin(channel, target), "changed")
        envelope = encode(
            dict(
                schema="account-worker.v1",
                channel=channel,
                account_id=target,
                account=account,
                issued_ns=int(grant["issuedNs"]) if grant else time.time_ns(),
                target_sha256=sha256(encode(identity)).hexdigest(),
                route_sha256=pin[0],
                live_grant=grant,
            )
        )
        check(len(envelope) <= 4096, "target")
        try:
            self._start(channel, envelope)
        except (OSError, ValueError):
            self.stop(channel)
            self.failures[channel] = "worker_start"
            raise Refused("worker_start") from None

    def running(self, channel):
        return channel in self.children and self.children[channel].poll() is None

    def watch(self):
        if not self.requested or not self.booted:
            return
        try:
            self._runtime()
            check(self.ledger.is_file() and not self.ledger.is_symlink(), "target")
        except (ValueError, OSError) as exc:
            self.reason = str(exc) if isinstance(exc, Refused) else "lab"
            for channel in PORTS:
                self.stop(channel)
            return
        self.reason = ""
        for channel in PORTS:
            if self.running(channel) or channel in self.executing:
                continue
            if channel in self.children:
                self.stop(channel)
                self.retry[channel] = time.monotonic() + 10
            if time.monotonic() < self.retry.get(channel, 0):
                continue
            try:
                self._start(channel)
                self.retry.pop(channel, None)
            except OSError:
                self.retry[channel] = time.monotonic() + 10

    def status(self, channel) -> dict[str, Any]:
        if not self.requested or not self.booted:
            return {"mode": "off"}
        route = None
        reason = self.reason
        if not reason:
            try:
                cfg, _, _ = self.route(channel)
                route = {"accountId": cfg["account_id"], "contracts": cfg["contracts"]}
                check(self._quote()[0] == cfg["quote_sha256"], "quote_grant")
            except Refused as exc:
                reason = str(exc)
        mode = "stopped"
        if self.running(channel):
            mode = "execute" if channel in self.executing else "watch"
        elif channel in self.retry:
            reason = "worker_start"
        return {"mode": mode, "reason": self.failures.get(channel, reason), "route": route}
