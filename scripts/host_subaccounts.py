"""Local Paper and Live permits and the Finance API's durable sub-account fences."""

from contextlib import closing
from datetime import datetime, timezone
import hashlib
from importlib import import_module
import inspect
import json
import os
from pathlib import Path
import re
import secrets
import sqlite3
import stat
import subprocess
import sys
import time
from typing import Any

from host_account_workers import AccountWorkers
from host_onboarding import subject
from runtime_root import account_mode, account_root, managed_accounts
from host_config import Refused, check, decode, fields, ibkr_values, private_dir, read, write
from ibkr_config import (
    CHANNEL_SECRETS,
    DEDICATED_PORTS,
    PORTS,
    GatewayError,
    load_dual_channels,
    load_ibkr,
)
from production_catalog import resolve_strategy_trade_targets
from production_references import (
    ALLOWED_EQUITY_VENUES,
    broker_equity_routes,
    cash_candidate,
    resolve_equity_contract_catalog,
)

AUTH_STORE_SCHEMA = "channel-trade-authorizations.v1"
PENDING_BINDINGS_SCHEMA = "fertile-pending-restored-bindings.v1"
MAX_AUDIT_HISTORY = 64
LEGACY_MAX_LIVE_TTL_SECONDS = 8 * 3600
TERMINAL_ORDER_STATUSES = ("filled", "cancelled", "rejected", "not_sent", "expired", "closed")
FINANCE_ENTITY_REQUIRED_COLUMNS = frozenset(
    {
        "account_id",
        "environment",
        "currency",
        "verified_capital",
        "unallocated_cash",
        "execution_enabled",
        "equity_peak",
        "day_key",
        "day_start_equity",
        "reconciliation_clean",
        "updated_ns",
    }
)
FINANCE_SUBACCOUNT_REQUIRED_COLUMNS = frozenset(
    {
        "account_id",
        "sub_account_id",
        "allocated_capital",
        "available_cash",
        "reserved_cash",
        "execution_enabled",
        "equity_peak",
        "day_key",
        "day_start_equity",
        "updated_ns",
    }
)
FINANCE_BINDING_REQUIRED_COLUMNS = frozenset(
    {
        "account_id",
        "sub_account_id",
        "binding_revision",
        "strategy_id",
        "strategy_version",
        "strategy_digest",
        "execution_mode",
        "switch_state",
        "updated_ns",
    }
)


def _encode_json(value: Any) -> bytes:
    return (
        json.dumps(
            value, ensure_ascii=False, sort_keys=True, separators=(",", ":"), allow_nan=False
        )
        + "\n"
    ).encode()


def _format_utc_ns(value: int | None) -> str | None:
    if not isinstance(value, int) or value <= 0:
        return None
    return datetime.fromtimestamp(value / 1_000_000_000, tz=timezone.utc).strftime(
        "%Y-%m-%dT%H:%M:%SZ"
    )


def _coordinator_supports_persistent(coordinator: Any) -> bool:
    fn = getattr(coordinator, "authorize_live_execution", None)
    if fn is None:
        return False
    try:
        sig = inspect.signature(fn)
    except (TypeError, ValueError):
        return False
    return "persistent" in sig.parameters


def _default_channel_auth(channel: str) -> dict[str, Any]:
    return {
        "channel": channel,
        "enabled": False,
        "account_id": "",
        "account_subject": "",
        "secret_version": None,
        "parent_profile_digest": "",
        "target_digest": "",
        "mode": "persistent",
        "updated_ns": 0,
        "operator": "",
        "reference": "",
        "issued_ns": 0,
        "audit_history": [],
    }


def _target_digest(identity: tuple[Any, ...]) -> str:
    return hashlib.sha256(_encode_json(identity)).hexdigest()


def _has_table(db: sqlite3.Connection, name: str) -> bool:
    return (
        db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name=?", (name,)).fetchone()
        is not None
    )


def _has_column(db: sqlite3.Connection, table: str, column: str) -> bool:
    if not _has_table(db, table):
        return False
    return any(row[1] == column for row in db.execute(f"PRAGMA table_info({table})"))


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
        self.auth_state_path = self.path.parent / "channel-authorizations.json"
        self.risk_store_path = self.path.parent / "risk-policies.json"
        self.pending_bindings_path = self.path.parent / "pending-restored-bindings.json"
        self.workers = AccountWorkers(
            strategy, self.path, enabled=mode != "off", requested=requested
        )
        self.pins: dict[str, tuple] = {}
        if self.workers.requested and self.workers.lab.is_absolute():
            strategy.config.execution_files = (*self.workers.routes.values(), self.workers.grant)
        self.coordinator: Any = None
        self._gateway: Any = None
        self._contract_provider: Any = None
        self._equity_lookups: dict[str, tuple[tuple, float, dict]] = {}
        self.probe_targets: dict[str, tuple[str, tuple]] = {}
        self.targets: dict[str, tuple[str, tuple]] = {}
        # A manual restart may reconcile only the disconnects seen at its fresh
        # probe. Neither this snapshot nor an active recovery survives a restart.
        self._probe_disconnects: dict[str, frozenset[tuple[str, int]]] = {}
        self._recovering: dict[str, frozenset[tuple[str, int]]] = {}
        self.grant: dict[str, Any] | None = None
        self._grant_persistent = False
        self.permits: dict[str, float] = {}
        self.versions: dict[str, tuple[int, int, int] | None] = {}
        self.live_grant_deadline: float | None = None
        self.armed_channels = {"paper": False, "live": False}
        self._auth_store_error = False
        self._legacy_temporary_detected = {"paper": False, "live": False}
        self._resume_block_reasons: dict[str, tuple[str, ...]] = {"paper": (), "live": ()}
        self._manual_resume_required = {"paper": False, "live": False}

    def attach_gateway(self, gateway: Any) -> None:
        self._equity_lookups.clear()
        self._gateway = gateway

    def set_contract_provider(self, provider: Any) -> None:
        """Attach a verified Finance/IBKR contract lookup provider for automatic route resolution."""
        self._contract_provider = provider

    def _validate_channel_record(self, channel: str, raw: Any) -> dict[str, Any]:
        check(isinstance(raw, dict), "unsafe")
        check(raw.get("channel") == channel, "unsafe")
        check(type(raw.get("enabled")) is bool, "unsafe")
        check(raw.get("mode") == "persistent", "unsafe")
        account_id = raw.get("account_id", "")
        account_subject = raw.get("account_subject", "")
        parent_profile_digest = raw.get("parent_profile_digest", "")
        target_digest = raw.get("target_digest", "")
        operator = raw.get("operator", "")
        reference = raw.get("reference", "")
        updated_ns = raw.get("updated_ns", 0)
        issued_ns = raw.get("issued_ns", 0)
        secret_version = raw.get("secret_version")
        audit_history = raw.get("audit_history", [])
        check(
            all(
                isinstance(v, str)
                for v in (
                    account_id,
                    account_subject,
                    parent_profile_digest,
                    target_digest,
                    operator,
                    reference,
                )
            ),
            "unsafe",
        )
        check(type(updated_ns) is int and updated_ns >= 0, "unsafe")
        check(type(issued_ns) is int and issued_ns >= 0, "unsafe")
        if secret_version is not None:
            check(
                isinstance(secret_version, list)
                and len(secret_version) == 3
                and all(type(x) is int for x in secret_version),
                "unsafe",
            )
        check(isinstance(audit_history, list), "unsafe")
        cleaned_history: list[dict[str, Any]] = []
        for entry in audit_history[-MAX_AUDIT_HISTORY:]:
            check(isinstance(entry, dict), "unsafe")
            check(
                isinstance(entry.get("action"), str)
                and type(entry.get("enabled")) is bool
                and isinstance(entry.get("account_id", ""), str)
                and isinstance(entry.get("account_subject", ""), str)
                and isinstance(entry.get("operator", ""), str)
                and isinstance(entry.get("reason", ""), str)
                and type(entry.get("event_ns", 0)) is int,
                "unsafe",
            )
            cleaned_history.append(
                {
                    "action": entry["action"],
                    "enabled": entry["enabled"],
                    "account_id": entry.get("account_id", ""),
                    "account_subject": entry.get("account_subject", ""),
                    "operator": entry.get("operator", ""),
                    "reason": entry.get("reason", ""),
                    "event_ns": entry.get("event_ns", 0),
                }
            )
        return {
            "channel": channel,
            "enabled": raw["enabled"],
            "account_id": account_id,
            "account_subject": account_subject,
            "secret_version": list(secret_version) if secret_version is not None else None,
            "parent_profile_digest": parent_profile_digest,
            "target_digest": target_digest,
            "mode": "persistent",
            "updated_ns": updated_ns,
            "operator": operator,
            "reference": reference,
            "issued_ns": issued_ns,
            "audit_history": cleaned_history,
        }

    def _load_auth_store(self) -> dict[str, dict[str, Any]]:
        defaults = {ch: _default_channel_auth(ch) for ch in PORTS}
        if not os.path.lexists(self.auth_state_path):
            self._auth_store_error = False
            return defaults
        try:
            private_dir(self.auth_state_path.parent)
            payload = decode(read(self.auth_state_path, 131072))
            check(payload.get("schema") == AUTH_STORE_SCHEMA, "unsafe")
            raw_channels = payload.get("channels")
            check(isinstance(raw_channels, dict) and set(raw_channels) == set(PORTS), "unsafe")
            loaded = {ch: self._validate_channel_record(ch, raw_channels[ch]) for ch in PORTS}
            self._auth_store_error = False
            return loaded
        except (OSError, ValueError, TypeError, RecursionError):
            self._auth_store_error = True
            return defaults

    def _save_auth_store(self, channels: dict[str, dict[str, Any]]) -> None:
        private_dir(self.auth_state_path.parent)
        write(
            self.auth_state_path,
            _encode_json({"schema": AUTH_STORE_SCHEMA, "channels": channels}),
        )
        self._auth_store_error = False

    @staticmethod
    def _append_audit(
        record: dict[str, Any],
        *,
        action: str,
        enabled: bool,
        operator: str,
        reason: str,
        now_ns: int,
        dedupe: bool = False,
    ) -> bool:
        history = record.setdefault("audit_history", [])
        if (
            dedupe
            and history
            and history[-1].get("action") == action
            and history[-1].get("enabled") is enabled
            and history[-1].get("reason") == reason
            and history[-1].get("account_id") == record.get("account_id", "")
            and history[-1].get("account_subject") == record.get("account_subject", "")
        ):
            return False
        history.append(
            {
                "action": action,
                "enabled": enabled,
                "account_id": record.get("account_id", ""),
                "account_subject": record.get("account_subject", ""),
                "operator": operator,
                "reason": reason,
                "event_ns": now_ns,
            }
        )
        if len(history) > MAX_AUDIT_HISTORY:
            del history[:-MAX_AUDIT_HISTORY]
        return True

    def is_persistent_enabled(self, channel: str) -> bool:
        if channel not in PORTS:
            return False
        store = self._load_auth_store()
        if self._auth_store_error:
            return False
        return bool(store[channel]["enabled"])

    def is_idempotent_enable(self, channel: str, *, account: Any, target: Any = "") -> bool:
        if channel not in PORTS or not isinstance(account, str) or not account:
            return False
        if not isinstance(target, str):
            return False
        store = self._load_auth_store()
        if self._auth_store_error:
            return False
        rec = store[channel]
        if not rec["enabled"]:
            return False
        if rec["account_subject"] != subject(account) or rec["account_id"] != target:
            return False
        try:
            dual = load_dual_channels(self.root, read=False)
        except (OSError, GatewayError, Refused):
            return False
        if channel not in dual or dual[channel].allowed_account != account:
            return False
        if rec["secret_version"] is not None and list(dual[channel].secret_version or ()) != list(
            rec["secret_version"]
        ):
            return False
        return True

    def _detect_legacy_temporary_grants(self) -> None:
        if not self.path.exists():
            return
        store = self._load_auth_store()
        if store["live"]["enabled"]:
            self._legacy_temporary_detected["live"] = False
            return
        try:
            path = self.ledger_path("live")
            with closing(sqlite3.connect(path.as_uri() + "?mode=ro", uri=True, timeout=1)) as db:
                if not _has_table(db, "entity_live_grants"):
                    return
                if _has_column(db, "entity_live_grants", "persistent"):
                    row = db.execute(
                        "SELECT 1 FROM entity_live_grants WHERE revoked=0 AND persistent=0 LIMIT 1"
                    ).fetchone()
                else:
                    row = db.execute(
                        "SELECT 1 FROM entity_live_grants WHERE revoked=0 LIMIT 1"
                    ).fetchone()
                if row is not None:
                    self._legacy_temporary_detected["live"] = True
        except (OSError, Refused, sqlite3.Error):
            pass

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
        # Even a new coordinator opened with reset=False invalidates temporary Live grants.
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
        self._probe_disconnects.clear()
        self._recovering.clear()
        self.grant = None
        self._grant_persistent = False
        self.permits.clear()
        self.versions.clear()
        self.live_grant_deadline = None
        self.armed_channels = {"paper": False, "live": False}
        self._resume_block_reasons = {"paper": (), "live": ()}
        self._manual_resume_required = {"paper": False, "live": False}
        self.close()
        self._detect_legacy_temporary_grants()
        if self.path.exists():
            self._coordinator(startup=True)
        self.workers.booted = True
        self.workers.watch()
        # Preserve persisted authorization choices across reboot/upgrade, but always
        # pass through full pre-resume verification before starting execution.
        store = self._load_auth_store()
        if not self._auth_store_error:
            for ch in PORTS:
                if store[ch]["enabled"]:
                    self.verify_before_resume(ch)

    def configure_routes(self, channel, routes) -> None:
        check(channel in PORTS and self.workers.requested, "account")
        check(type(routes) is dict)
        if routes.get("operation") == "remove":
            fields(routes, "operation")
            if self.is_persistent_enabled(channel):
                self.suspend_channel_execution(channel, reason="routes_or_quote_invalid")
            elif channel in self.targets:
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
        new_subject = subject(value["account"])
        if os.path.lexists(self.auth_state_path):
            store = self._load_auth_store()
            rec = store[channel]
            if rec["enabled"]:
                if rec["account_subject"] and rec["account_subject"] != new_subject:
                    # Account changed: immediately revoke persistent authorization so
                    # permission can never transfer to another account.
                    self.disable_channel_authorization(
                        channel, operator="host_setup", reason="account_changed"
                    )
                else:
                    self.suspend_channel_execution(channel, reason="credentials_changed")
            else:
                self.disarm_channel(channel)
        else:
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
            if _has_table(db, "ibkr_entity_bindings"):
                bound = db.execute(
                    """SELECT b.account_id, b.subject FROM ibkr_entity_bindings b
                       JOIN entity_accounts e USING(account_id) WHERE e.environment=?""",
                    (channel,),
                ).fetchall()
                if bound:
                    cfg = load_ibkr(self.root, channel=channel, read=False)
                    check(cfg.allowed_account is not None, "target")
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

    def _has_pending_decision_orders(self, channel: str, account: str) -> tuple[bool, bool]:
        """Return (has_pending, unreadable) for legacy decision ledgers."""
        if not account:
            return False, False
        digest = hashlib.sha256(account.encode()).hexdigest()[:24]
        checked: set[Path] = set()
        for base in (self.data, self.root / "data"):
            ledger = base / "finance-state/decisions" / f"{channel}-{digest}.sqlite3"
            if ledger in checked or not os.path.lexists(ledger):
                continue
            checked.add(ledger)
            try:
                if ledger.resolve() != ledger:
                    return False, True
                with closing(
                    sqlite3.connect(ledger.as_uri() + "?mode=ro", uri=True, timeout=1)
                ) as db:
                    if not _has_table(db, "executions"):
                        continue
                    pending = db.execute(
                        "SELECT 1 FROM executions WHERE status='pending' LIMIT 1"
                    ).fetchone()
                    if pending is not None:
                        return True, False
            except (OSError, sqlite3.Error):
                return False, True
        return False, False

    def _has_open_subaccount_orders(
        self, db: sqlite3.Connection, channel: str, alias: str | None
    ) -> bool:
        placeholders = ",".join("?" for _ in TERMINAL_ORDER_STATUSES)
        if _has_table(db, "order_reservations"):
            if alias:
                row = db.execute(
                    f"""SELECT 1 FROM order_reservations
                        WHERE account_id=? AND status NOT IN ({placeholders}) LIMIT 1""",
                    (alias, *TERMINAL_ORDER_STATUSES),
                ).fetchone()
            else:
                row = db.execute(
                    f"""SELECT 1 FROM order_reservations r
                        JOIN entity_accounts e USING(account_id)
                        WHERE e.environment=? AND r.status NOT IN ({placeholders}) LIMIT 1""",
                    (channel, *TERMINAL_ORDER_STATUSES),
                ).fetchone()
            if row is not None:
                return True
        if _has_table(db, "coordinated_parent_orders"):
            if alias:
                row = db.execute(
                    f"""SELECT 1 FROM coordinated_parent_orders
                        WHERE account_id=? AND status NOT IN ({placeholders}) LIMIT 1""",
                    (alias, *TERMINAL_ORDER_STATUSES),
                ).fetchone()
            else:
                row = db.execute(
                    f"""SELECT 1 FROM coordinated_parent_orders
                        WHERE environment=? AND status NOT IN ({placeholders}) LIMIT 1""",
                    (channel, *TERMINAL_ORDER_STATUSES),
                ).fetchone()
            if row is not None:
                return True
        return False

    @staticmethod
    def _disconnects(
        db: sqlite3.Connection, channel: str, alias: str
    ) -> frozenset[tuple[str, int]]:
        if not _has_table(db, "coordinated_parent_orders"):
            return frozenset()
        rows = db.execute(
            """SELECT parent_tracking_id,updated_ns,environment FROM coordinated_parent_orders
               WHERE account_id=? AND status='uncertain_disconnected'""",
            (alias,),
        )
        result = set()
        for ref, updated, environment in rows:
            check(
                environment == channel and isinstance(ref, str) and ref and type(updated) is int,
                "pending",
            )
            result.add((ref, updated))
        return frozenset(result)

    def _recovery_matches(self, db: sqlite3.Connection, channel: str, alias: str) -> bool:
        current = self._disconnects(db, channel, alias)
        expected = self._recovering.get(channel, frozenset())
        if not current.issubset(expected):
            return False
        for ref, _ in expected - current:
            row = db.execute(
                """SELECT status FROM coordinated_parent_orders
                   WHERE account_id=? AND environment=? AND parent_tracking_id=?""",
                (alias, channel, ref),
            ).fetchone()
            if not row or row[0] not in TERMINAL_ORDER_STATUSES:
                return False
        if current:
            self._recovering[channel] = current
        else:
            self._recovering.pop(channel, None)
        return True

    def _verify_target(self, channel: str) -> bool:
        alias, identity = self.targets[channel]
        if identity != self._target(channel, alias):
            return False
        with closing(
            sqlite3.connect(self.ledger_path(channel).as_uri() + "?mode=ro", uri=True, timeout=1)
        ) as db:
            db.execute("BEGIN")
            if not self._recovery_matches(db, channel, alias):
                return False
            if channel != "live":
                return True
            grant = self.grant
            if not grant:
                return False
            now = time.time_ns()
            if self._grant_persistent:
                has_persistent = _has_column(db, "entity_live_grants", "persistent")
                if has_persistent and grant.get("persistent") is True:
                    row = db.execute(
                        """SELECT account_subject FROM entity_live_grants
                           WHERE account_id=? AND operator=? AND parent_profile_digest=?
                           AND issued_ns=? AND persistent=1 AND revoked=0 AND armed_ns<=?""",
                        (
                            alias,
                            grant["reference"],
                            identity[0][2],
                            int(grant["issuedNs"]),
                            now,
                        ),
                    ).fetchone()
                    if row is None:
                        return False
                    if row[0] is not None:
                        cfg = load_ibkr(self.root, channel="live", read=False)
                        if cfg.allowed_account is None or row[0] != subject(cfg.allowed_account):
                            return False
                    return True
                # Locked older Finance submodule has no persistent column: keep
                # checking revocation, operator, profile digest and issued_ns
                # without enforcing the legacy 8h expiry ceiling while persistent
                # host authorization is active.
                return (
                    db.execute(
                        """SELECT 1 FROM entity_live_grants
                           WHERE account_id=? AND operator=? AND parent_profile_digest=?
                           AND issued_ns=? AND revoked=0 AND armed_ns<=?""",
                        (
                            alias,
                            grant["reference"],
                            identity[0][2],
                            int(grant["issuedNs"]),
                            now,
                        ),
                    ).fetchone()
                    is not None
                )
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

    def _issue_live_grant(
        self,
        target: str,
        *,
        persistent: bool,
        duration_seconds: int = 3600,
    ) -> tuple[dict[str, Any], str, int]:
        coord = self._coordinator()
        reference = "grant-live-" + secrets.token_hex(16)
        issued = time.time_ns() // 1_000_000 * 1_000_000
        if persistent:
            if _coordinator_supports_persistent(coord):
                coord.authorize_live_execution(
                    target,
                    operator=reference,
                    issued_ns=issued,
                    ttl_ns=None,
                    persistent=True,
                )
                return (
                    {
                        "accountId": target,
                        "reference": reference,
                        "issuedNs": str(issued),
                        "persistent": True,
                        "expiresNs": None,
                    },
                    reference,
                    issued,
                )
            grant = coord.authorize_live_execution(
                target,
                operator=reference,
                issued_ns=issued,
                ttl_ns=LEGACY_MAX_LIVE_TTL_SECONDS * 10**9,
            )
            return (
                {
                    "accountId": target,
                    "reference": reference,
                    "issuedNs": str(issued),
                    "expiresNs": str(grant.expires_ns),
                },
                reference,
                issued,
            )
        grant = coord.authorize_live_execution(
            target,
            operator=reference,
            issued_ns=issued,
            ttl_ns=duration_seconds * 10**9,
        )
        return (
            {
                "accountId": target,
                "reference": reference,
                "issuedNs": str(issued),
                "expiresNs": str(grant.expires_ns),
            },
            reference,
            issued,
        )

    def _reuse_or_issue_persistent_live_grant(
        self,
        target: str,
        parent_digest: str,
        expected_subject: str,
        rec: dict[str, Any],
    ) -> tuple[dict[str, Any], str, int]:
        coord = self._coordinator()
        if (
            _coordinator_supports_persistent(coord)
            and rec.get("reference")
            and rec.get("issued_ns")
        ):
            try:
                with closing(
                    sqlite3.connect(
                        self.ledger_path("live").as_uri() + "?mode=ro", uri=True, timeout=1
                    )
                ) as db:
                    if _has_column(db, "entity_live_grants", "persistent"):
                        row = db.execute(
                            """SELECT operator, parent_profile_digest, issued_ns, armed_ns, account_subject
                               FROM entity_live_grants
                               WHERE account_id=? AND revoked=0 AND persistent=1""",
                            (target,),
                        ).fetchone()
                        now = time.time_ns()
                        if (
                            row is not None
                            and row[0] == rec["reference"]
                            and row[1] == parent_digest
                            and int(row[2]) == int(rec["issued_ns"])
                            and int(row[3]) <= now
                            and (row[4] is None or row[4] == expected_subject)
                        ):
                            return (
                                {
                                    "accountId": target,
                                    "reference": str(row[0]),
                                    "issuedNs": str(int(row[2])),
                                    "persistent": True,
                                    "expiresNs": None,
                                },
                                str(row[0]),
                                int(row[2]),
                            )
            except (OSError, Refused, sqlite3.Error):
                pass
        return self._issue_live_grant(target, persistent=True)

    def _forget_probe(self, channel: str) -> None:
        self._equity_lookups.pop(channel, None)
        self.pins.pop(channel, None)
        self.permits.pop(channel, None)
        self.probe_targets.pop(channel, None)
        self._probe_disconnects.pop(channel, None)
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
            sync_res = self.sync_derived_routes(channel, target)
            if sync_res["status"] == "blocked":
                block_code = (
                    "contract_ambiguous"
                    if "contract_ambiguous" in sync_res.get("block_reasons", [])
                    else "contract_unresolved"
                )
                raise Refused(block_code)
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
                with closing(
                    sqlite3.connect(
                        self.ledger_path(channel).as_uri() + "?mode=ro", uri=True, timeout=1
                    )
                ) as db:
                    self._probe_disconnects[channel] = self._disconnects(db, channel, target)
            self.probe_targets[channel] = (target, identity)
        self.versions[channel] = cfg.secret_version
        self.permits[channel] = time.monotonic() + 90

    def _evaluate_resume_gates(
        self,
        channel: str,
        rec: dict[str, Any],
        *,
        gateway: Any = None,
    ) -> tuple[list[str], Any, tuple[Any, ...] | None, tuple[Any, ...] | None]:
        """Run full pre-resume verification checks without starting execution."""
        reasons: list[str] = []
        if self._auth_store_error:
            return ["authorization_store_unreadable"], None, None, None
        if not rec["enabled"]:
            return ["authorization_disabled"], None, None, None

        try:
            dual = load_dual_channels(self.root, read=False)
        except (OSError, GatewayError, Refused):
            return ["credentials_missing"], None, None, None
        cfg = dual.get(channel)
        if cfg is None or not cfg.allowed_account:
            return ["credentials_missing"], None, None, None

        current_subject = subject(cfg.allowed_account)
        if not rec["account_subject"] or current_subject != rec["account_subject"]:
            reasons.append("account_identity_changed")
        elif rec["secret_version"] is not None and list(cfg.secret_version or ()) != list(
            rec["secret_version"]
        ):
            reasons.append("credentials_changed")

        gw = gateway if gateway is not None else self._gateway
        if not self.simulated and gw is not None:
            gw_state = gw.channel_state(channel)
            if gw_state not in ("ready", "external"):
                reasons.append("gateway_not_ready")

        try:
            if self.globally_stopped():
                reasons.append("stop_new_orders_active")
        except (OSError, Refused, sqlite3.Error):
            reasons.append("ledger_unreadable")

        has_pending_dec, unreadable_dec = self._has_pending_decision_orders(
            channel, cfg.allowed_account
        )
        if unreadable_dec:
            reasons.append("ledger_unreadable")
        elif has_pending_dec:
            reasons.append("pending_orders_detected")

        alias = rec["account_id"]
        identity: tuple[Any, ...] | None = None
        pin: tuple[Any, ...] | None = None
        if not alias and self.workers.requested:
            reasons.append("entity_binding_missing")
        elif alias:
            if not self.path.exists():
                reasons.append("ledger_unreadable")
            else:
                try:
                    path = self.ledger_path(channel)
                    with closing(
                        sqlite3.connect(path.as_uri() + "?mode=ro", uri=True, timeout=1)
                    ) as db:
                        db.execute("BEGIN")
                        enrolled = False
                        if _has_table(db, "ibkr_entity_bindings"):
                            bound = db.execute(
                                """SELECT b.account_id, b.subject FROM ibkr_entity_bindings b
                                   JOIN entity_accounts e USING(account_id)
                                   WHERE e.environment=?""",
                                (channel,),
                            ).fetchall()
                            if bound:
                                if (alias, current_subject) in bound:
                                    enrolled = True
                                else:
                                    reasons.append("account_identity_changed")
                        if (
                            (self.secrets / "production.enabled").exists()
                            and not self.simulated
                            and not enrolled
                            and "account_identity_changed" not in reasons
                        ):
                            reasons.append("entity_binding_missing")

                        row = db.execute(
                            """SELECT e.currency, e.verified_capital, e.risk_profile_digest,
                                      c.preflight_digest, e.reconciliation_clean,
                                      e.external_quarantined, c.read_only_market_gateway,
                                      c.preflight_passed
                               FROM entity_accounts e
                               JOIN entity_connection_status c USING(account_id)
                               WHERE e.account_id=? AND e.environment=?""",
                            (alias, channel),
                        ).fetchone()
                        if row is None:
                            reasons.append("entity_binding_missing")
                        else:
                            (
                                currency,
                                verified_capital,
                                risk_digest,
                                preflight_digest,
                                rec_clean,
                                ext_quar,
                                ro_gw,
                                preflight_ok,
                            ) = row
                            if rec_clean != 1:
                                reasons.append("reconciliation_required")
                            if ext_quar != 0:
                                reasons.append("external_positions_quarantined")
                            if ro_gw != 1:
                                reasons.append("read_only_gateway_unverified")
                            if not risk_digest:
                                reasons.append("risk_profile_missing")
                            elif (
                                rec["parent_profile_digest"]
                                and risk_digest != rec["parent_profile_digest"]
                            ):
                                reasons.append("risk_profile_missing")
                            if channel == "live" and preflight_ok != 1:
                                reasons.append("preflight_required")

                            fence = db.execute(
                                """SELECT 1 FROM stop_new_orders_fences
                                   WHERE active=1 AND (scope='global'
                                       OR (scope='entity' AND account_id=?)) LIMIT 1""",
                                (alias,),
                            ).fetchone()
                            if fence is not None:
                                reasons.append("stop_new_orders_active")

                            children = tuple(
                                db.execute(
                                    """SELECT s.sub_account_id,s.allocated_capital,
                                              s.risk_profile_digest,b.strategy_id,
                                              b.strategy_version,b.strategy_digest,
                                              b.binding_revision,b.switch_state
                                       FROM virtual_sub_accounts s
                                       LEFT JOIN subaccount_strategy_bindings b
                                       USING(account_id,sub_account_id)
                                       WHERE s.account_id=? ORDER BY s.sub_account_id""",
                                    (alias,),
                                )
                            )
                            if not any(
                                c[2] and c[3] and c[4] and c[5] and c[7] == "steady"
                                for c in children
                            ):
                                if not any(c[2] for c in children):
                                    reasons.append("risk_profile_missing")
                                else:
                                    reasons.append("strategy_binding_missing")
                            else:
                                parent = (
                                    currency,
                                    verified_capital,
                                    risk_digest,
                                    preflight_digest,
                                )
                                candidate = (parent, children)
                                if (
                                    rec["target_digest"]
                                    and _target_digest(candidate) != rec["target_digest"]
                                ):
                                    reasons.append("strategy_binding_missing")
                                else:
                                    identity = candidate

                            if self._has_open_subaccount_orders(db, channel, alias):
                                reasons.append("pending_orders_detected")
                except (OSError, Refused, sqlite3.Error):
                    reasons.append("ledger_unreadable")
        elif self.path.exists():
            try:
                path = self.ledger_path(channel)
                with closing(
                    sqlite3.connect(path.as_uri() + "?mode=ro", uri=True, timeout=1)
                ) as db:
                    if self._has_open_subaccount_orders(db, channel, None):
                        reasons.append("pending_orders_detected")
            except (OSError, Refused, sqlite3.Error):
                reasons.append("ledger_unreadable")

        if alias and "entity_binding_missing" not in reasons:
            try:
                sync_res = self.sync_derived_routes(channel, alias)
                if sync_res["status"] == "blocked":
                    reasons.extend(sync_res.get("block_reasons") or ["contract_unresolved"])
            except (Refused, OSError, ValueError, sqlite3.Error):
                reasons.append("routes_or_quote_invalid")

        if self.workers.requested and alias and "entity_binding_missing" not in reasons:
            try:
                pin = self.workers.pin(channel, alias)
            except (Refused, OSError, ValueError):
                reasons.append("routes_or_quote_invalid")

        deduped = list(dict.fromkeys(reasons))
        return deduped, cfg, identity, pin

    def verify_before_resume(
        self,
        channel: str,
        *,
        gateway: Any = None,
        start_execution: bool = True,
    ) -> tuple[bool, list[str]]:
        """Re-verify account identity, gateway, ledger, orders, risk & strategy before resuming."""
        check(channel in PORTS, "account")
        store = self._load_auth_store()
        rec = store[channel]
        reasons, cfg, identity, pin = self._evaluate_resume_gates(channel, rec, gateway=gateway)
        if reasons:
            self._resume_block_reasons[channel] = tuple(reasons)
            if (
                not self._auth_store_error
                and rec["enabled"]
                and os.path.lexists(self.auth_state_path)
            ):
                if self._append_audit(
                    rec,
                    action="resume_blocked",
                    enabled=True,
                    operator="host_setup",
                    reason=",".join(reasons),
                    now_ns=time.time_ns(),
                    dedupe=True,
                ):
                    self._save_auth_store(store)
            return False, reasons

        if not start_execution:
            self._resume_block_reasons[channel] = ()
            return True, []

        assert cfg is not None and cfg.allowed_account is not None
        alias = rec["account_id"]
        current_subject = subject(cfg.allowed_account)
        try:
            if alias:
                assert identity is not None
                self.targets[channel] = (alias, identity)
                if channel == "live":
                    grant_payload, ref, issued = self._reuse_or_issue_persistent_live_grant(
                        alias,
                        identity[0][2],
                        current_subject,
                        rec,
                    )
                    self.grant = grant_payload
                    self._grant_persistent = True
                    rec["reference"] = ref
                    rec["issued_ns"] = issued
                check(self._verify_target(channel), "target")
                if self.workers.requested:
                    assert pin is not None
                    self.workers.execute(
                        channel,
                        alias,
                        identity,
                        cfg.allowed_account,
                        pin,
                        self.grant if channel == "live" else None,
                    )
                    self.pins[channel] = pin
                    check(
                        self._verify_target(channel)
                        and pin == self.workers.pin(channel, alias)
                        and cfg.secret_version
                        == load_dual_channels(self.root, read=False)[channel].secret_version,
                        "changed",
                    )
        except Exception as exc:
            code = str(exc) if isinstance(exc, Refused) else "worker_start"
            block = "worker_start_failed" if code == "worker_start" else "ledger_unreadable"
            self.suspend_channel_execution(channel, reason=block)
            return False, [block]

        self.versions[channel] = cfg.secret_version
        self.armed_channels[channel] = True
        if channel == "live":
            self.live_grant_deadline = None
            self._grant_persistent = True
        self._resume_block_reasons[channel] = ()
        self._manual_resume_required[channel] = False
        self.workers.failures.pop(channel, None)
        if self._append_audit(
            rec,
            action="resume_verified",
            enabled=True,
            operator="host_setup",
            reason="ok",
            now_ns=time.time_ns(),
            dedupe=True,
        ):
            self._save_auth_store(store)
        return True, []

    def enable_channel_authorization(
        self,
        channel: str,
        *,
        account: str,
        confirm: str,
        target: str = "",
        operator: str = "host_setup",
    ) -> dict[str, Any]:
        """Idempotently enable persistent trade authorization for one channel + bound account."""
        check(channel in PORTS, "account")
        check(confirm == channel.upper(), "confirm")
        dual = load_dual_channels(self.root, read=False)
        check(channel in dual and dual[channel].allowed_account == account, "account")
        check(not self.globally_stopped(), "stop_new_orders")
        check(isinstance(target, str), "target")
        cfg = dual[channel]
        current_subject = subject(account)
        store = self._load_auth_store()
        check(not self._auth_store_error, "unsafe")
        rec = store[channel]

        # Idempotent retry for the exact same already-enabled channel + bound account + target.
        if (
            rec["enabled"]
            and rec["account_subject"] == current_subject
            and rec["account_id"] == target
            and (
                rec["secret_version"] is None
                or list(cfg.secret_version or ()) == list(rec["secret_version"])
            )
        ):
            now_ns = time.time_ns()
            if self.armed_channels[channel]:
                if target and not self._verify_target(channel):
                    self.suspend_channel_execution(channel, reason="strategy_binding_missing")
                else:
                    self._append_audit(
                        rec,
                        action="enable_idempotent",
                        enabled=True,
                        operator=operator,
                        reason="already_enabled",
                        now_ns=now_ns,
                    )
                    self._save_auth_store(store)
                    return {
                        "armed": True,
                        "authorized": True,
                        "executing": True,
                        "idempotent": True,
                        "mode": "persistent",
                        "channel": channel,
                        "accountId": target or None,
                        "blockReasons": [],
                        "simulated": self.simulated,
                        "execution_port": DEDICATED_PORTS[channel],
                        "market_readonly_port": PORTS[channel],
                    }
            self._manual_resume_required[channel] = False
            ok, reasons = self.verify_before_resume(channel)
            store = self._load_auth_store()
            rec = store[channel]
            self._append_audit(
                rec,
                action="enable_idempotent",
                enabled=True,
                operator=operator,
                reason="resumed" if ok else ",".join(reasons),
                now_ns=now_ns,
            )
            self._save_auth_store(store)
            return {
                "armed": ok,
                "authorized": True,
                "executing": ok,
                "idempotent": True,
                "mode": "persistent",
                "channel": channel,
                "accountId": target or None,
                "blockReasons": reasons,
                "simulated": self.simulated,
                "execution_port": DEDICATED_PORTS[channel],
                "market_readonly_port": PORTS[channel],
            }

        # Fresh enable requires a valid probe bound to this channel, credentials, and target.
        check(time.monotonic() < self.permits.get(channel, 0), "probe")
        check(cfg.secret_version == self.versions.get(channel), "changed")
        bound = self.probe_targets.get(channel)
        check((bound[0] if bound else "") == target, "target")
        pin = self.pins.get(channel)
        if self.workers.requested:
            check(bound and pin, "target")
            check(pin == self.workers.pin(channel, target), "changed")

        # Reject enabling while pending orders exist or decision ledger is unreadable.
        has_pending_dec, unreadable_dec = self._has_pending_decision_orders(channel, account)
        check(not unreadable_dec and not has_pending_dec, "pending")
        if self.path.exists():
            try:
                with closing(
                    sqlite3.connect(
                        self.ledger_path(channel).as_uri() + "?mode=ro", uri=True, timeout=1
                    )
                ) as db:
                    check(
                        not self._has_open_subaccount_orders(db, channel, target or None), "pending"
                    )
            except Refused:
                raise
            except (OSError, sqlite3.Error):
                raise Refused("pending") from None

        self._forget_probe(channel)
        reference = ""
        issued = 0
        parent_digest = ""
        target_digest = ""
        if bound:
            check(bound[1] == self._target(channel, target), "changed")
            self.targets[channel] = bound
            parent_digest = str(bound[1][0][2])
            target_digest = _target_digest(bound[1])
            try:
                if channel == "live":
                    grant_payload, reference, issued = self._issue_live_grant(
                        target, persistent=True
                    )
                    self.grant = grant_payload
                    self._grant_persistent = True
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
                        and cfg.secret_version
                        == load_dual_channels(self.root, read=False)[channel].secret_version,
                        "changed",
                    )
            except Refused:
                self._disarm(channel, account_id=target)
                raise
            except Exception:
                self._disarm(channel, account_id=target)
                raise Refused("target") from None

        now_ns = time.time_ns()
        rec.update(
            {
                "channel": channel,
                "enabled": True,
                "account_id": target,
                "account_subject": current_subject,
                "secret_version": list(cfg.secret_version) if cfg.secret_version else None,
                "parent_profile_digest": parent_digest,
                "target_digest": target_digest,
                "mode": "persistent",
                "updated_ns": now_ns,
                "operator": operator,
                "reference": reference,
                "issued_ns": issued,
            }
        )
        self._append_audit(
            rec,
            action="enable",
            enabled=True,
            operator=operator,
            reason="operator_enable",
            now_ns=now_ns,
        )
        self._save_auth_store(store)
        self._legacy_temporary_detected[channel] = False
        self._resume_block_reasons[channel] = ()
        self._manual_resume_required[channel] = False
        self.versions[channel] = cfg.secret_version
        self.armed_channels[channel] = True
        if channel == "live":
            self.live_grant_deadline = None
            self._grant_persistent = True
        return {
            "armed": True,
            "authorized": True,
            "executing": True,
            "idempotent": False,
            "mode": "persistent",
            "channel": channel,
            "accountId": target or None,
            "blockReasons": [],
            "simulated": self.simulated,
            "execution_port": DEDICATED_PORTS[channel],
            "market_readonly_port": PORTS[channel],
        }

    def disable_channel_authorization(
        self,
        channel: str,
        *,
        operator: str = "host_setup",
        reason: str = "operator_disable",
    ) -> dict[str, Any]:
        """Idempotently disable persistent trade authorization and immediately block new orders."""
        check(channel in PORTS, "account")
        store = self._load_auth_store()
        rec = store[channel]
        was_enabled = bool(rec["enabled"])
        now_ns = time.time_ns()
        rec.update(
            {
                "channel": channel,
                "enabled": False,
                "mode": "persistent",
                "updated_ns": now_ns,
                "operator": operator,
                "reference": "",
                "issued_ns": 0,
            }
        )
        self._append_audit(
            rec,
            action="disable" if was_enabled else "disable_idempotent",
            enabled=False,
            operator=operator,
            reason=reason,
            now_ns=now_ns,
        )
        self._save_auth_store(store)
        self._legacy_temporary_detected[channel] = False
        self._resume_block_reasons[channel] = ()
        self._manual_resume_required[channel] = False
        self._disarm(channel, account_id=None, revoke_persistent=True)
        return {
            "armed": False,
            "authorized": False,
            "executing": False,
            "idempotent": not was_enabled,
            "mode": "off",
            "channel": channel,
            "accountId": rec["account_id"] or None,
            "blockReasons": ["authorization_disabled"],
        }

    def suspend_channel_execution(
        self,
        channel: str,
        *,
        reason: str = "gateway_not_ready",
        require_manual_resume: bool = False,
    ) -> None:
        """Stop active execution immediately while preserving persistent switch intent."""
        check(channel in PORTS, "account")
        if not self.is_persistent_enabled(channel):
            self._disarm(channel, account_id=None, revoke_persistent=False)
            return
        self._disarm(channel, account_id=None, revoke_persistent=False)
        self._resume_block_reasons[channel] = (reason,)
        self._manual_resume_required[channel] = require_manual_resume

    def arm_channel(
        self,
        channel: str,
        *,
        account: str,
        confirm: str,
        duration_seconds: int = 3600,
        target: str = "",
        persistent: bool = False,
        operator: str = "host_setup",
    ) -> dict[str, Any]:
        if persistent:
            return self.enable_channel_authorization(
                channel,
                account=account,
                confirm=confirm,
                target=target,
                operator=operator,
            )
        check(channel in PORTS, "account")
        check(confirm == channel.upper(), "confirm")
        check(
            type(duration_seconds) is int and 1 <= duration_seconds <= LEGACY_MAX_LIVE_TTL_SECONDS,
            "policy",
        )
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
        recovery = self._probe_disconnects.get(channel)
        self._forget_probe(channel)
        if bound:
            check(bound[1] == self._target(channel, target), "changed")
            if recovery:
                # Only a freshly confirmed, supervised temporary session can
                # start Finance's recover-before-intents loop. Keep the entity
                # off until its independent execution switch is confirmed.
                check(self.workers.requested and pin and not self.simulated, "pending")
                check(
                    not self.is_persistent_enabled(channel) and not self._auth_store_error,
                    "pending",
                )
                check(not any(self._has_pending_decision_orders(channel, account)), "pending")
                with closing(
                    sqlite3.connect(
                        self.ledger_path(channel).as_uri() + "?mode=ro", uri=True, timeout=1
                    )
                ) as db:
                    db.execute("BEGIN")
                    check(self._disconnects(db, channel, target) == recovery, "changed")
                    check(
                        db.execute(
                            "SELECT execution_enabled FROM entity_accounts WHERE account_id=? AND environment=?",
                            (target, channel),
                        ).fetchone()
                        == (0,),
                        "pending",
                    )
                self._recovering[channel] = recovery
            self.targets[channel] = bound
            try:
                if channel == "live":
                    grant_payload, _, _ = self._issue_live_grant(
                        target, persistent=False, duration_seconds=duration_seconds
                    )
                    self.grant = grant_payload
                    self._grant_persistent = False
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
            self._grant_persistent = False
        return {
            "armed": True,
            "channel": channel,
            "simulated": self.simulated,
            "execution_port": DEDICATED_PORTS[channel],
            "market_readonly_port": PORTS[channel],
        }

    def disarm_channel(self, channel: str) -> None:
        """A channel stop or gateway change applies to every entity in this environment."""
        self._disarm(channel, account_id=None, revoke_persistent=False)

    def _disarm(
        self,
        channel: str,
        *,
        account_id: str | None,
        revoke_persistent: bool = False,
    ) -> None:
        check(channel in PORTS, "account")
        if channel in self.workers.executing:
            self.workers.stop(channel)
        self._forget_probe(channel)
        self.targets.pop(channel, None)
        self._recovering.pop(channel, None)
        self.armed_channels[channel] = False
        if channel == "live":
            self.live_grant_deadline = None
            self.grant = None
            self._grant_persistent = False
        if not self.path.exists():
            return
        if channel == "live" and self.coordinator is not None and not revoke_persistent:
            # Drop the coordinator's in-memory temporary grants as well as persisted flags.
            self.coordinator.handle_broker_reconnect(account_id)
            return
        path = self.ledger_path(channel)
        # Disarm just this environment atomically, retaining cash, positions,
        # pending switches, reservations, risk limits and all three stop scopes.
        now = time.time_ns()
        targets = "SELECT account_id FROM entity_accounts WHERE environment=?"
        args: tuple[Any, ...] = (channel,)
        if account_id is not None:
            targets += " AND account_id=?"
            args = (channel, account_id)
        if channel == "live" and self.coordinator is not None and revoke_persistent:
            # Clear coordinator in-memory live grants for this channel before SQL revoke.
            if hasattr(self.coordinator, "risk_engine") and hasattr(
                self.coordinator.risk_engine, "_live_grants"
            ):
                if account_id is not None:
                    self.coordinator.risk_engine._live_grants.pop(account_id, None)
                else:
                    self.coordinator.risk_engine._live_grants.clear()
        try:
            with (
                closing(sqlite3.connect(path.as_uri() + "?mode=rw", uri=True, timeout=5)) as db,
                db,
            ):
                for table in ("entity_accounts", "virtual_sub_accounts"):
                    if _has_table(db, table):
                        db.execute(
                            f"UPDATE {table} SET execution_enabled=0, updated_ns=? "
                            f"WHERE execution_enabled!=0 AND account_id IN ({targets})",
                            (now, *args),
                        )
                if _has_table(db, "subaccount_strategy_bindings"):
                    db.execute(
                        "UPDATE subaccount_strategy_bindings SET execution_mode=CASE "
                        "WHEN switch_state!='steady' THEN 'pausing_old_binding' "
                        "WHEN strategy_id IS NULL THEN 'disabled' ELSE 'signal_only' END, updated_ns=? "
                        f"WHERE execution_mode='execution_enabled' AND account_id IN ({targets})",
                        (now, *args),
                    )
                if channel == "live" and _has_table(db, "entity_live_grants"):
                    if revoke_persistent or not _has_column(db, "entity_live_grants", "persistent"):
                        db.execute(
                            "UPDATE entity_live_grants SET revoked=1, updated_ns=? "
                            f"WHERE revoked=0 AND account_id IN ({targets})",
                            (now, *args),
                        )
                    else:
                        db.execute(
                            "UPDATE entity_live_grants SET revoked=1, updated_ns=? "
                            f"WHERE revoked=0 AND persistent=0 AND account_id IN ({targets})",
                            (now, *args),
                        )
        except sqlite3.Error:
            pass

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
        try:
            with closing(sqlite3.connect(path.as_uri() + "?mode=ro", uri=True, timeout=1)) as db:
                return (
                    db.execute(
                        "SELECT 1 FROM stop_new_orders_fences WHERE scope='global' AND active=1"
                    ).fetchone()
                    is not None
                )
        except sqlite3.Error:
            return True

    def poll(self) -> None:
        if (
            self.live_grant_deadline is not None
            and not self._grant_persistent
            and time.monotonic() >= self.live_grant_deadline
        ):
            bound = self.targets.get("live")
            self._disarm("live", account_id=bound[0] if bound else None)
            self.workers.failures["live"] = "expired"
        for ch, expires in tuple(self.permits.items()):
            if time.monotonic() >= expires:
                self._forget_probe(ch)

        store = self._load_auth_store()
        if self.versions:
            try:
                dual = load_dual_channels(self.root, read=False)
                if self.globally_stopped():
                    dual = {}
            except (OSError, GatewayError, Refused, sqlite3.Error):
                dual = {}
            for ch, version in tuple(self.versions.items()):
                persistent = not self._auth_store_error and store[ch]["enabled"]
                if ch not in dual or dual[ch].secret_version != version:
                    if persistent:
                        reason = "stop_new_orders_active"
                        if ch not in dual:
                            try:
                                raw_dual = load_dual_channels(self.root, read=False)
                            except (OSError, GatewayError, Refused):
                                raw_dual = {}
                            if ch not in raw_dual:
                                reason = "credentials_missing"
                            elif (
                                raw_dual[ch].allowed_account
                                and store[ch]["account_subject"]
                                and subject(raw_dual[ch].allowed_account)
                                != store[ch]["account_subject"]
                            ):
                                reason = "account_identity_changed"
                            elif raw_dual[ch].secret_version != version:
                                reason = "credentials_changed"
                        else:
                            if (
                                dual[ch].allowed_account
                                and store[ch]["account_subject"]
                                and subject(dual[ch].allowed_account)
                                != store[ch]["account_subject"]
                            ):
                                reason = "account_identity_changed"
                            else:
                                reason = "credentials_changed"
                        self.suspend_channel_execution(ch, reason=reason)
                    else:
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
                    if (
                        not probe
                        and persistent
                        and not self.simulated
                        and self._gateway is not None
                        and self._gateway.channel_state(ch) not in ("ready", "external")
                    ):
                        valid = False
                except (OSError, ValueError, sqlite3.Error):
                    valid = False
                if not valid:
                    worker_exited = ch in self.workers.executing and not self.workers.running(ch)
                    self.workers.failures[ch] = "worker_exit" if worker_exited else "changed"
                    if probe:
                        # A stale read-only probe has no execution authority to revoke.
                        self._forget_probe(ch)
                    elif persistent:
                        if worker_exited:
                            self.suspend_channel_execution(
                                ch, reason="worker_exited", require_manual_resume=True
                            )
                        else:
                            self.suspend_channel_execution(ch, reason="strategy_binding_missing")
                            # Re-evaluate exact block reasons immediately.
                            self.verify_before_resume(ch, start_execution=False)
                    else:
                        self._disarm(ch, account_id=self.targets[ch][0])

        # Re-verify any persistently authorized channel that is not currently executing
        # (unless halted due to an unexpected worker crash requiring operator review).
        if not self._auth_store_error:
            for ch in PORTS:
                if (
                    store[ch]["enabled"]
                    and not self.armed_channels[ch]
                    and not self._manual_resume_required[ch]
                ):
                    self.verify_before_resume(ch)

        self.workers.watch()

    def _channel_block_reasons(
        self,
        ch: str,
        rec: dict[str, Any],
        worker_status: dict[str, Any],
    ) -> list[str]:
        if self._auth_store_error:
            return ["authorization_store_unreadable"]
        if not rec["enabled"]:
            reasons: list[str] = []
            if self._legacy_temporary_detected[ch]:
                reasons.append("legacy_temporary_authorization_not_migrated")
            if not self.armed_channels[ch]:
                reasons.append("authorization_disabled")
            return reasons
        if self.armed_channels[ch]:
            return []
        if self._manual_resume_required[ch] and self._resume_block_reasons[ch]:
            return list(self._resume_block_reasons[ch])
        if self._resume_block_reasons[ch]:
            return list(self._resume_block_reasons[ch])
        reasons, _, _, _ = self._evaluate_resume_gates(ch, rec)
        if reasons:
            return reasons
        if worker_status.get("reason") == "worker_exit":
            return ["worker_exited"]
        return []

    def _load_strategy_specs(self) -> dict[str, dict[str, Any]]:
        specs: dict[str, dict[str, Any]] = {}
        candidates = (
            self.path.parent / "strategy-specs.json",
            self.data / "strategies/specs.json",
            self.root / "data/strategies/specs.json",
        )
        for path in candidates:
            if not path.is_file():
                continue
            try:
                loaded = decode(read(path, 2 * 1024 * 1024))
                if isinstance(loaded, dict):
                    for key, value in loaded.items():
                        if isinstance(key, str) and isinstance(value, dict):
                            specs[key] = value
            except (OSError, ValueError, Refused):
                continue
        session_dir = getattr(self.s, "session", None)
        if isinstance(session_dir, Path) and session_dir.is_dir():
            try:
                for plan_file in session_dir.glob("*/plan.json"):
                    if not plan_file.is_file():
                        continue
                    plan = decode(read(plan_file, 1024 * 1024))
                    if isinstance(plan, dict) and isinstance(plan.get("instruments"), dict):
                        digest_key = hashlib.sha256(read(plan_file, 1024 * 1024)).hexdigest()
                        specs.setdefault(digest_key, plan)
                        plan_id = plan.get("strategy_id") or plan.get("id")
                        if isinstance(plan_id, str) and plan_id:
                            specs.setdefault(plan_id, plan)
            except (OSError, ValueError, Refused):
                pass
        return specs

    @staticmethod
    def _extract_binding_target_symbols(
        bindings: list[dict[str, Any]],
        strategy_specs: dict[str, dict[str, Any]],
    ) -> tuple[str, ...]:
        syms: list[str] = []
        for binding in bindings:
            strategy_id = binding.get("strategy_id") or binding.get("plan")
            strategy_version = binding.get("strategy_version") or binding.get("version") or ""
            strategy_digest = binding.get("strategy_digest") or binding.get("digest") or ""
            switch_state = binding.get("switch_state") or binding.get("switch") or "steady"
            if not strategy_id or switch_state == "unbound":
                continue
            spec_key = f"{strategy_id}@{strategy_version}" if strategy_version else str(strategy_id)
            spec = (
                strategy_specs.get(strategy_digest)
                or strategy_specs.get(spec_key)
                or strategy_specs.get(str(strategy_id))
            )
            if not isinstance(spec, dict):
                continue
            raw_inst = spec.get("instruments")
            instruments: dict[str, Any] = raw_inst if isinstance(raw_inst, dict) else spec
            tt_val = instruments.get("trade_targets")
            if isinstance(tt_val, list):
                syms.extend(str(s).strip().upper() for s in tt_val if s)
            target_val = instruments.get("target") or instruments.get("instrument_id")
            if isinstance(target_val, str) and target_val.strip():
                syms.append(target_val.strip().upper())
        return tuple(dict.fromkeys(syms))

    def _broker_contracts(self, channel: str, symbols: list[str]) -> dict:
        """Use the isolated read-only SDK. Never pass an account on the command line."""
        gateway = self._gateway

        def generation():
            cfg = gateway.channel_credentials(channel)
            check(gateway.channel_state(channel) == "ready", "probe")
            slot = gateway.channels[channel]
            check(slot["version"] == cfg.secret_version, "changed")
            return (
                subject(cfg.allowed_account),
                cfg.secret_version,
                slot["started_ns"],
                tuple(symbols),
            ), cfg

        key, cfg = generation()
        cached = self._equity_lookups.get(channel)
        if cached and cached[0] == key and cached[1] > time.monotonic():
            return cached[2]
        self._equity_lookups.pop(channel, None)
        result = subprocess.run(
            [
                self.s.sdk,
                "-I",
                "-B",
                self.s.release / "finance/python/fertile_finance/runtime/accounts/sdk_worker.py",
                "--equity-contracts",
            ],
            input=_encode_json(dict(mode=channel, account=cfg.allowed_account, symbols=symbols)),
            env=self.s.env,
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
            timeout=15,
        )
        check(result.returncode == 0 and len(result.stdout) <= 128 * 1024, "ib_contract")
        response = decode(result.stdout)
        fields(response, "mode", "subject", "contracts")
        check(
            response["mode"] == channel
            and response["subject"] == key[0]
            and generation()[0] == key
            and isinstance(response["contracts"], dict),
            "changed",
        )
        self._equity_lookups[channel] = key, time.monotonic() + 60, response["contracts"]
        return response["contracts"]

    def _load_contract_resolution(
        self,
        channel: str,
        *,
        target_symbols: tuple[str, ...] = (),
        contract_provider: Any = None,
    ) -> tuple[dict[str, list[int]], dict[str, str]]:
        """Auto-resolve contracts from verified Finance ContractCatalog, caches & provider hook (no manual conId needed)."""
        provider = contract_provider if contract_provider is not None else self._contract_provider
        # Replay without a configured channel can still inspect historical route evidence.
        offline_replay = (
            self.s.base[0] == "replay"
            and not self.workers.requested
            and not (self.secrets / CHANNEL_SECRETS[channel]).exists()
        )
        if target_symbols and provider is None and self._gateway is not None and not offline_replay:
            try:
                return broker_equity_routes(
                    target_symbols, lambda names: self._broker_contracts(channel, names)
                )
            except (
                GatewayError,
                Refused,
                OSError,
                ValueError,
                TypeError,
                KeyError,
                subprocess.TimeoutExpired,
            ):
                self._equity_lookups.pop(channel, None)
                return {}, {}
        auto_ids, canonical = resolve_equity_contract_catalog(
            self.root,
            extra_data_dirs=(self.data,),
            contract_provider=provider,
            target_symbols=target_symbols,
        )
        resolved: dict[str, list[int]] = {k: list(v) for k, v in auto_ids.items()}
        for path in (
            self.path.parent / "resolved-contracts.json",
            self.data / "market-radar/resolved-contracts.json",
            self.root / "data/market-radar/resolved-contracts.json",
        ):
            if not path.is_file():
                continue
            try:
                raw = decode(read(path, 2 * 1024 * 1024))
                if isinstance(raw, dict):
                    for sym, val in raw.items():
                        if not isinstance(sym, str):
                            continue
                        key = sym.strip().upper()
                        if isinstance(val, int) and 0 < val < 2**31 - 1:
                            resolved.setdefault(key, []).append(val)
                        elif isinstance(val, list):
                            for cid in val:
                                if isinstance(cid, int) and 0 < cid < 2**31 - 1:
                                    resolved.setdefault(key, []).append(cid)
            except (OSError, ValueError, Refused):
                continue
        route_path = self.workers.routes.get(channel)
        if isinstance(route_path, Path) and route_path.is_file():
            try:
                route_data = decode(read(route_path, 1024 * 1024))
                contracts = route_data.get("contracts") if isinstance(route_data, dict) else None
                if isinstance(contracts, dict):
                    for sym, cid in contracts.items():
                        if isinstance(sym, str) and isinstance(cid, int) and 0 < cid < 2**31 - 1:
                            key = sym.strip().upper()
                            if key not in resolved:
                                resolved[key] = [cid]
                                canonical.setdefault(key, key)
            except (OSError, ValueError, Refused):
                pass
        return {k: sorted(set(v)) for k, v in resolved.items()}, canonical

    def _load_contract_resolver(self, channel: str) -> dict[str, list[int]]:
        resolved, _ = self._load_contract_resolution(channel)
        return resolved

    def _read_channel_bindings(
        self, channel: str, alias: str | None = None
    ) -> list[dict[str, Any]]:
        bindings: list[dict[str, Any]] = []
        if self.path.exists():
            path = self.ledger_path(channel)
            try:
                with closing(
                    sqlite3.connect(path.as_uri() + "?mode=ro", uri=True, timeout=1)
                ) as db:
                    if alias is not None:
                        rows = db.execute(
                            """SELECT s.sub_account_id, b.strategy_id, b.strategy_version,
                                      b.strategy_digest, b.binding_revision, b.switch_state
                               FROM virtual_sub_accounts s
                               JOIN entity_accounts e USING(account_id)
                               LEFT JOIN subaccount_strategy_bindings b USING(account_id, sub_account_id)
                               WHERE e.environment=? AND s.account_id=?
                               ORDER BY s.sub_account_id""",
                            (channel, alias),
                        ).fetchall()
                    else:
                        rows = db.execute(
                            """SELECT s.sub_account_id, b.strategy_id, b.strategy_version,
                                      b.strategy_digest, b.binding_revision, b.switch_state
                               FROM virtual_sub_accounts s
                               JOIN entity_accounts e USING(account_id)
                               LEFT JOIN subaccount_strategy_bindings b USING(account_id, sub_account_id)
                               WHERE e.environment=?
                               ORDER BY s.account_id, s.sub_account_id""",
                            (channel,),
                        ).fetchall()
                    for sub_id, strat_id, strat_ver, strat_dig, rev, switch_state in rows:
                        bindings.append(
                            {
                                "sub_account_id": sub_id,
                                "strategy_id": strat_id,
                                "strategy_version": strat_ver,
                                "strategy_digest": strat_dig,
                                "binding_revision": rev,
                                "switch_state": switch_state,
                            }
                        )
            except sqlite3.Error:
                return []
        return bindings

    def resolve_tradable_targets(
        self,
        channel: str,
        alias: str | None = None,
        *,
        strategy_specs: dict[str, dict[str, Any]] | None = None,
        contract_resolver: dict[str, list[int]] | Any | None = None,
        contract_provider: Any = None,
    ) -> dict[str, Any]:
        """Derive tradable targets and reference inputs purely from bound strategy versions."""
        check(channel in PORTS, "account")
        bindings = self._read_channel_bindings(channel, alias)
        specs = strategy_specs if strategy_specs is not None else self._load_strategy_specs()
        canonical: dict[str, str] | None = None
        if contract_resolver is not None:
            resolver = contract_resolver
        else:
            target_syms = self._extract_binding_target_symbols(bindings, specs)
            resolver, canonical = self._load_contract_resolution(
                channel,
                target_symbols=target_syms,
                contract_provider=contract_provider,
            )
        return resolve_strategy_trade_targets(
            bindings, specs, resolver, canonical_symbols=canonical
        )

    def sync_derived_routes(
        self,
        channel: str,
        alias: str,
        *,
        strategy_specs: dict[str, dict[str, Any]] | None = None,
        contract_resolver: dict[str, list[int]] | Any | None = None,
        contract_provider: Any = None,
    ) -> dict[str, Any]:
        """Auto-generate/update/clear account-routes.v1 from bound strategy versions (no manual conId)."""
        check(channel in PORTS, "account")
        specs = strategy_specs if strategy_specs is not None else self._load_strategy_specs()
        targets = self.resolve_tradable_targets(
            channel,
            alias,
            strategy_specs=specs,
            contract_resolver=contract_resolver,
            contract_provider=contract_provider,
        )
        route_path = self.workers.routes[channel]
        if targets["has_blocked_targets"]:
            block_reasons = sorted(
                {
                    str(t.get("block_reason") or "contract_unresolved")
                    for t in targets["blocked_targets"]
                }
            )
            if route_path.exists():
                route_path.unlink(missing_ok=True)
            return {
                "status": "blocked",
                "contracts": {},
                "blocked_targets": targets["blocked_targets"],
                "block_reasons": block_reasons,
                "reference_inputs": targets["reference_input_symbols"],
            }
        matched_specs = bool(targets["trade_targets"] or targets["reference_inputs"])
        if matched_specs:
            approved: dict[str, int] = {}
            unqualified: list[dict[str, Any]] = []
            for t in targets["trade_targets"]:
                if not (t.get("order_allowed") and isinstance(t.get("con_id"), int)):
                    continue
                route_sym = str(t.get("route_symbol") or t["symbol"]).strip().upper()
                ticker, dot, venue = route_sym.partition(".")
                if (
                    not dot
                    or venue not in ALLOWED_EQUITY_VENUES
                    or not re.fullmatch(r"[A-Z][A-Z0-9-]{0,15}", ticker)
                    or not cash_candidate(ticker)
                ):
                    unqualified.append(
                        {**t, "order_allowed": False, "block_reason": "contract_unresolved"}
                    )
                    continue
                approved[route_sym] = int(t["con_id"])
            if unqualified:
                if route_path.exists():
                    route_path.unlink(missing_ok=True)
                return {
                    "status": "blocked",
                    "contracts": {},
                    "blocked_targets": unqualified,
                    "block_reasons": ["contract_unresolved"],
                    "reference_inputs": targets["reference_input_symbols"],
                }
            if not approved:
                if route_path.exists():
                    route_path.unlink(missing_ok=True)
                return {
                    "status": "cleared",
                    "contracts": {},
                    "blocked_targets": [],
                    "block_reasons": [],
                    "reference_inputs": targets["reference_input_symbols"],
                }
            if not self.workers.grant.exists():
                return {
                    "status": "quote_grant_missing",
                    "contracts": approved,
                    "blocked_targets": [],
                    "block_reasons": ["quote_grant"],
                    "reference_inputs": targets["reference_input_symbols"],
                }
            route_sha = self.workers.save_derived(channel, alias, approved)
            return {
                "status": "synced",
                "contracts": approved,
                "route_sha256": route_sha,
                "route_path": str(route_path),
                "blocked_targets": [],
                "block_reasons": [],
                "reference_inputs": targets["reference_input_symbols"],
            }
        # If specs exist on host but entity has zero active strategy bindings, clear stale derived route.
        if specs and route_path.exists():
            route_path.unlink(missing_ok=True)
            return {
                "status": "cleared",
                "contracts": {},
                "blocked_targets": [],
                "block_reasons": [],
                "reference_inputs": [],
            }
        return {
            "status": "legacy_preserved",
            "contracts": {},
            "blocked_targets": [],
            "block_reasons": [],
            "reference_inputs": [],
        }

    def summary(self) -> dict[str, Any]:
        self.poll()
        self._detect_legacy_temporary_grants()
        store = self._load_auth_store()
        try:
            dual = load_dual_channels(self.root, read=False)
        except GatewayError:
            dual = {}
        strategy_specs = self._load_strategy_specs()
        result = {}
        for ch in PORTS:
            counts = (0, 0, 0)
            entities = []
            entity_targets_map: dict[str, Any] = {}
            channel_bindings: list[dict[str, Any]] = []
            pre_bindings = self._read_channel_bindings(ch)
            target_syms = self._extract_binding_target_symbols(pre_bindings, strategy_specs)
            contract_resolver, canonical_symbols = self._load_contract_resolution(
                ch, target_symbols=target_syms
            )
            ledger_read_failed = False
            if self.path.exists():
                path = self.ledger_path(ch)
                try:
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
                            channel_bindings.extend(children)
                            entity_targets_map[alias] = resolve_strategy_trade_targets(
                                children,
                                strategy_specs,
                                contract_resolver,
                                canonical_symbols=canonical_symbols,
                            )
                            if strategy_specs:
                                try:
                                    self.sync_derived_routes(
                                        ch,
                                        alias,
                                        strategy_specs=strategy_specs,
                                    )
                                except (Refused, OSError, ValueError, sqlite3.Error):
                                    pass
                            entities.append(
                                dict(
                                    id=alias,
                                    enabled=bool(enabled),
                                    children=children,
                                )
                            )
                except sqlite3.Error:
                    ledger_read_failed = True
                    counts = (0, 0, 0)
                    entities = []
                    entity_targets_map = {}
                    channel_bindings = []
            channel_targets = resolve_strategy_trade_targets(
                channel_bindings,
                strategy_specs,
                contract_resolver,
                canonical_symbols=canonical_symbols,
            )
            rec = store[ch]
            worker_status = self.workers.status(ch)
            auth_enabled = bool(not self._auth_store_error and rec["enabled"])
            block_reasons = self._channel_block_reasons(ch, rec, worker_status)
            if ledger_read_failed and "ledger_unreadable" not in block_reasons:
                block_reasons = [*block_reasons, "ledger_unreadable"]
            executing = bool(
                self.armed_channels[ch]
                and (not self.workers.requested or worker_status.get("mode") == "execute")
            )
            if executing:
                execution_state = "executing"
            elif auth_enabled or self._auth_store_error:
                execution_state = "blocked"
            elif worker_status.get("mode") == "watch":
                execution_state = "watching"
            else:
                execution_state = "stopped"
            updated_ns = rec["updated_ns"] if rec["updated_ns"] > 0 else None
            result[ch] = {
                "entities": entities,
                "tradableTargets": channel_targets,
                "entityTradableTargets": entity_targets_map,
                "worker": worker_status,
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
                    if ch == "live"
                    and self.live_grant_deadline is not None
                    and not self._grant_persistent
                    else None
                ),
                "marketReadOnlyPort": PORTS[ch],
                "probed": time.monotonic() < self.permits.get(ch, 0),
                "simulated": self.simulated,
                "subAccountCount": counts[0],
                "quarantinedSymbols": counts[1],
                "activeFences": counts[2],
                "authorizationEnabled": auth_enabled,
                "authorizationMode": "persistent" if auth_enabled else "off",
                "authorizationAccountId": rec["account_id"] or None,
                "authorizationUpdatedAt": _format_utc_ns(updated_ns),
                "authorizationUpdatedNs": updated_ns,
                "legacyTemporaryDetected": bool(self._legacy_temporary_detected[ch]),
                "executionState": execution_state,
                "executing": executing,
                "blockReasons": block_reasons,
            }
        return result

    @staticmethod
    def _normalize_pending_binding(entry: Any) -> dict[str, Any] | None:
        if not isinstance(entry, dict):
            return None
        acct_ref = str(entry.get("account_ref") or entry.get("account_id") or "").strip()
        strat_id = str(entry.get("strategy_id") or entry.get("strategy") or "").strip()
        if not acct_ref or not strat_id:
            return None
        env = str(entry.get("environment") or "paper").strip().lower()
        if env not in ("paper", "live"):
            env = "paper"
        sub_id = str(entry.get("sub_account_id") or "sub_default").strip() or "sub_default"
        strat_ver = str(entry.get("strategy_version") or entry.get("version") or "v1")
        item: dict[str, Any] = {
            "status": "pending_broker_association",
            "account_id": acct_ref,
            "account_ref": acct_ref,
            "environment": env,
            "currency": str(entry.get("currency") or "USD").strip().upper() or "USD",
            "sub_account_id": sub_id,
            "strategy": strat_id,
            "version": strat_ver,
            "strategy_id": strat_id,
            "strategy_version": strat_ver,
            "strategy_digest": str(entry.get("strategy_digest") or ""),
            "binding_revision": int(entry.get("binding_revision") or 1),
            "switch_state": str(entry.get("switch_state") or "steady"),
            "allocated_capital": str(entry.get("allocated_capital") or "0"),
            "execution_mode": "signal_only",
            "execution_enabled": False,
            "capital_verification": "pending_broker_verification",
        }
        if entry.get("risk_profile_id"):
            item["risk_profile_id"] = str(entry["risk_profile_id"])
        if entry.get("risk_profile_version") is not None:
            item["risk_profile_version"] = int(entry["risk_profile_version"])
        if entry.get("risk_profile_digest"):
            item["risk_profile_digest"] = str(entry["risk_profile_digest"])
        return item

    def _load_risk_store(self) -> dict[str, Any]:
        if not os.path.lexists(self.risk_store_path):
            return {"risk_rules": {}, "risk_limits": {}}
        loaded = decode(read(self.risk_store_path, 256 * 1024))
        rules = loaded.get("risk_rules")
        limits = loaded.get("risk_limits")
        return {
            "risk_rules": dict(rules) if isinstance(rules, dict) else {},
            "risk_limits": dict(limits) if isinstance(limits, dict) else {},
        }

    def _load_pending_bindings_store(self) -> list[dict[str, Any]]:
        if not os.path.lexists(self.pending_bindings_path):
            return []
        loaded = decode(read(self.pending_bindings_path, 256 * 1024))
        raw_bindings = loaded.get("bindings")
        if not isinstance(raw_bindings, list):
            return []
        items: list[dict[str, Any]] = []
        for entry in raw_bindings:
            norm = self._normalize_pending_binding(entry)
            if norm is not None:
                items.append(norm)
        return items

    def _save_pending_bindings_store(self, bindings: list[dict[str, Any]]) -> None:
        private_dir(self.pending_bindings_path.parent)
        write(
            self.pending_bindings_path,
            _encode_json(
                {
                    "schema": PENDING_BINDINGS_SCHEMA,
                    "bindings": bindings,
                    "updated_ns": time.time_ns(),
                }
            ),
        )

    def inspect_business_ledger(self) -> dict[str, Any]:
        """Read-only inspection of the Finance-owned subaccounts.sqlite3 ledger.

        The host NEVER creates simplified tables or fabricates verified capital rows.
        Corrupt, unreadable, or schema-incompatible ledgers are explicitly surfaced.
        """
        if not os.path.lexists(self.path):
            return {
                "present": False,
                "healthy": True,
                "status": "not_initialized",
                "error": None,
                "missing_tables": [],
                "missing_columns": {},
                "entity_count": 0,
                "subaccount_count": 0,
                "binding_count": 0,
                "bindings": [],
                "entities": {},
                "subaccount_keys": [],
                "unsafe_execution_rows": [],
            }
        try:
            with closing(
                sqlite3.connect(self.path.as_uri() + "?mode=ro", uri=True, timeout=1)
            ) as db:
                qc_row = db.execute("PRAGMA quick_check(1)").fetchone()
                if qc_row is None or str(qc_row[0]).lower() != "ok":
                    return {
                        "present": True,
                        "healthy": False,
                        "status": "business_ledger_unavailable",
                        "error": f"integrity_check_failed:{qc_row[0] if qc_row else 'empty'}",
                        "missing_tables": [],
                        "missing_columns": {},
                        "entity_count": 0,
                        "subaccount_count": 0,
                        "binding_count": 0,
                        "bindings": [],
                        "entities": {},
                        "subaccount_keys": [],
                        "unsafe_execution_rows": [],
                    }
                required_tables = (
                    ("entity_accounts", FINANCE_ENTITY_REQUIRED_COLUMNS),
                    ("virtual_sub_accounts", FINANCE_SUBACCOUNT_REQUIRED_COLUMNS),
                    ("subaccount_strategy_bindings", FINANCE_BINDING_REQUIRED_COLUMNS),
                )
                missing_tables = [name for name, _ in required_tables if not _has_table(db, name)]
                if missing_tables:
                    return {
                        "present": True,
                        "healthy": False,
                        "status": "ledger_schema_incompatible",
                        "error": f"missing_tables:{','.join(missing_tables)}",
                        "missing_tables": missing_tables,
                        "missing_columns": {},
                        "entity_count": 0,
                        "subaccount_count": 0,
                        "binding_count": 0,
                        "bindings": [],
                        "entities": {},
                        "subaccount_keys": [],
                        "unsafe_execution_rows": [],
                    }
                missing_columns: dict[str, list[str]] = {}
                for table_name, required_cols in required_tables:
                    actual_cols = {
                        str(row[1]) for row in db.execute(f"PRAGMA table_info({table_name})")
                    }
                    missing = sorted(required_cols - actual_cols)
                    if missing:
                        missing_columns[table_name] = missing
                if missing_columns:
                    summary = ";".join(
                        f"{tbl}:{'/'.join(cols)}" for tbl, cols in sorted(missing_columns.items())
                    )
                    return {
                        "present": True,
                        "healthy": False,
                        "status": "ledger_schema_incompatible",
                        "error": f"missing_columns:{summary}",
                        "missing_tables": [],
                        "missing_columns": missing_columns,
                        "entity_count": 0,
                        "subaccount_count": 0,
                        "binding_count": 0,
                        "bindings": [],
                        "entities": {},
                        "subaccount_keys": [],
                        "unsafe_execution_rows": [],
                    }

                has_broker_snap = _has_table(db, "entity_broker_snapshots")
                funding_map: dict[str, bool] = {}
                if has_broker_snap and _has_column(
                    db, "entity_broker_snapshots", "funding_verified"
                ):
                    for aid, verified in db.execute(
                        "SELECT account_id, funding_verified FROM entity_broker_snapshots"
                    ).fetchall():
                        funding_map[str(aid)] = bool(verified)

                entities: dict[str, dict[str, Any]] = {}
                unsafe_rows: list[str] = []
                for (
                    acct_id,
                    env,
                    currency,
                    verified_cap,
                    ent_exec,
                    reconciled,
                ) in db.execute(
                    """SELECT account_id, environment, currency, verified_capital,
                              execution_enabled, reconciliation_clean
                       FROM entity_accounts
                       ORDER BY environment, account_id"""
                ).fetchall():
                    aid_s = str(acct_id)
                    entities[aid_s] = {
                        "account_id": aid_s,
                        "environment": str(env),
                        "currency": str(currency or "USD"),
                        "verified_capital": str(verified_cap),
                        "execution_enabled": bool(ent_exec),
                        "reconciliation_clean": bool(reconciled),
                        "funding_verified": funding_map.get(aid_s, False),
                    }
                    if int(ent_exec or 0) != 0:
                        unsafe_rows.append(f"entity:{aid_s}:execution_enabled")

                subaccount_keys: list[tuple[str, str]] = []
                for acct_id, sub_id, sub_exec in db.execute(
                    """SELECT account_id, sub_account_id, execution_enabled
                       FROM virtual_sub_accounts
                       ORDER BY account_id, sub_account_id"""
                ).fetchall():
                    subaccount_keys.append((str(acct_id), str(sub_id)))
                    if int(sub_exec or 0) != 0:
                        unsafe_rows.append(f"subaccount:{acct_id}/{sub_id}:execution_enabled")

                bindings: list[dict[str, Any]] = []
                rows = db.execute(
                    """SELECT e.account_id, e.environment, e.currency,
                              s.sub_account_id, s.allocated_capital,
                              s.risk_profile_id, s.risk_profile_version, s.risk_profile_digest,
                              b.strategy_id, b.strategy_version, b.strategy_digest,
                              b.binding_revision, b.switch_state, b.execution_mode
                       FROM virtual_sub_accounts s
                       JOIN entity_accounts e USING(account_id)
                       LEFT JOIN subaccount_strategy_bindings b
                         USING(account_id, sub_account_id)
                       ORDER BY e.environment, e.account_id, s.sub_account_id"""
                ).fetchall()
                for (
                    acct_id,
                    env,
                    currency,
                    sub_id,
                    alloc,
                    rp_id,
                    rp_ver,
                    rp_dig,
                    strat_id,
                    strat_ver,
                    strat_dig,
                    bind_rev,
                    switch_state,
                    exec_mode,
                ) in rows:
                    if str(exec_mode or "") == "execution_enabled":
                        unsafe_rows.append(f"binding:{acct_id}/{sub_id}:execution_enabled")
                    if not strat_id:
                        continue
                    item: dict[str, Any] = {
                        "status": "associated_in_ledger",
                        "account_id": str(acct_id),
                        "account_ref": str(acct_id),
                        "environment": str(env),
                        "currency": str(currency or "USD"),
                        "sub_account_id": str(sub_id),
                        "strategy": str(strat_id),
                        "version": str(strat_ver or ""),
                        "strategy_id": str(strat_id),
                        "strategy_version": str(strat_ver or ""),
                        "strategy_digest": str(strat_dig or ""),
                        "binding_revision": int(bind_rev or 1),
                        "switch_state": str(switch_state or "steady"),
                        "allocated_capital": str(alloc or "0"),
                        "execution_mode": "signal_only",
                        "execution_enabled": False,
                    }
                    if rp_id:
                        item["risk_profile_id"] = str(rp_id)
                    if rp_ver is not None:
                        item["risk_profile_version"] = int(rp_ver)
                    if rp_dig:
                        item["risk_profile_digest"] = str(rp_dig)
                    bindings.append(item)

                return {
                    "present": True,
                    "healthy": True,
                    "status": "ready",
                    "error": None,
                    "missing_tables": [],
                    "missing_columns": {},
                    "entity_count": len(entities),
                    "subaccount_count": len(subaccount_keys),
                    "binding_count": len(bindings),
                    "bindings": bindings,
                    "entities": entities,
                    "subaccount_keys": subaccount_keys,
                    "unsafe_execution_rows": unsafe_rows,
                }
        except (sqlite3.Error, OSError) as exc:
            return {
                "present": True,
                "healthy": False,
                "status": "business_ledger_unavailable",
                "error": f"{type(exc).__name__}:{exc}",
                "missing_tables": [],
                "missing_columns": {},
                "entity_count": 0,
                "subaccount_count": 0,
                "binding_count": 0,
                "bindings": [],
                "entities": {},
                "subaccount_keys": [],
                "unsafe_execution_rows": [],
            }

    def export_business_risk_and_bindings(self) -> dict[str, Any]:
        """Read authoritative risk rules/limits and neutral-ref strategy bindings from Finance ledger and pending host store."""
        risk_data = self._load_risk_store()
        risk_rules: dict[str, Any] = dict(risk_data["risk_rules"])
        risk_limits: dict[str, Any] = dict(risk_data["risk_limits"])
        ledger = self.inspect_business_ledger()
        pending_bindings = self._load_pending_bindings_store()

        ledger_bindings: list[dict[str, Any]] = (
            list(ledger["bindings"]) if (ledger["present"] and ledger["healthy"]) else []
        )
        seen_keys: set[tuple[str, str]] = {
            (str(b["account_ref"]), str(b["sub_account_id"])) for b in ledger_bindings
        }
        bindings: list[dict[str, Any]] = list(ledger_bindings)
        pending_unassociated: list[dict[str, Any]] = []
        for entry in pending_bindings:
            key = (str(entry["account_ref"]), str(entry["sub_account_id"]))
            if key not in seen_keys:
                bindings.append(dict(entry))
                pending_unassociated.append(dict(entry))
                seen_keys.add(key)

        return {
            "risk_rules": risk_rules,
            "risk_limits": risk_limits,
            "strategy_bindings": bindings,
            "ledger_bindings": ledger_bindings,
            "pending_bindings": pending_unassociated,
            "pending_association_count": len(pending_unassociated),
            "risk_store_present": os.path.lexists(self.risk_store_path),
            "pending_bindings_store_present": os.path.lexists(self.pending_bindings_path),
            "subaccounts_db_present": bool(ledger["present"]),
            "ledger_healthy": bool(ledger["healthy"]),
            "ledger_status": str(ledger["status"]),
            "ledger_error": ledger["error"],
            "ledger_entity_count": int(ledger["entity_count"]),
            "ledger_subaccount_count": int(ledger["subaccount_count"]),
            "ledger_unsafe_execution_rows": list(ledger["unsafe_execution_rows"]),
        }

    def apply_business_risk_and_bindings(
        self,
        *,
        risk_rules: dict[str, Any] | None = None,
        risk_limits: dict[str, Any] | None = None,
        strategy_bindings: list[dict[str, Any]] | None = None,
    ) -> dict[str, Any]:
        """Persist risk policies and pending restored bindings without creating or raw-mutating subaccounts.sqlite3.

        Finance SubAccountCoordinator is the SOLE owner of subaccounts.sqlite3 DDL and entity capital rows.
        Restored strategy bindings remain in protected pending-restored-bindings.json (status=pending_broker_association,
        execution_mode=signal_only, execution_enabled=False) until Finance completes broker onboarding and capital verification.
        """
        ledger = self.inspect_business_ledger()
        if ledger["present"] and not ledger["healthy"]:
            raise Refused(
                str(ledger["status"]),
                details=[
                    {
                        "field": "subaccounts.sqlite3",
                        "label": "业务账户账本",
                        "reason": (
                            f"本机业务账本不可用或结构不兼容（{ledger['status']}: "
                            f"{ledger['error']}），已拒绝导入业务风控与策略绑定。"
                        ),
                        "suggestion": "请核对或修复由 Finance 建立的 subaccounts.sqlite3 后重试。",
                    }
                ],
                current_state={
                    "ledger_status": ledger["status"],
                    "ledger_error": ledger["error"],
                },
            )

        private_dir(self.path.parent)
        current_risk = self._load_risk_store()
        new_rules = dict(current_risk["risk_rules"]) if risk_rules is None else dict(risk_rules)
        new_limits = dict(current_risk["risk_limits"]) if risk_limits is None else dict(risk_limits)
        write(
            self.risk_store_path,
            _encode_json(
                {
                    "schema": "fertile-risk-policies.v1",
                    "risk_rules": new_rules,
                    "risk_limits": new_limits,
                    "updated_ns": time.time_ns(),
                }
            ),
        )
        written_bindings = 0
        if strategy_bindings is not None:
            normalized: list[dict[str, Any]] = []
            seen: set[tuple[str, str]] = set()
            for entry in strategy_bindings:
                item = self._normalize_pending_binding(entry)
                if item is None:
                    continue
                key = (str(item["account_ref"]), str(item["sub_account_id"]))
                if key in seen:
                    normalized = [
                        existing
                        for existing in normalized
                        if (str(existing["account_ref"]), str(existing["sub_account_id"])) != key
                    ]
                seen.add(key)
                normalized.append(item)
            self._save_pending_bindings_store(normalized)
            written_bindings = len(normalized)
        return {
            "risk_rules": new_rules,
            "risk_limits": new_limits,
            "strategy_bindings_written": written_bindings,
            "pending_association_count": written_bindings,
            "ledger_status": str(ledger["status"]),
            "subaccounts_db_created_by_host": False,
        }

    def update_risk_policies(
        self,
        *,
        risk_rules: dict[str, Any] | None = None,
        risk_limits: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        """Authoritative business entry point for updating host risk rules & limits."""
        return self.apply_business_risk_and_bindings(risk_rules=risk_rules, risk_limits=risk_limits)

    def upsert_strategy_binding(
        self,
        *,
        account_ref: str,
        environment: str,
        sub_account_id: str,
        strategy_id: str,
        strategy_version: str,
        strategy_digest: str = "",
        binding_revision: int = 1,
        allocated_capital: str = "0",
        currency: str = "USD",
        risk_profile_id: str | None = None,
        risk_profile_version: int | None = None,
        risk_profile_digest: str | None = None,
        switch_state: str = "steady",
    ) -> dict[str, Any]:
        """Authoritative business entry point for staging a neutral-ref strategy binding awaiting broker association."""
        existing = self._load_pending_bindings_store()
        updated = [
            item
            for item in existing
            if (str(item["account_ref"]), str(item["sub_account_id"]))
            != (account_ref.strip(), sub_account_id.strip() or "sub_default")
        ]
        updated.append(
            {
                "account_ref": account_ref,
                "environment": environment,
                "currency": currency,
                "sub_account_id": sub_account_id,
                "strategy_id": strategy_id,
                "strategy_version": strategy_version,
                "strategy_digest": strategy_digest,
                "binding_revision": binding_revision,
                "allocated_capital": allocated_capital,
                "risk_profile_id": risk_profile_id,
                "risk_profile_version": risk_profile_version,
                "risk_profile_digest": risk_profile_digest,
                "switch_state": switch_state,
            }
        )
        return self.apply_business_risk_and_bindings(strategy_bindings=updated)
