"""Local Paper and Live permits and the Finance API's durable sub-account fences."""

from contextlib import closing
from importlib import import_module
import os
from pathlib import Path
import sqlite3
import stat
import sys
import time
from typing import Any

from host_config import Refused, check, ibkr_values, private_dir, write
from ibkr_config import (
    CHANNEL_SECRETS,
    DEDICATED_PORTS,
    PORTS,
    GatewayError,
    load_dual_channels,
    load_ibkr,
)


class DualChannelSubAccountSupervisor:
    """The host permit never enables an entity, binds a strategy or submits an order."""

    def __init__(self, strategy) -> None:
        self.s = strategy
        self.root: Path = strategy.root
        self.secrets: Path = strategy.config.directory
        # The API uses the configured data root, even with a strategy-only IB feed.
        self.data: Path = strategy.base[1]
        self.simulated = strategy.base[0] == "replay"
        self.path = self.data / "private-subaccounts/subaccounts.sqlite3"
        self.coordinator: Any = None
        self.permits: dict[str, float] = {}
        self.versions: dict[str, tuple[int, int, int] | None] = {}
        self.live_grant_deadline: float | None = None
        self.armed_channels = {"paper": False, "live": False}

    def ledger_path(self, channel: str) -> Path:
        check(channel in PORTS, "account")
        # Finance isolates accounts by environment and alias in this one database.
        # Separate files would silently lose Web's global stop-new-orders fence.
        private_dir(self.path.parent)
        for suffix in ("", "-wal", "-shm", "-journal"):
            path = self.path.with_name(self.path.name + suffix)
            if os.path.lexists(path):
                st = path.lstat()
                check(
                    stat.S_ISREG(st.st_mode)
                    and st.st_uid == os.getuid()
                    and st.st_nlink == 1
                    and stat.S_IMODE(st.st_mode) == 0o600,
                    "unsafe",
                )
        return self.path

    def _coordinator(self, *, startup: bool = False):
        # Even a new coordinator opened with reset=False invalidates Live grants.
        # Keep a single owner for this process instead of reopening it per request.
        if self.coordinator is None:
            py_dir = str(self.s.release / "finance/python")
            if py_dir not in sys.path:
                sys.path.insert(0, py_dir)
            mod = import_module("fertile_finance.runtime.subaccount_coordinator")
            self.coordinator = mod.SubAccountCoordinator(
                self.ledger_path("paper"), reset_execution_on_startup=startup
            )
        return self.coordinator

    def close(self) -> None:
        if self.coordinator is not None:
            self.coordinator.close()
            self.coordinator = None

    def on_boot_reset(self) -> None:
        self.permits.clear()
        self.versions.clear()
        self.live_grant_deadline = None
        self.armed_channels = {"paper": False, "live": False}
        self.close()
        if self.path.exists():
            self._coordinator(startup=True)

    def save_channel_profile(self, channel: str, value: dict[str, Any]) -> None:
        payload = ibkr_values(value)
        check(value["mode"] == channel and value["username"].strip(), "account")
        other = "live" if channel == "paper" else "paper"
        if os.path.lexists(self.secrets / CHANNEL_SECRETS[other]):
            cfg = load_ibkr(self.root, channel=other)
            check(
                cfg.values["IBKR_USERNAME"].strip().casefold()
                != value["username"].strip().casefold(),
                "duplicate_channel_login",
            )
        self.disarm_channel(channel)
        write(self.secrets / CHANNEL_SECRETS[channel], payload)

    def record_channel_probe(self, channel: str, gateway) -> None:
        check(channel in PORTS, "account")
        self.permits.pop(channel, None)
        check(not self.armed_channels[channel], "busy")
        cfg = gateway.channel_credentials(channel)
        if not self.simulated:
            gateway.probe_channel(channel)
            check(
                cfg.secret_version == gateway.channel_credentials(channel).secret_version, "changed"
            )
        self.versions[channel] = cfg.secret_version
        self.permits[channel] = time.monotonic() + 90

    def arm_channel(
        self,
        channel: str,
        *,
        account: str,
        confirm: str,
        duration_seconds: int = 3600,
    ) -> dict[str, Any]:
        check(channel in PORTS, "account")
        check(confirm == channel.upper(), "confirm")
        check(type(duration_seconds) is int and 1 <= duration_seconds <= 8 * 3600, "policy")
        check(time.monotonic() < self.permits.get(channel, 0), "probe")
        dual = load_dual_channels(self.root, read=False)
        check(channel in dual and dual[channel].allowed_account == account, "account")
        check(dual[channel].secret_version == self.versions.get(channel), "changed")
        check(not self.globally_stopped(), "stop_new_orders")
        self.permits.pop(channel)
        self.armed_channels[channel] = True
        if channel == "live":
            self.live_grant_deadline = time.monotonic() + duration_seconds
        return {
            "armed": True,
            "channel": channel,
            "simulated": self.simulated,
            "execution_port": DEDICATED_PORTS[channel],
            "market_readonly_port": PORTS[channel],
        }

    def disarm_channel(self, channel: str) -> None:
        check(channel in PORTS, "account")
        self.permits.pop(channel, None)
        self.versions.pop(channel, None)
        self.armed_channels[channel] = False
        if channel == "live":
            self.live_grant_deadline = None
        if not self.path.exists():
            return
        if channel == "live" and self.coordinator is not None:
            # Drop the coordinator's in-memory grants as well as persisted flags.
            self.coordinator.handle_broker_reconnect()
            return
        path = self.ledger_path(channel)
        # Disarm just this environment atomically, retaining cash, positions,
        # pending switches, reservations, risk limits and all three stop scopes.
        now = time.time_ns()
        targets = "SELECT account_id FROM entity_accounts WHERE environment=?"
        with closing(sqlite3.connect(path.as_uri() + "?mode=rw", uri=True, timeout=5)) as db, db:
            for table in ("entity_accounts", "virtual_sub_accounts"):
                db.execute(
                    f"UPDATE {table} SET execution_enabled=0, updated_ns=? "
                    f"WHERE execution_enabled!=0 AND account_id IN ({targets})",
                    (now, channel),
                )
            db.execute(
                "UPDATE subaccount_strategy_bindings SET execution_mode=CASE "
                "WHEN switch_state!='steady' THEN 'pausing_old_binding' "
                "WHEN strategy_id IS NULL THEN 'disabled' ELSE 'signal_only' END, updated_ns=? "
                f"WHERE execution_mode='execution_enabled' AND account_id IN ({targets})",
                (now, channel),
            )
            if channel == "live":
                db.execute(
                    "UPDATE entity_live_grants SET revoked=1, updated_ns=? WHERE revoked=0",
                    (now,),
                )

    def stop_new_orders(self, scope: str, **targets) -> dict[str, Any]:
        snapshot = self._coordinator().trigger_stop_new_orders(
            scope, operator="host_setup", reason="operator_stop", **targets
        )
        return {
            "scope": scope,
            "active": snapshot.fence.active,
            "openOrders": len(snapshot.open_orders),
            "openPositions": sum(len(positions) for positions in snapshot.open_positions.values()),
        }

    def globally_stopped(self) -> bool:
        if not self.path.exists():
            return False
        path = self.ledger_path("paper")
        with closing(sqlite3.connect(path.as_uri() + "?mode=ro", uri=True, timeout=1)) as db:
            return (
                db.execute(
                    "SELECT 1 FROM stop_new_orders_fences WHERE scope='global' AND active=1"
                ).fetchone()
                is not None
            )

    def poll(self) -> None:
        if self.live_grant_deadline is not None and time.monotonic() >= self.live_grant_deadline:
            self.disarm_channel("live")
        for ch, expires in tuple(self.permits.items()):
            if time.monotonic() >= expires:
                self.permits.pop(ch)
                self.versions.pop(ch, None)
        if not self.versions:
            return
        try:
            dual = load_dual_channels(self.root, read=False)
            if self.globally_stopped():
                dual = {}
        except (OSError, GatewayError, Refused, sqlite3.Error):
            dual = {}
        for ch, version in tuple(self.versions.items()):
            if ch not in dual or dual[ch].secret_version != version:
                self.disarm_channel(ch)

    def summary(self) -> dict[str, Any]:
        self.poll()
        try:
            dual = load_dual_channels(self.root, read=False)
        except GatewayError:
            dual = {}
        result = {}
        for ch in PORTS:
            counts = (0, 0, 0)
            if self.path.exists():
                path = self.ledger_path(ch)
                with closing(
                    sqlite3.connect(path.as_uri() + "?mode=ro", uri=True, timeout=1)
                ) as db:
                    counts = db.execute(
                        "WITH targets AS (SELECT account_id FROM entity_accounts WHERE environment=?) "
                        "SELECT (SELECT count(*) FROM virtual_sub_accounts JOIN targets USING(account_id)),"
                        "(SELECT count(*) FROM symbol_quarantine_fences JOIN targets USING(account_id) WHERE active=1),"
                        "(SELECT count(*) FROM stop_new_orders_fences WHERE active=1 AND "
                        "(scope='global' OR account_id IN (SELECT account_id FROM targets)))",
                        (ch,),
                    ).fetchone()
            result[ch] = {
                "armed": self.armed_channels[ch],
                "configured": ch in dual,
                "executionPort": DEDICATED_PORTS[ch],
                "liveGrantMinutes": (
                    max(0, int((self.live_grant_deadline - time.monotonic()) // 60))
                    if ch == "live" and self.live_grant_deadline is not None
                    else None
                ),
                "marketReadOnlyPort": PORTS[ch],
                "probed": time.monotonic() < self.permits.get(ch, 0),
                "simulated": self.simulated,
                "subAccountCount": counts[0],
                "quarantinedSymbols": counts[1],
                "activeFences": counts[2],
            }
        return result
