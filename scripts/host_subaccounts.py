"""Dual-channel Paper (4002/4003) and Live (4001/4004) IBKR profiles and multi-sub-account supervision.

Preserves 100% of existing single-account strategy behavior while allowing independent
Paper and Live channel profiles with distinct IBKR logins, separate SQLite sub-account
ledgers, default-OFF Live execution requiring temporary local authorization, and guaranteed
disarm on boot/restart.
"""

from contextlib import closing
from importlib import import_module
import os
from pathlib import Path
import re
import sqlite3
import time
from typing import Any

from host_config import Refused, check, fields, private_dir, read, write
from ibkr_config import CHANNEL_SECRETS, DEDICATED_PORTS, PORTS, GatewayError, load_dual_channels


class DualChannelSubAccountSupervisor:
    """Supervises independent Paper and Live channel profiles and SubAccountCoordinator ledgers."""

    def __init__(self, strategy) -> None:
        self.s = strategy
        self.root: Path = strategy.root
        self.secrets: Path = strategy.config.directory
        self.permits: dict[str, float | None] = {"paper": None, "live": None}
        self.live_grant_deadline: float | None = None
        self.armed_channels: dict[str, bool] = {"paper": False, "live": False}

    def _subaccounts_dir(self) -> Path:
        data_root = self.s.data if self.s.source == "ib" else (self.root / "data")
        data_root.mkdir(parents=True, mode=0o700, exist_ok=True)
        return private_dir(data_root / "private-subaccounts")

    def ledger_path(self, channel: str) -> Path:
        check(channel in ("paper", "live"), "account")
        return self._subaccounts_dir() / f"{channel}-subaccounts.sqlite3"

    def _finance_coordinator_module(self):
        py_dir = str(self.s.release / "finance/python")
        import sys

        if py_dir not in sys.path:
            sys.path.insert(0, py_dir)
        return import_module("fertile_finance.runtime.subaccount_coordinator")

    def open_coordinator(self, channel: str, *, reset_execution_on_startup: bool = False):
        mod = self._finance_coordinator_module()
        return mod.SubAccountCoordinator(
            self.ledger_path(channel),
            reset_execution_on_startup=reset_execution_on_startup,
        )

    @staticmethod
    def _reset_sqlite_execution_flags(db_file: Path) -> None:
        with closing(sqlite3.connect(db_file, timeout=5)) as db, db:
            for table in ("entity_accounts", "virtual_sub_accounts"):
                if db.execute(
                    "SELECT 1 FROM sqlite_master WHERE type='table' AND name=?",
                    (table,),
                ).fetchone():
                    db.execute(
                        f"UPDATE {table} SET execution_enabled=0 WHERE execution_enabled!=0"
                    )
            if db.execute(
                "SELECT 1 FROM sqlite_master WHERE type='table' AND name='subaccount_strategy_bindings'"
            ).fetchone():
                db.execute(
                    "UPDATE subaccount_strategy_bindings "
                    "SET execution_mode = CASE WHEN strategy_id IS NOT NULL THEN 'signal_only' ELSE 'disabled' END "
                    "WHERE execution_mode = 'execution_enabled'"
                )
            if db.execute(
                "SELECT 1 FROM sqlite_master WHERE type='table' AND name='entity_live_grants'"
            ).fetchone():
                db.execute("UPDATE entity_live_grants SET revoked=1 WHERE revoked=0")

    def on_boot_reset(self) -> None:
        """Reset ephemeral permits and any persisted execution_enabled flags on boot/restart."""
        self.permits = {"paper": None, "live": None}
        self.live_grant_deadline = None
        self.armed_channels = {"paper": False, "live": False}
        for channel in ("paper", "live"):
            db_file = self.ledger_path(channel)
            if not db_file.is_file():
                continue
            try:
                with self.open_coordinator(channel, reset_execution_on_startup=True):
                    pass
            except Exception:
                self._reset_sqlite_execution_flags(db_file)

    def save_channel_profile(self, channel: str, value: dict[str, Any]) -> None:
        """Save Paper (4002/4003) or Live (4001/4004) channel credentials, enforcing distinct logins."""
        check(channel in ("paper", "live") and isinstance(value, dict), "account")
        fields(value, "mode", "account", "username", "password")
        check(value["mode"] == channel, "account")
        account = value["account"]
        username = value["username"]
        password = value["password"]
        check(
            isinstance(account, str)
            and isinstance(username, str)
            and isinstance(password, str)
            and bool(username.strip())
            and bool(password)
            and "\n" not in username
            and "\r" not in username
            and "\x00" not in username
            and "\n" not in password
            and "\r" not in password
            and "\x00" not in password,
            "account",
        )
        pattern = r"U[0-9]+" if channel == "live" else r"DU[A-Za-z0-9]+"
        check(bool(re.fullmatch(pattern, account)), "account")

        # Enforce distinct IBKR username and distinct account against the sibling channel!
        other = "live" if channel == "paper" else "paper"
        other_path = self.secrets / CHANNEL_SECRETS[other]
        if os.path.lexists(other_path):
            other_lines = dict(
                line.split("=", 1)
                for line in read(other_path, 8192).decode().splitlines()
                if "=" in line and not line.startswith("#")
            )
            check(
                other_lines.get("IBKR_USERNAME", "").strip().lower() != username.strip().lower(),
                "duplicate_channel_login",
            )
            check(other_lines.get("IB_ALLOWED_ACCOUNT") != account, "account")

        self.disarm_channel(channel)
        payload = (
            f"IB_ACCOUNT_MODE={channel}\n"
            f"IB_ALLOWED_ACCOUNT={account}\n"
            f"IBKR_USERNAME={username}\n"
            f"IBKR_PASSWORD={password}\n"
        ).encode("utf-8")
        write(self.secrets / CHANNEL_SECRETS[channel], payload)
        # Re-verify both channel files together via ibkr_config.load_dual_channels.
        try:
            load_dual_channels(self.root, read=True)
        except GatewayError as err:
            raise Refused(str(err)) from None

    def record_channel_probe(self, channel: str) -> None:
        check(channel in ("paper", "live"), "account")
        try:
            dual = load_dual_channels(self.root, read=False)
        except GatewayError as err:
            raise Refused(str(err)) from None
        check(channel in dual and bool(dual[channel].allowed_account), "account")
        self.permits[channel] = time.monotonic() + 90.0

    def arm_channel(
        self,
        channel: str,
        *,
        account: str,
        confirm: str,
        duration_seconds: int = 3600,
    ) -> dict[str, Any]:
        """Arm Paper or temporary Live channel execution after preflight probe and confirmation."""
        check(channel in ("paper", "live"), "account")
        check(confirm == channel.upper(), "confirm")
        check(1 <= int(duration_seconds) <= 8 * 3600, "policy")
        permit = self.permits.get(channel)
        check(permit is not None and time.monotonic() < permit, "probe")
        try:
            dual = load_dual_channels(self.root, read=False)
        except GatewayError as err:
            raise Refused(str(err)) from None
        check(channel in dual and dual[channel].allowed_account == account, "account")
        self.permits[channel] = None
        self.armed_channels[channel] = True
        if channel == "live":
            self.live_grant_deadline = time.monotonic() + float(duration_seconds)
        return {
            "armed": True,
            "channel": channel,
            "execution_port": DEDICATED_PORTS[channel],
            "market_readonly_port": PORTS[channel],
        }

    def disarm_channel(self, channel: str) -> None:
        check(channel in ("paper", "live"), "account")
        self.permits[channel] = None
        self.armed_channels[channel] = False
        if channel == "live":
            self.live_grant_deadline = None
        db_file = self.ledger_path(channel)
        if db_file.is_file():
            with closing(sqlite3.connect(db_file, timeout=5)) as db, db:
                for table in ("entity_accounts", "virtual_sub_accounts"):
                    exists = db.execute(
                        "SELECT 1 FROM sqlite_master WHERE type='table' AND name=?",
                        (table,),
                    ).fetchone()
                    if exists:
                        db.execute(
                            f"UPDATE {table} SET execution_mode='signal_only' "
                            "WHERE execution_mode='execution_enabled'"
                        )

    def poll(self) -> None:
        if self.live_grant_deadline is not None and time.monotonic() >= self.live_grant_deadline:
            self.disarm_channel("live")

    def summary(self) -> dict[str, Any]:
        self.poll()
        configured: dict[str, dict[str, Any]] = {}
        try:
            dual = load_dual_channels(self.root, read=False)
        except GatewayError:
            dual = {}
        for ch in ("paper", "live"):
            cfg = dual.get(ch)
            db_file = self.ledger_path(ch)
            sub_count = 0
            quarantined = 0
            if db_file.is_file():
                try:
                    with closing(
                        sqlite3.connect(f"{db_file.as_uri()}?mode=ro", uri=True, timeout=1)
                    ) as db:
                        if db.execute(
                            "SELECT 1 FROM sqlite_master WHERE type='table' AND name='virtual_sub_accounts'"
                        ).fetchone():
                            (sub_count,) = db.execute(
                                "SELECT count(*) FROM virtual_sub_accounts"
                            ).fetchone()
                        if db.execute(
                            "SELECT 1 FROM sqlite_master WHERE type='table' AND name='symbol_quarantine_fences'"
                        ).fetchone():
                            (quarantined,) = db.execute(
                                "SELECT count(*) FROM symbol_quarantine_fences WHERE active=1"
                            ).fetchone()
                except sqlite3.Error:
                    pass
            live_minutes = (
                max(0, int((self.live_grant_deadline - time.monotonic()) // 60))
                if (ch == "live" and self.live_grant_deadline is not None)
                else None
            )
            configured[ch] = {
                "armed": self.armed_channels[ch],
                "configured": cfg is not None,
                "executionPort": DEDICATED_PORTS[ch],
                "liveGrantMinutes": live_minutes,
                "marketReadOnlyPort": PORTS[ch],
                "probed": bool(self.permits[ch] and time.monotonic() < self.permits[ch]),
                "quarantinedSymbols": quarantined,
                "subAccountCount": sub_count,
            }
        return configured
