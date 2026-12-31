"""Local Paper and Live permits and the Finance API's durable sub-account fences."""

from contextlib import closing
import hashlib
from importlib import import_module
import os
from pathlib import Path
import secrets
import sqlite3
import stat
import sys
import time
from typing import Any

from host_account_workers import AccountWorkers
from host_onboarding import subject
from runtime_root import account_mode, account_root, managed_accounts
from host_config import Refused, check, fields, ibkr_values, private_dir, write
from ibkr_config import (
    CHANNEL_SECRETS,
    DEDICATED_PORTS,
    PORTS,
    GatewayError,
    load_dual_channels,
    load_ibkr,
)


class DualChannelSubAccountSupervisor:
    """Pin existing account bindings without turning on any execution switch."""

    def __init__(self, strategy) -> None:
        self.s = strategy
        self.root: Path = strategy.root
        self.secrets: Path = strategy.config.directory
        # The host, API and poller must agree on SDK capability and ledger location.
        mode = account_mode(self.root, strategy.settings, strategy.release)
        requested = managed_accounts(self.root, strategy.settings)
        production = (self.secrets / "production.enabled").exists()
        self.managed = mode in ("managed", "mixed")
        self.data = account_root(self.root, strategy.settings) if self.managed else strategy.base[1]
        self.simulated = strategy.base[0] == "replay" and not production and not requested
        self.channel_access = self.managed or self.simulated or (requested and not production)
        self.path = self.data / "private-subaccounts/subaccounts.sqlite3"
        self.workers = AccountWorkers(
            strategy, self.path, enabled=mode != "off", requested=requested
        )
        self.pins: dict[str, tuple] = {}
        if self.workers.requested and self.workers.lab.is_absolute():
            strategy.config.execution_files = (*self.workers.routes.values(), self.workers.grant)
        self.coordinator: Any = None
        self.probe_targets: dict[str, tuple[str, tuple]] = {}
        self.targets: dict[str, tuple[str, tuple]] = {}
        self.grant: dict[str, str] | None = None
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
        self.workers.close()
        if self.coordinator is not None:
            self.coordinator.close()
            self.coordinator = None

    def on_boot_reset(self) -> None:
        self.pins.clear()
        self.probe_targets.clear()
        self.targets.clear()
        self.grant = None
        self.permits.clear()
        self.versions.clear()
        self.live_grant_deadline = None
        self.armed_channels = {"paper": False, "live": False}
        self.close()
        if self.path.exists():
            self._coordinator(startup=True)
        self.workers.booted = True
        self.workers.watch()

    def configure_routes(self, channel, routes) -> None:
        check(channel in PORTS and self.workers.requested, "account")
        check(type(routes) is dict)
        if routes.get("operation") == "remove":
            fields(routes, "operation")
            if channel in self.targets:
                self._disarm(channel, account_id=self.targets[channel][0])
            else:
                self._forget_probe(channel)
            self.workers.remove(channel)
        else:
            fields(routes, "operation", "account_id", "contracts", "non_display_execution")
            check(
                routes["operation"] == "save" and routes["non_display_execution"] is True, "route"
            )
            check(not self.armed_channels[channel], "busy")
            alias = routes["account_id"]
            check(self._target(channel, alias, before_probe=True)[0][0] == "USD", "route")
            self.workers.save(channel, alias, routes["contracts"])
            self._forget_probe(channel)
        self.workers.failures.pop(channel, None)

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

    def _target(self, channel: str, alias: str, *, before_probe=False) -> tuple:
        """Pin funding, risk, and plan identities, excluding changing cash and mode fields."""
        check(isinstance(alias, str) and alias and self.path.exists(), "target")
        path = self.ledger_path(channel)
        with closing(sqlite3.connect(path.as_uri() + "?mode=ro", uri=True, timeout=1)) as db:
            db.execute("BEGIN")
            enrolled = False
            # No alias from a previous broker login may authorize the new one.
            if db.execute(
                "SELECT 1 FROM sqlite_master WHERE type='table' AND name='ibkr_entity_bindings'"
            ).fetchone():
                bound = db.execute(
                    """SELECT b.account_id, b.subject FROM ibkr_entity_bindings b
                       JOIN entity_accounts e USING(account_id) WHERE e.environment=?""",
                    (channel,),
                ).fetchall()
                if bound:
                    cfg = load_ibkr(self.root, channel=channel, read=False)
                    check((alias, subject(cfg.allowed_account)) in bound, "target")
                    enrolled = True
            if (self.secrets / "production.enabled").exists() and not self.simulated:
                check(enrolled, "target")
            parent = db.execute(
                """SELECT e.currency,e.verified_capital,e.risk_profile_digest,c.preflight_digest
                   FROM entity_accounts e JOIN entity_connection_status c USING(account_id)
                   WHERE e.account_id=? AND e.environment=? AND e.reconciliation_clean=1
                   AND e.external_quarantined=0 AND c.read_only_market_gateway=1
                   AND e.risk_profile_digest IS NOT NULL
                   AND (e.environment!='live' OR c.preflight_passed=1
                        OR (? AND c.preflight_at_ns IS NULL AND c.preflight_digest IS NULL))
                   AND NOT EXISTS (SELECT 1 FROM stop_new_orders_fences f WHERE f.active=1
                       AND (f.scope='global' OR (f.scope='entity' AND f.account_id=e.account_id)))""",
                (alias, channel, before_probe and enrolled),
            ).fetchone()
            check(parent, "target")
            children = tuple(
                db.execute(
                    """SELECT s.sub_account_id,s.allocated_capital,s.risk_profile_digest,
                   b.strategy_id,b.strategy_version,b.strategy_digest,b.binding_revision,b.switch_state
                   FROM virtual_sub_accounts s LEFT JOIN subaccount_strategy_bindings b
                   USING(account_id,sub_account_id) WHERE s.account_id=? ORDER BY s.sub_account_id""",
                    (alias,),
                )
            )
            check(
                any(
                    row[2] and row[3] and row[4] and row[5] and row[7] == "steady"
                    for row in children
                ),
                "target",
            )
            return (parent, children)

    def _verify_target(self, channel: str) -> bool:
        alias, identity = self.targets[channel]
        if identity != self._target(channel, alias):
            return False
        if channel != "live":
            return True
        grant = self.grant
        if not grant:
            return False
        with closing(
            sqlite3.connect(self.ledger_path(channel).as_uri() + "?mode=ro", uri=True, timeout=1)
        ) as db:
            now = time.time_ns()
            return (
                db.execute(
                    """SELECT 1 FROM entity_live_grants WHERE account_id=? AND operator=?
                   AND parent_profile_digest=? AND issued_ns=? AND expires_ns=? AND revoked=0
                   AND armed_ns<=? AND expires_ns>?""",
                    (
                        alias,
                        grant["reference"],
                        identity[0][2],
                        int(grant["issuedNs"]),
                        int(grant["expiresNs"]),
                        now,
                        now,
                    ),
                ).fetchone()
                is not None
            )

    def _forget_probe(self, channel: str) -> None:
        self.pins.pop(channel, None)
        self.permits.pop(channel, None)
        self.probe_targets.pop(channel, None)
        self.versions.pop(channel, None)

    def record_channel_probe(self, channel: str, gateway, *, target: str = "") -> None:
        check(channel in PORTS, "account")
        check(not self.armed_channels[channel], "busy")
        self._forget_probe(channel)
        check(isinstance(target, str), "target")
        cfg = gateway.channel_credentials(channel)
        if not self.simulated:
            gateway.probe_channel(channel)
            check(
                cfg.secret_version == gateway.channel_credentials(channel).secret_version, "changed"
            )
        if target:
            initial = not self.simulated and self.workers.requested and channel == "live"
            identity = self._target(channel, target, before_probe=initial)
            if self.workers.requested:
                pin = self.workers.pin(channel, target)
                if initial and identity[0][3] is None:
                    # Only an explicit, targeted check of a freshly enrolled account,
                    # including the strategy, route, quote grant and risk profile, can
                    # complete initial preflight. Never replace a failed preflight.
                    digest = hashlib.sha256(repr((identity, pin, cfg.secret_version)).encode())
                    self._coordinator().record_preflight_check(
                        target, passed=True, preflight_digest=digest.hexdigest()
                    )
                    identity = self._target(channel, target)
                self.pins[channel] = pin
                self.workers.failures.pop(channel, None)
            self.probe_targets[channel] = (target, identity)
        self.versions[channel] = cfg.secret_version
        self.permits[channel] = time.monotonic() + 90

    def arm_channel(
        self,
        channel: str,
        *,
        account: str,
        confirm: str,
        duration_seconds: int = 3600,
        target: str = "",
    ) -> dict[str, Any]:
        check(channel in PORTS, "account")
        check(confirm == channel.upper(), "confirm")
        check(type(duration_seconds) is int and 1 <= duration_seconds <= 8 * 3600, "policy")
        check(time.monotonic() < self.permits.get(channel, 0), "probe")
        dual = load_dual_channels(self.root, read=False)
        check(channel in dual and dual[channel].allowed_account == account, "account")
        check(dual[channel].secret_version == self.versions.get(channel), "changed")
        check(not self.globally_stopped(), "stop_new_orders")
        check(isinstance(target, str), "target")
        bound = self.probe_targets.get(channel)
        check((bound[0] if bound else "") == target, "target")
        pin = self.pins.get(channel)
        if self.workers.requested:
            check(bound and pin, "target")
            check(pin == self.workers.pin(channel, target), "changed")
        self._forget_probe(channel)
        if bound:
            check(bound[1] == self._target(channel, target), "changed")
            self.targets[channel] = bound
            try:
                if channel == "live":
                    reference = "grant-live-" + secrets.token_hex(16)
                    issued = time.time_ns() // 1_000_000 * 1_000_000
                    grant = self._coordinator().authorize_live_execution(
                        target,
                        operator=reference,
                        issued_ns=issued,
                        ttl_ns=duration_seconds * 10**9,
                    )
                    self.grant = dict(
                        accountId=target,
                        reference=reference,
                        issuedNs=str(issued),
                        expiresNs=str(grant.expires_ns),
                    )
                check(self._verify_target(channel), "target")
                if pin:
                    self.workers.execute(
                        channel,
                        target,
                        bound[1],
                        account,
                        pin,
                        self.grant if channel == "live" else None,
                    )
                    self.pins[channel] = pin
                    check(
                        self._verify_target(channel)
                        and pin == self.workers.pin(channel, target)
                        and dual[channel].secret_version
                        == load_dual_channels(self.root, read=False)[channel].secret_version,
                        "changed",
                    )
            except Refused:
                self._disarm(channel, account_id=target)
                raise
            except Exception:
                self._disarm(channel, account_id=target)
                raise Refused("target") from None
        self.versions[channel] = dual[channel].secret_version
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
        """A channel stop or gateway change applies to every entity in this environment."""
        self._disarm(channel, account_id=None)

    def _disarm(self, channel: str, *, account_id: str | None) -> None:
        check(channel in PORTS, "account")
        if channel in self.workers.executing:
            self.workers.stop(channel)
        self._forget_probe(channel)
        self.targets.pop(channel, None)
        self.armed_channels[channel] = False
        if channel == "live":
            self.live_grant_deadline = None
            self.grant = None
        if not self.path.exists():
            return
        if channel == "live" and self.coordinator is not None:
            # Drop the coordinator's in-memory grants as well as persisted flags.
            self.coordinator.handle_broker_reconnect(account_id)
            return
        path = self.ledger_path(channel)
        # Disarm just this environment atomically, retaining cash, positions,
        # pending switches, reservations, risk limits and all three stop scopes.
        now = time.time_ns()
        targets = "SELECT account_id FROM entity_accounts WHERE environment=?"
        args = (channel,)
        if account_id is not None:
            targets += " AND account_id=?"
            args = (channel, account_id)
        with closing(sqlite3.connect(path.as_uri() + "?mode=rw", uri=True, timeout=5)) as db, db:
            for table in ("entity_accounts", "virtual_sub_accounts"):
                db.execute(
                    f"UPDATE {table} SET execution_enabled=0, updated_ns=? "
                    f"WHERE execution_enabled!=0 AND account_id IN ({targets})",
                    (now, *args),
                )
            db.execute(
                "UPDATE subaccount_strategy_bindings SET execution_mode=CASE "
                "WHEN switch_state!='steady' THEN 'pausing_old_binding' "
                "WHEN strategy_id IS NULL THEN 'disabled' ELSE 'signal_only' END, updated_ns=? "
                f"WHERE execution_mode='execution_enabled' AND account_id IN ({targets})",
                (now, *args),
            )
            if channel == "live":
                db.execute(
                    "UPDATE entity_live_grants SET revoked=1, updated_ns=? "
                    f"WHERE revoked=0 AND account_id IN ({targets})",
                    (now, *args),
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
            bound = self.targets.get("live")
            self._disarm("live", account_id=bound[0] if bound else None)
            self.workers.failures["live"] = "expired"
        for ch, expires in tuple(self.permits.items()):
            if time.monotonic() >= expires:
                self._forget_probe(ch)
        if not self.versions:
            self.workers.watch()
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
                self.workers.failures[ch] = "changed"
                continue
            probe = self.probe_targets.get(ch)
            try:
                if probe:
                    valid = probe[1] == self._target(ch, probe[0])
                else:
                    valid = ch not in self.targets or self._verify_target(ch)
                if ch in self.pins:
                    selected = probe or self.targets[ch]
                    valid = valid and self.pins[ch] == self.workers.pin(ch, selected[0])
                    if not probe:
                        valid = valid and self.workers.running(ch)
            except (OSError, ValueError, sqlite3.Error):
                valid = False
            if not valid:
                self.workers.failures[ch] = (
                    "worker_exit"
                    if ch in self.workers.executing and not self.workers.running(ch)
                    else "changed"
                )
                if probe:
                    # A stale read-only probe has no execution authority to revoke.
                    self._forget_probe(ch)
                else:
                    self._disarm(ch, account_id=self.targets[ch][0])
        self.workers.watch()

    def summary(self) -> dict[str, Any]:
        self.poll()
        try:
            dual = load_dual_channels(self.root, read=False)
        except GatewayError:
            dual = {}
        result = {}
        for ch in PORTS:
            counts = (0, 0, 0)
            entities = []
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
                    for alias, enabled in db.execute(
                        "SELECT account_id,execution_enabled FROM entity_accounts WHERE environment=? ORDER BY account_id",
                        (ch,),
                    ):
                        children = [
                            dict(
                                id=sub,
                                plan=plan,
                                version=version,
                                digest=digest,
                                bindingRevision=revision,
                                capital=capital,
                                risk=risk,
                                mode=mode,
                                enabled=bool(active),
                                switch=switch,
                            )
                            for sub, plan, version, digest, revision, capital, risk, mode, active, switch in db.execute(
                                """SELECT s.sub_account_id,b.strategy_id,b.strategy_version,b.strategy_digest,
                                   b.binding_revision,s.allocated_capital,
                                   s.risk_profile_id,b.execution_mode,s.execution_enabled,b.switch_state
                                   FROM virtual_sub_accounts s LEFT JOIN subaccount_strategy_bindings b
                                   USING(account_id,sub_account_id) WHERE s.account_id=? ORDER BY s.sub_account_id""",
                                (alias,),
                            )
                        ]
                        entities.append(dict(id=alias, enabled=bool(enabled), children=children))
            result[ch] = {
                "entities": entities,
                "worker": self.workers.status(ch),
                "probeTargetAccountId": self.probe_targets[ch][0]
                if ch in self.probe_targets
                else None,
                "targetAccountId": self.targets[ch][0] if ch in self.targets else None,
                **({"liveGrant": dict(self.grant)} if ch == "live" and self.grant else {}),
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
