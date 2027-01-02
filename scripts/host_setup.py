"""Opt-in local administration. Runs only as the unprivileged deployment owner."""

from collections import deque
from contextlib import nullcontext
import hashlib
import hmac
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import math
import os
from pathlib import Path
import secrets
import signal
import socket
import sys
import threading
import time

sys.path.insert(0, str(Path(__file__).resolve().parent))
from host_config import (
    Config,
    Refused,
    admin_token,
    check,
    decode,
    exclusive,
    fields,
    initialize,
    private_dir,
    read,
    write,
)
from host_drive import (
    Drive,
    export_migration_rclone_json,
    folder_id,
    import_rclone_payload,
    profile,
)
from host_migration import MigrationManager
from host_strategy import Strategy
from host_gateway import ManagedGateway
from host_onboarding import Onboarding
from host_holder import holder_service, remove_credential
from host_smtp import MailSetup
from ibkr_config import load_ibkr
from runtime_root import read_settings


from host_research import ACTIONS as RESEARCH_ACTIONS, Manager as ResearchManager

RESOURCES = Path(__file__).resolve().parents[1] / "deploy/setup"
STATIC = {
    "/": ("index.html", "text/html"),
    "/research.js": ("research.js", "text/javascript"),
    "/setup.js": ("setup.js", "text/javascript"),
    "/setup.css": ("setup.css", "text/css"),
}
PORT = 8091
DEFAULT_SESSION_TTL_SECONDS = 3600
MIN_SESSION_TTL_SECONDS = 1
MAX_SESSION_TTL_SECONDS = 86400
BACKGROUND_POLL_HEADER = "X-Fertile-Background-Poll"
USER_ACTION_HEADER = "X-Fertile-User-Action"
SESSION_EXPIRES_IN_HEADER = "X-Admin-Session-Expires-In"
PASSIVE_ACTIONS = frozenset({"status", "research-status"})
# These are the only action names eligible for the local service journal.
AUDITED = frozenset(
    {
        *RESEARCH_ACTIONS,
        "ibkr",
        "ibkr-channel",
        "probe-channel",
        "enable-channel-authorization",
        "disable-channel-authorization",
        "arm-channel-orders",
        "stop-channel-orders",
        "login-channel-gateway",
        "stop-channel-gateway",
        "stop-new-orders",
        "production",
        "market-intent",
        "market-permission",
        "drive-discover",
        "drive-export",
        "drive-confirm-root",
        "migration-probe",
        "drive-migration-preflight",
        "drive-migration-status",
        "age-bind",
        "age-rotate",
        "age-unlock-preview",
        "age-unlock-apply",
        "age-retry-sync",
        "plain-config-save",
        "takeover-verify",
        "catalog-restore",
        "catalog-sync",
        "external-source-toggle",
        "migrate-history-plaintext",
        "theta",
        "remove-credential",
        "drive",
        "library",
        "databento",
        "backup",
        "restore",
        "strategy-source",
        "login-gateway",
        "retry-gateway",
        "stop-gateway",
        "pull",
        "select",
        "sdk",
        "start",
        "stop",
        "probe",
        "orders",
        "stop-orders",
        "reconcile",
    }
)

MIGRATION_BLOCKING_STATES = frozenset(
    {
        "pending_unlock",
        "pending_unlock_direct_restore",
        "ready_direct_restore",
        "pending_unlock_no_snapshot",
        "preview_only_old_writer_active",
        "stale_plan_re_preflight_required",
        "pending_recovery",
        "migrating",
        "conflict",
        "blocked",
    }
)

MIGRATION_LOCK_ALLOWED_ACTIONS = frozenset(
    {
        # Read-only status / preflight / probe / preview queries
        "status",
        "research-status",
        "research-preflight",
        "drive-migration-preflight",
        "drive-migration-status",
        "takeover-verify",
        "migration-probe",
        "market-availability",
        "source-switch-preview",
        "list",
        "preview",
        "drive-export",
        # Reconnect / repair Drive connection or confirm root
        "drive",
        "drive-discover",
        "drive-confirm-root",
        # Unlock & migration entrypoints
        "age-unlock-preview",
        "age-unlock-apply",
        "restore",
        # Safe read-only / shutdown / disarm controls
        "logout",
        "disable-channel-authorization",
        "stop-new-orders",
        "stop-channel-orders",
        "stop-channel-gateway",
        "stop-gateway",
        "stop-orders",
        "stop",
        "research-disable",
    }
)


def digest(value):
    return hashlib.sha256(value.encode()).digest()


def parse_session_ttl(raw):
    if isinstance(raw, bool):
        raise Refused("invalid")
    if isinstance(raw, int):
        value = raw
    elif isinstance(raw, str):
        stripped = raw.strip()
        check(stripped.isascii() and stripped.isdigit(), "invalid")
        value = int(stripped)
    else:
        raise Refused("invalid")
    check(MIN_SESSION_TTL_SECONDS <= value <= MAX_SESSION_TTL_SECONDS, "invalid")
    return value


def resolve_session_ttl(root, session_ttl=None):
    if session_ttl is not None:
        return parse_session_ttl(session_ttl)
    env_raw = os.environ.get("HOST_SETUP_SESSION_TTL_SECONDS")
    if env_raw is not None and env_raw.strip() != "":
        return parse_session_ttl(env_raw)
    runtime = read_settings(root / "config/runtime.env")
    runtime_raw = runtime.get("WEB_ADMIN_SESSION_TTL_SECONDS")
    if runtime_raw is not None and runtime_raw.strip() != "":
        return parse_session_ttl(runtime_raw)
    return DEFAULT_SESSION_TTL_SECONDS


def is_background_poll(headers):
    for value in headers.get_all(BACKGROUND_POLL_HEADER) or ():
        if value.strip().lower() not in ("", "0", "false"):
            return True
    return False


def has_explicit_user_action(headers):
    if is_background_poll(headers):
        return False
    values = headers.get_all(USER_ACTION_HEADER) or ()
    return len(values) == 1 and values[0].strip().lower() in ("1", "true")


class Console:
    def __init__(self, root, release, *, session_ttl=None, clock=None):
        self.config = Config(root)
        self.mail = MailSetup(self.config)
        self.root = root
        self.drive = Drive(self.config)
        self.strategy = Strategy(self.config, release)
        self.gateway = ManagedGateway(self.strategy)
        self.strategy.subaccounts.attach_gateway(self.gateway)
        self.onboarding = Onboarding(self)
        self.lock = threading.Lock()
        self.auth_lock = threading.Lock()
        self._clock = clock
        self.session_ttl = resolve_session_ttl(root, session_ttl)
        self.sessions = {}
        self.failures = deque(maxlen=8)
        self.ticket = None
        self.channel_probes = {}
        self.closing = False
        self.key = self.current_key()
        self.research_manager = ResearchManager(self.config, release)
        self.production = None
        if (self.config.directory / "production.enabled").exists():
            from production_service import Production

            self.production = Production(self)
        self.migration = MigrationManager(self)
        if not self._drive_migration_write_blocked():
            self.migration.auto_retry_pending_sync()

    def _drive_migration_state(self):
        path = self.config.directory / "fresh-host-migration.json"
        if not path.is_file():
            return None
        try:
            doc = decode(read(path, 256 * 1024))
            return (
                doc
                if isinstance(doc, dict)
                else {"state": "blocked", "business_writes_allowed": False}
            )
        except Exception:
            return {"state": "blocked", "business_writes_allowed": False}

    def _drive_migration_write_blocked(self):
        if (self.config.directory / "drive-upgrade-paused.json").is_file():
            return True
        state = self._drive_migration_state()
        if state is None:
            return False
        state_name = str(state.get("state", ""))
        if state_name in MIGRATION_BLOCKING_STATES:
            return True
        return (
            state.get("business_writes_allowed") is False
            and state_name != "ready_to_initialize_empty"
        )

    def _check_migration_write_allowed(self, action):
        if action in MIGRATION_LOCK_ALLOWED_ACTIONS:
            return
        if not self._drive_migration_write_blocked():
            return
        state = self._drive_migration_state() or {}
        state_name = str(state.get("state", "pending_unlock"))
        raise Refused(
            "migration_unlock_required",
            details=[
                {
                    "field": "drive_migration",
                    "label": "远端接管与格式迁移锁",
                    "reason": (
                        f"当前主机处于待接管/待解锁状态（{state_name}），"
                        f"完成解锁与远端格式迁移前禁止执行业务写入或配置同步（{action}）。"
                    ),
                    "suggestion": "请先在「备份与恢复」完成 age 私钥解锁与逐版格式迁移后再保存配置。",
                }
            ],
            current_state={
                "migration_state": state_name,
                "business_writes_allowed": False,
                "blocked_action": action,
            },
        )

    def _auto_sync_migration(self, reason, *, revoked=None):
        """Trigger immediate incremental age + plain sync after any eligible mutation."""
        if self._drive_migration_write_blocked():
            return {"synced": False, "state": "blocked_migration_unlock_required"}
        if revoked or (self.drive.path.exists() and self.migration.load_state().get("recipient")):
            return self.migration.sync_after_mutation(reason, revoked=revoked)
        return None

    def _migrate_history_and_sync(self, **kwargs):
        if self.production is None or self.production.manual:
            raise Refused("production")
        result = self.production.migrate_legacy_history(**kwargs)
        if not result.get("switched"):
            return result
        # Once the verified folder is active, capture exactly that configuration.
        # Never copy history again on a network retry. The pending batch is durable.
        try:
            sync = self._auto_sync_migration("history-plaintext-switch") or {
                "synced": False,
                "state": "recipient_unbound",
            }
        except Refused as exc:
            sync = {
                "synced": False,
                "state": "conflict" if exc.code == "remote_conflict" else "failed",
            }
        return {**result, "config_sync": {"synced": sync["synced"], "state": sync["state"]}}

    def _now(self):
        return self._clock() if self._clock is not None else time.monotonic()

    def current_key(self):
        check(read(self.config.directory / "host-setup.enabled") == b"primary-v1\n", "admin")
        return digest(admin_token(self.config.directory))

    def verify_key(self, hashed, now):
        # The login and confirmation endpoints share a single attempt budget.
        check(len(self.failures) < 8 or now - self.failures[0] >= 60, "rate")
        if not hmac.compare_digest(hashed, self.key):
            self.failures.append(now)
            raise Refused("auth")
        self.failures.clear()

    def authenticate(self, action, token, *, renew=False):
        with self.auth_lock:
            try:
                current = self.current_key()
            except Exception:
                self.sessions.clear()
                raise
            if not hmac.compare_digest(self.key, current):
                self.sessions.clear()
                raise Refused("auth")
            now = self._now()
            self.sessions = {s: t for s, t in self.sessions.items() if t > now}
            hashed = digest(token)
            if action == "login":
                self.verify_key(hashed, now)
                session = secrets.token_urlsafe(32)
                if len(self.sessions) >= 8:
                    self.sessions.pop(next(iter(self.sessions)))
                self.sessions[digest(session)] = now + self.session_ttl
                return session
            check(hashed in self.sessions, "auth")
            if action == "logout":
                self.sessions.pop(hashed)
            elif action == "renew" or renew:
                self.sessions[hashed] = now + self.session_ttl
            return ""

    def session_expires_in(self, token):
        with self.auth_lock:
            now = self._now()
            self.sessions = {s: t for s, t in self.sessions.items() if t > now}
            expires_at = self.sessions.get(digest(token))
            if expires_at is None:
                return None
            return max(1, math.ceil(expires_at - now))

    def status(self, session=""):
        files = self.config.available()
        mode = None
        market = self.config.market_channel
        legacy_mode = None
        if files["ibkr"]:
            try:
                read(self.config.ib, 8192)
                legacy_mode = load_ibkr(self.root, read=False).mode
            except (OSError, RuntimeError, ValueError):
                legacy_mode = "invalid"
        files["ibkr"] = self.config.market_ib.exists()
        if files["ibkr"]:
            try:
                read(self.config.market_ib, 8192)
                mode = load_ibkr(self.root, channel=market, read=False).mode
            except (OSError, RuntimeError, ValueError):
                mode = "invalid"
        strategy = self.strategy.status()
        for ch, status in strategy["channels"].items():
            status["onboarding"] = self.onboarding.status(ch, status["configured"])
            status["probed"] = status["probed"] and self.channel_probes.get(ch) == digest(session)
            if not status["probed"]:
                status["probeTargetAccountId"] = None
        return {
            **files,
            "mail": self.mail.status() if self.production else None,
            "researchV4": self.research_manager.status() if self.production else None,
            "production": self.production.summary() if self.production else None,
            "migration": self.migration.status_summary(),
            "driveFormatMigration": self._drive_migration_state(),
            "mode": mode,
            "drive": self.drive.path.exists(),
            "library": (self.config.directory / "paper-strategies.conf").exists(),
            "manualSync": self.strategy.manual_sync_allowed(),
            "source": self.strategy.source,
            "gateway": self.gateway.channel_state(market) if market else self.gateway.state(),
            "marketChannel": market,
            "legacyMode": legacy_mode,
            "channelGateways": self.gateway.dual_states(),
            "revision": self.config.revision(),
            **strategy,
        }

    def save(self, values):
        self.config.validate(values)
        if "smtp" in values:
            check(not self.mail.busy(), "busy")
        if "production" in values:
            if self.production is None:
                raise Refused("production")
            self.production.check_settings(values["production"])
        if "ibkr" in values:
            check(not self.gateway.processes, "gateway")
            runtime = read_settings(self.root / "config/runtime.env")
            check(
                runtime.get("FERTILE_ENABLE_ACCOUNTS") != "1" or self.strategy.source != "ib",
                "gateway",
            )
            address = runtime.get("IB_GATEWAY_ADDRESS")
            port = 4001 if values["ibkr"]["mode"] == "live" else 4002
            check(not address or address in (f"127.0.0.1:{port}", f"localhost:{port}"), "gateway")
            location = self.root / "run/ibgateway"
            check(location.resolve() == location, "unsafe")
            location.mkdir(mode=0o700, exist_ok=True)
            with (
                exclusive(location / "launcher.lock", create=True),
                self.strategy.reconciled(values["ibkr"]),
            ):
                check(not (location / "process.json").exists(), "gateway")
                self.config.save(values)
            self.strategy.auto.unlink(missing_ok=True)
        else:
            self.config.save(values)
        if self.production and values.keys() & self.config.market_paths.keys():
            self.production.changed()
        self._auto_sync_migration("save:" + ",".join(sorted(values)))

    def dispatch(self, action, args, revision, session, *, holder=False, renew=None):
        check(type(args) is dict)
        check(self.lock.acquire(timeout=0.5), "busy")
        try:
            self.gateway.poll()
            self.strategy.poll()
            fast = action in (
                "status",
                "stop",
                "stop-orders",
                "stop-gateway",
                "stop-new-orders",
                "stop-channel-orders",
                "disable-channel-authorization",
                "stop-channel-gateway",
            )
            check(fast or not self.closing, "busy")
            with nullcontext() if fast else exclusive(self.root / "run/control.lock"):
                if not fast:
                    if holder:
                        check(hmac.compare_digest(self.key, self.current_key()), "auth")
                    else:
                        should_renew = action not in PASSIVE_ACTIONS if renew is None else renew
                        self.authenticate("session", session, renew=should_renew)
                    check(revision == self.config.revision(), "changed")
                    check(not (self.root / "run/restore-journal.json").exists(), "busy")
                try:
                    self._check_migration_write_allowed(action)
                    result = self.apply(action, args, session)
                except Exception:
                    if action in AUDITED:
                        print("host-setup", action, "failed", flush=True)
                    raise
                if action in AUDITED:
                    print("host-setup", action, "accepted", flush=True)
                return {"status": self.status(session), **result}
        finally:
            self.lock.release()

    def apply(self, action, args, session):
        s = self.strategy
        if action == "market-permission":
            from production_approvals import apply

            if self.production is None or self.production.manual or self.production.intent is None:
                raise Refused("ib_version")
            check(session.startswith("web:"), "auth")
            apply(self.config, args)
            # Re-evaluate these two independent publishers. No order,
            # historical or real-time collection grants are modified.
            for key in ("listing-directory", "research-snapshot"):
                task = self.production.jobs.get(key)
                if task:
                    task.next = 0
            return {}
        if action == "market-intent":
            fields(args, "operation", "generation")
            if self.production is None or self.production.manual or self.production.intent is None:
                raise Refused("ib_version")
            if args["operation"] == "activate":
                from production_policy import current

                cfg = current(self.config)
                check(not cfg["ib"] or cfg["references_only"], "ib_migrate")
            self.production.intent.command(args["operation"], args["generation"])
            if args["operation"] == "preview" and self.drive.path.exists():
                self.production.intent.drive = self.drive
                self.production.intent.synchronize()
            return {}
        if action == "source-switch-preview":
            from production_policy import current, source_switch_preview

            fields(args, "asset_class", "target_source")
            if self.production is None or self.production.manual:
                raise Refused("production")
            return {
                "preview": source_switch_preview(
                    current(self.config), args["asset_class"], args["target_source"]
                )
            }
        if action == "drive-discover":
            from production_catalog import discover_drive_layout
            from production_policy import current, encode

            fields(args)
            if self.production is None or self.production.manual:
                raise Refused("production")
            check(self.drive.path.exists(), "drive")
            cfg = current(self.config)
            layout = discover_drive_layout(
                self.drive, paused_sources=cfg.get("external_source_paused", [])
            )
            write(self.production.run / "drive-layout.json", encode(layout))
            return {"layout": layout}
        if action == "catalog-restore":
            from production_catalog import UnifiedEquityCatalog

            fields(args)
            if self.production is None or self.production.manual:
                raise Refused("production")
            check(self.drive.path.exists(), "drive")
            restore = UnifiedEquityCatalog(self.root).auto_restore_from_drive(self.drive)
            return {"restore": restore}
        if action == "catalog-sync":
            from production_catalog import UnifiedEquityCatalog

            fields(args)
            if self.production is None or self.production.manual:
                raise Refused("production")
            check(self.drive.path.exists(), "drive")
            synced = UnifiedEquityCatalog(self.root).sync_to_drive(self.drive)
            return {"sync": synced}
        if action == "migrate-history-plaintext":
            fields(
                args,
                *(["target_primary"] if "target_primary" in args else []),
                *(["limit"] if "limit" in args else []),
            )
            target_primary = args.get("target_primary", "")
            limit = args.get("limit")
            check(isinstance(target_primary, str), "invalid")
            check(limit is None or (type(limit) is int and limit > 0), "invalid")
            result = self._migrate_history_and_sync(target_primary=target_primary, limit=limit)
            return {"migration": result}
        if action == "external-source-toggle":
            from production_policy import current, encode, prepare

            fields(args, "source", "paused")
            if self.production is None or self.production.manual:
                raise Refused("production")
            src_name = args["source"]
            paused_flag = args["paused"]
            check(
                isinstance(src_name, str)
                and 0 < len(src_name.strip()) <= 64
                and type(paused_flag) is bool,
                "invalid",
            )
            src_name = src_name.strip()
            cfg = current(self.config)
            paused_set = set(cfg.get("external_source_paused", []))
            if paused_flag:
                paused_set.add(src_name)
            else:
                paused_set.discard(src_name)
            next_cfg = {k: v for k, v in cfg.items() if k not in ("key", "password", "legacy")}
            next_cfg["external_source_paused"] = sorted(paused_set)
            self.save({"production": prepare(self.config, next_cfg)})
            layout_path = self.production.run / "drive-layout.json"
            if layout_path.is_file():
                try:
                    layout = decode(read(layout_path, 2 * 1024 * 1024))
                    for item in layout.get("external_sources", []):
                        if isinstance(item, dict) and item.get("source") == src_name:
                            item["paused"] = paused_flag
                            item["status"] = (
                                "paused"
                                if paused_flag
                                else ("ok" if item.get("package_count", 0) > 0 else "empty")
                            )
                    write(layout_path, encode(layout))
                except (OSError, ValueError, Refused):
                    pass
            return {"source": src_name, "paused": paused_flag}
        if action == "market-availability":
            from production_market import availability

            fields(args, "symbol", "start", "end", "asset", "use")
            if self.production is None:
                raise Refused("production")
            return {"availability": availability(self.production, **args)}
        if action == "status":
            fields(args)
        elif action == "production" and "cancel_market_request" in args:
            from production_market_requests import cancel
            from production_policy import current

            fields(args, "cancel_market_request")
            if self.production is None or self.production.manual:
                raise Refused("production")
            check(current(self.config)["market_requests_enabled"], "market_requests_grant")
            cancel(self.production.run, args["cancel_market_request"])
            task = self.production.jobs.get("research-snapshot")
            if task:
                task.next = 0
        elif action == "production" and "smtp" in args:
            # A separate, strict production settings variant. Never mix mail and market changes.
            check(self.production is not None and session.startswith("web:"), "auth")
            fields(args, "smtp")
            check(type(args["smtp"]) is dict)
            self.mail.apply(args["smtp"])
            if args["smtp"].get("operation") == "save":
                self._auto_sync_migration("smtp")
        elif action == "remove-credential":
            check(session.startswith("web:"), "auth")
            target = args.get("source")
            remove_credential(self, args)
            if isinstance(target, str) and target not in ("drive", "library"):
                self._auto_sync_migration("remove_credential", revoked=[target])
        elif action in ("stop", "stop-orders"):
            fields(args)
            s.stop(orders_only=action == "stop-orders")
        elif action == "stop-new-orders":
            scope = args.get("scope")
            check(scope in ("global", "entity", "sub_account"), "account")
            expected = [] if scope == "global" else ["account_id"]
            if scope == "sub_account":
                expected.append("sub_account_id")
            fields(args, "scope", *expected)
            snapshot = s.subaccounts.stop_new_orders(**args)
            if scope == "global":
                s.stop(orders_only=True, preserve_authorization=True)
            return {"fence": snapshot}
        elif action == "disable-channel-authorization":
            fields(args, "channel")
            operator = "holder" if session.startswith("web:") else "host_setup"
            return {
                "channelAuthorization": s.subaccounts.disable_channel_authorization(
                    args["channel"], operator=operator
                )
            }
        elif action == "stop-channel-orders":
            fields(args, "channel")
            operator = "holder" if session.startswith("web:") else "host_setup"
            s.subaccounts.disable_channel_authorization(args["channel"], operator=operator)
        elif action == "stop-channel-gateway":
            fields(args, "channel")
            s.subaccounts.suspend_channel_execution(args["channel"], reason="gateway_not_ready")
            self.gateway.stop_channel(args["channel"])
            self.onboarding.stop(args["channel"])
        elif action == "login-channel-gateway":
            check(s.subaccounts.channel_access, "accounts_disabled")
            fields(args, "channel", *(["retry"] if "retry" in args else []))
            check(type(args.get("retry", False)) is bool, "gateway")
            ch = args["channel"]
            check(ch in ("paper", "live"), "account")
            if self.gateway.available() or not self.onboarding.enabled or args.get("retry", False):
                self.gateway.login_channel(ch, args.get("retry", False))
            self.onboarding.request(ch)
        elif action == "probe-channel":
            fields(args, "channel", *(["target"] if "target" in args else []))
            ch = args["channel"]
            check(ch in ("paper", "live") and isinstance(args.get("target", ""), str), "account")
            check(s.subaccounts.channel_access, "accounts_disabled")
            if not s.subaccounts.simulated and not args.get("target"):
                check(not s.subaccounts.armed_channels[ch], "busy")
                check(self.gateway.channel_state(ch) == "ready", "probe")
                self.channel_probes.pop(ch, None)
                s.subaccounts._forget_probe(ch)
                if self.onboarding.enabled:
                    self.onboarding.request(ch)
                else:
                    # A manual read-only check on an older SDK cannot issue a permit.
                    self.gateway.probe_channel(ch)
            else:
                s.subaccounts.record_channel_probe(ch, self.gateway, target=args.get("target", ""))
                self.channel_probes[ch] = digest(session)
        elif action == "enable-channel-authorization":
            key = args.pop("key", None)
            check(isinstance(key, str), "auth")
            with self.auth_lock:
                self.verify_key(digest(key), self._now())
            fields(
                args,
                "channel",
                "account",
                "confirm",
                *(["target"] if "target" in args else []),
            )
            ch = args["channel"]
            target = args.get("target", "")
            if not s.subaccounts.is_idempotent_enable(ch, account=args["account"], target=target):
                check(self.channel_probes.get(ch) == digest(session), "probe")
            operator = "holder" if session.startswith("web:") else "host_setup"
            return {
                "channelAuthorization": s.subaccounts.enable_channel_authorization(
                    ch,
                    account=args["account"],
                    confirm=args["confirm"],
                    target=target,
                    operator=operator,
                )
            }
        elif action == "arm-channel-orders":
            key = args.pop("key", None)
            check(isinstance(key, str), "auth")
            with self.auth_lock:
                self.verify_key(digest(key), self._now())
            fields(
                args,
                "channel",
                "account",
                "confirm",
                *(["duration_seconds"] if "duration_seconds" in args else []),
                *(["target"] if "target" in args else []),
                *(["persistent"] if "persistent" in args else []),
            )
            persistent = args.get("persistent", False)
            check(type(persistent) is bool, "policy")
            ch = args["channel"]
            target = args.get("target", "")
            if persistent:
                check("duration_seconds" not in args, "policy")
                if not s.subaccounts.is_idempotent_enable(
                    ch, account=args["account"], target=target
                ):
                    check(self.channel_probes.get(ch) == digest(session), "probe")
                operator = "holder" if session.startswith("web:") else "host_setup"
                return {
                    "channelOrderGrant": s.subaccounts.enable_channel_authorization(
                        ch,
                        account=args["account"],
                        confirm=args["confirm"],
                        target=target,
                        operator=operator,
                    )
                }
            check(self.channel_probes.get(ch) == digest(session), "probe")
            return {
                "channelOrderGrant": s.subaccounts.arm_channel(
                    ch,
                    account=args["account"],
                    confirm=args["confirm"],
                    duration_seconds=args.get("duration_seconds", 3600),
                    target=target,
                )
            }
        elif action == "ibkr-channel" and "routes" in args:
            # Same sensitive holder RPC as the channel credentials. Local maintenance
            # sessions re-enter the admin token here, as on arm-channel-orders.
            if not session.startswith("web:"):
                key = args.pop("key", None)
                check(isinstance(key, str), "auth")
                with self.auth_lock:
                    self.verify_key(digest(key), self._now())
            fields(args, "channel", "routes")
            s.subaccounts.configure_routes(args["channel"], args["routes"])
            self.channel_probes.pop(args["channel"], None)
            self._auto_sync_migration("ibkr-routes:" + args["channel"])
        elif action == "ibkr-channel" and "market" in args:
            fields(args, "channel", "market")
            ch = args["channel"]
            if self.production is None:
                raise Refused("production")
            check(args["market"] is True and self.onboarding.enabled, "production")
            self.gateway.channel_credentials(ch)
            if self.gateway.processes:
                check(self.gateway.collection, "busy")
                self.gateway.stop_legacy()
            write(self.config.market_selection, (ch + "\n").encode())
            self.onboarding.request(ch)
            self.production.allow_gateway()
            self.production.changed()
            self._auto_sync_migration("ibkr-market-channel")
        elif action == "ibkr-channel":
            fields(args, "channel", "value")
            ch = args["channel"]
            check(ch in ("paper", "live"), "account")
            check(not self.gateway.channels[ch]["processes"], "gateway")
            s.subaccounts.save_channel_profile(ch, args["value"])
            self.channel_probes.pop(ch, None)
            self.onboarding.stop(ch)
            self.onboarding.request(ch)
            if self.production and self.config.market_channel == ch:
                self.production.changed()
            self._auto_sync_migration("ibkr-channel:" + ch)
        elif action in RESEARCH_ACTIONS:
            check(self.production is not None, "production")
            if action in ("research-save", "research-enable"):
                key = args.pop("key", None)
                check(isinstance(key, str), "auth")
                with self.auth_lock:
                    self.verify_key(digest(key), self._now())
            res = self.research_manager.apply(action, args)
            if action in ("research-save", "research-enable", "research-disable"):
                self._auto_sync_migration(action)
            return res
        elif action == "drive-export":
            if not session.startswith("web:"):
                key = args.pop("key", None)
                check(isinstance(key, str), "auth")
                with self.auth_lock:
                    self.verify_key(digest(key), self._now())
            fields(args)
            return {"export": export_migration_rclone_json(self.config)}
        elif action == "drive-confirm-root":
            fields(args, "confirmed")
            check(args["confirmed"] is True, "invalid")
            st = self.migration.load_state()
            st["root_confirmation_required"] = False
            self.migration.save_state(st)
            return {"confirmed": True}
        elif action == "migration-probe":
            fields(args)
            check(self.drive.path.exists(), "drive")
            layout = None
            if self.production and not self.production.manual:
                try:
                    from production_catalog import discover_drive_layout
                    from production_policy import current, encode

                    cfg = current(self.config)
                    layout = discover_drive_layout(
                        self.drive,
                        paused_sources=cfg.get("external_source_paused", []),
                    )
                    write(self.production.run / "drive-layout.json", encode(layout))
                except Exception:
                    pass
            return {"migrationProbe": self.migration.probe_and_restore_plain(layout)}
        elif action == "drive-migration-preflight":
            fields(args)
            check(self.drive.path.exists(), "drive")
            import drive_migration

            adapter = drive_migration.HostDriveAdapter(self.drive, readonly=True)
            migrator = drive_migration.FreshHostDriveMigration(
                backend=adapter,
                state_dir=self.config.directory,
                host_id=self.migration.load_state().get("publisher_id") or "fresh-host",
            )
            try:
                preflight_state = migrator.prepare_and_preflight()
            except drive_migration.MigrationError as exc:
                preflight_state = {
                    "state": "blocked",
                    "error": exc.to_dict(),
                    "remote_writes_performed": 0,
                    "business_writes_allowed": False,
                }
            return {"driveFormatPreflight": preflight_state}
        elif action == "drive-migration-status":
            fields(args)
            import drive_migration

            adapter = drive_migration.HostDriveAdapter(self.drive, readonly=True)
            migrator = drive_migration.FreshHostDriveMigration(
                backend=adapter,
                state_dir=self.config.directory,
                host_id=self.migration.load_state().get("publisher_id") or "fresh-host",
            )
            return {"driveFormatState": migrator.load_state()}
        elif action == "age-bind":
            fields(args, "recipient")
            return {"migrationBind": self.migration.bind_recipient(args["recipient"])}
        elif action == "age-rotate":
            if not session.startswith("web:"):
                key = args.pop("key", None)
                check(isinstance(key, str), "auth")
                with self.auth_lock:
                    self.verify_key(digest(key), self._now())
            fields(args, "recipient", "confirm")
            check(args["confirm"] is True, "recipient_rotate_confirm")
            return {
                "migrationBind": self.migration.bind_recipient(
                    args["recipient"], rotate=True, confirm_rotate=True
                )
            }
        elif action == "age-unlock-preview":
            fields(args, "identity", *(["revision"] if "revision" in args else []))
            check(self.drive.path.exists(), "drive")
            preview = self.migration.preview_age_unlock(
                args["identity"],
                session_digest=digest(session).hex(),
                revision=args.get("revision"),
            )
            # Refresh read-only #311 format preflight (0 remote writes) for both cross-version
            # AND same-format pending takeover states so active-writer & revision stay current!
            cur_mig = self._drive_migration_state()
            if cur_mig is None or cur_mig.get("state") in (
                "pending_unlock",
                "pending_unlock_direct_restore",
                "ready_direct_restore",
                "stale_plan_re_preflight_required",
                "pending_recovery",
                "preview_only_old_writer_active",
            ):
                try:
                    import drive_migration

                    adapter = drive_migration.HostDriveAdapter(self.drive, readonly=True)
                    migrator = drive_migration.FreshHostDriveMigration(
                        backend=adapter,
                        state_dir=self.config.directory,
                        host_id=self.migration.load_state().get("publisher_id") or "fresh-host",
                    )
                    migrator.prepare_and_preflight()
                except Exception:
                    pass
            return {"preview": preview}
        elif action == "age-unlock-apply":
            fields(
                args,
                "ticket",
                *(["confirm_overwrite"] if "confirm_overwrite" in args else []),
                *(["identity"] if "identity" in args else []),
                *(["confirm_takeover_isolated"] if "confirm_takeover_isolated" in args else []),
                *(["migrate_legacy_history"] if "migrate_legacy_history" in args else []),
            )
            check(self.drive.path.exists(), "drive")
            # Fail-closed: omitted, False, or non-bool confirm_takeover_isolated is ALWAYS False!
            confirm_isolated = args.get("confirm_takeover_isolated", False) is True

            import drive_migration

            host_id = self.migration.load_state().get("publisher_id") or "fresh-host"
            ro_adapter = drive_migration.HostDriveAdapter(self.drive, readonly=True)
            ro_migrator = drive_migration.FreshHostDriveMigration(
                backend=ro_adapter,
                state_dir=self.config.directory,
                host_id=host_id,
            )
            mig_state = self._drive_migration_state()
            if mig_state is None:
                try:
                    mig_state = ro_migrator.prepare_and_preflight()
                except drive_migration.MigrationError as exc:
                    raise Refused(
                        "old_writer_active_or_unconfirmed"
                        if exc.code in ("corrupted_writer_lock", "remote_unreachable")
                        else "drive_format_migration_blocked",
                        details=[
                            {
                                "field": "drive_migration",
                                "label": "远端格式预检阻断",
                                "reason": exc.message,
                                "suggestion": "请检查远端目录完整性与写入隔离后重试。",
                            }
                        ],
                        current_state={"error": exc.to_dict()},
                    ) from None

            cur_state_name = str((mig_state or {}).get("state", ""))

            # 0a. LIVE read-only remote active-writer check BEFORE any write or unlock apply!
            try:
                live_remote = drive_migration.inspect_remote(
                    ro_adapter,
                    target_versions=ro_migrator.target_versions,
                    registry=ro_migrator.registry,
                )
            except drive_migration.MigrationError as exc:
                raise Refused(
                    "old_writer_active_or_unconfirmed",
                    details=[
                        {
                            "field": "drive_migration",
                            "label": "无法证明旧机已隔离停写",
                            "reason": exc.message,
                            "suggestion": "请确认远端可只读核验且无其他活动写者后重试。",
                        }
                    ],
                    current_state={"migration_state": cur_state_name, "error": exc.to_dict()},
                ) from None

            live_writer = live_remote.get("active_writer")
            if live_writer is not None and not (
                cur_state_name == "completed" and str(live_writer.get("host_id") or "") == host_id
            ):
                blocked_state = dict(mig_state or {})
                blocked_state["state"] = "preview_only_old_writer_active"
                blocked_state["active_writer"] = live_writer
                blocked_state["business_writes_allowed"] = False
                blocked_state["checked_at"] = drive_migration._utc_now()
                ro_migrator._save_state(blocked_state)
                raise Refused(
                    "old_writer_active_or_unconfirmed",
                    details=[
                        {
                            "field": "drive_migration",
                            "label": "旧机活动写者未停止",
                            "reason": f"检测到远端活动写者 ({live_writer.get('host_id', 'unknown')})，禁止同格式或跨版本接管。",
                            "suggestion": "请先停用并隔离旧机写入方，再重新预检并确认隔离。",
                        }
                    ],
                    current_state={
                        "migration_state": "preview_only_old_writer_active",
                        "active_writer": live_writer,
                    },
                )

            if cur_state_name in ("preview_only_old_writer_active", "blocked", "conflict"):
                raise Refused(
                    "old_writer_active_or_unconfirmed"
                    if cur_state_name == "preview_only_old_writer_active"
                    else "drive_format_migration_blocked",
                    details=[
                        {
                            "field": "drive_migration",
                            "label": "远端接管阻断",
                            "reason": f"当前迁移状态为 {cur_state_name}，禁止执行解锁切换。",
                            "suggestion": "请先停用并隔离旧机写入方或修复远端目录异常后重新预检。",
                        }
                    ],
                    current_state={"migration_state": cur_state_name},
                )

            # 0b. Fail-closed isolation confirmation check (omitted/False MUST refuse with 0 remote writes!)
            if confirm_isolated is not True:
                if cur_state_name != "completed":
                    locked_state = dict(mig_state or {})
                    locked_state["business_writes_allowed"] = False
                    ro_migrator._save_state(locked_state)
                raise Refused(
                    "takeover_isolation_confirmation_required",
                    details=[
                        {
                            "field": "confirm_takeover_isolated",
                            "label": "旧机停写隔离确认",
                            "reason": "必须显式传入 confirm_takeover_isolated=true 确认旧机已停写隔离，缺省或 false 一律拒绝接管。",
                            "suggestion": "确认旧机已停止写入后勾选隔离确认并重试。",
                        }
                    ],
                    current_state={"migration_state": cur_state_name},
                )

            # 1. Validate ticket, overwrite confirmation, and #324 remote commit.json consistency
            bundle = self.migration.validate_age_unlock(
                ticket=args["ticket"],
                session_digest=digest(session).hex(),
                confirm_overwrite=bool(args.get("confirm_overwrite", False)),
                identity_text=args.get("identity"),
            )

            # 2. Re-verify live remote revisions & active writer for BOTH cross-version AND same-format paths!
            format_migration_status = "up_to_date"
            steps_executed: list[str] = list((mig_state or {}).get("steps_executed") or [])
            manifest_summary = (mig_state or {}).get("manifest_summary")
            manifest_published = bool((mig_state or {}).get("manifest_published", False))

            if cur_state_name in (
                "pending_unlock",
                "pending_recovery",
                "stale_plan_re_preflight_required",
                "pending_unlock_direct_restore",
                "ready_direct_restore",
            ):
                try:
                    ro_migrator.verify_takeover_preconditions(
                        confirm_takeover_isolated=confirm_isolated,
                        require_matching_plan=True,
                    )
                except drive_migration.MigrationError as exc:
                    ref_code = (
                        "old_writer_active_or_unconfirmed"
                        if exc.code == "old_writer_still_active"
                        else "takeover_isolation_confirmation_required"
                        if exc.code == "takeover_confirmation_required"
                        else "remote_changed_during_unlock"
                        if exc.code == "remote_changed_during_unlock"
                        else "drive_format_migration_blocked"
                    )
                    raise Refused(
                        ref_code,
                        details=[
                            {
                                "field": "drive_migration",
                                "label": "接管前置复核失败",
                                "reason": exc.message,
                                "suggestion": "远端未执行任何写入且保持只读，请先确认旧机隔离并重新预检。",
                            }
                        ],
                        current_state={
                            "migration_state": (self._drive_migration_state() or {}).get(
                                "state", cur_state_name
                            ),
                            "error": exc.to_dict(),
                        },
                    ) from None

            if cur_state_name in (
                "pending_unlock",
                "pending_recovery",
                "stale_plan_re_preflight_required",
            ):
                resolved_identity = args.get("identity") or bundle.get("identity_text")
                if not isinstance(resolved_identity, str) or not resolved_identity:
                    raise Refused("auth")
                rw_adapter = drive_migration.HostDriveAdapter(self.drive, readonly=False)
                migrator = drive_migration.FreshHostDriveMigration(
                    backend=rw_adapter,
                    state_dir=self.config.directory,
                    host_id=host_id,
                )
                try:
                    mig_res = migrator.unlock_and_migrate(
                        identity_text=resolved_identity,
                        confirm_takeover_isolated=confirm_isolated,
                    )
                except drive_migration.MigrationError as exc:
                    ref_code = (
                        "old_writer_active_or_unconfirmed"
                        if exc.code == "old_writer_still_active"
                        else "takeover_isolation_confirmation_required"
                        if exc.code == "takeover_confirmation_required"
                        else "drive_format_migration_failed"
                    )
                    raise Refused(
                        ref_code,
                        details=[
                            {
                                "field": "drive_migration",
                                "label": "逐版格式转换失败",
                                "reason": exc.message,
                                "suggestion": "远端旧版已保留且写入封锁维持启用，请排查后重新预检。",
                            }
                        ],
                        current_state={
                            "migration_state": (self._drive_migration_state() or {}).get(
                                "state", "pending_recovery"
                            ),
                            "error": exc.to_dict(),
                        },
                    ) from None
                format_migration_status = "migrated"
                steps_executed = list(mig_res.get("steps_executed") or [])
                manifest_summary = mig_res.get("manifest_summary")
                manifest_published = manifest_summary is not None
                if mig_res.get("config_upgraded"):
                    bundle["payload"] = mig_res["migrated_payload"]
                    bundle["meta"] = mig_res["committed_config_meta"]
            elif cur_state_name in ("pending_unlock_direct_restore", "ready_direct_restore"):
                format_migration_status = "up_to_date"

            # 3. Apply decrypted/migrated bundle into real local business stores (#308 trade auth remains OFF)
            unlock_res = self.migration.apply_unlocked_bundle(bundle)

            # 4. Finalize direct-restore state to completed after local business restore succeeds
            if cur_state_name in ("pending_unlock_direct_restore", "ready_direct_restore"):
                done_state = dict(mig_state or {})
                done_state["state"] = "completed"
                done_state["business_writes_allowed"] = True
                done_state["completed_batch_id"] = unlock_res["batch_id"]
                done_state["completed_revision"] = unlock_res["revision"]
                done_state["completed_at"] = drive_migration._utc_now()
                ro_migrator._save_state(done_state)

            # 5. Coordinate v1.1.1 legacy crypt history vault (never misclassify as plaintext!)
            legacy_crypt_migration = None
            takeover = unlock_res["takeover"]
            hist_enc = str(
                (takeover.get("format_migration") or {}).get("history_encryption", "plaintext")
            )
            legacy_crypt_pending = hist_enc == "legacy_crypt"
            if (
                legacy_crypt_pending
                and bool(args.get("migrate_legacy_history", False))
                and self.production is not None
                and not self.production.manual
            ):
                legacy_crypt_migration = self.production.migrate_legacy_history()
                if legacy_crypt_migration.get("switched"):
                    legacy_crypt_pending = False
                    hist_enc = "plaintext"

            final_mig_state = self._drive_migration_state() or {}
            files_restored = dict(takeover.get("files_restored") or {})
            format_migration_report = {
                "status": format_migration_status,
                "state": str(final_mig_state.get("state", "completed")),
                "steps_executed": steps_executed,
                "manifest_published": manifest_published,
                "manifest_summary": manifest_summary,
                "history_encryption": hist_enc,
                "legacy_crypt_pending": legacy_crypt_pending,
                **(
                    {"legacy_crypt_migration": legacy_crypt_migration}
                    if legacy_crypt_migration is not None
                    else {}
                ),
            }
            business_effective = {
                **dict(takeover.get("business_effective") or {}),
                "trade_execution_armed": False,
                "live_trading_auto_enabled": bool(takeover.get("live_trading_auto_enabled", False)),
                "dispatch_auto_enabled": bool(takeover.get("dispatch_auto_enabled", False)),
            }
            return {
                "unlock": {
                    **unlock_res,
                    "files_restored": files_restored,
                    "format_migration": format_migration_report,
                    "business_effective": business_effective,
                }
            }
        elif action == "age-retry-sync":
            fields(args)
            check(self.drive.path.exists(), "drive")
            return {"sync": self.migration.retry_pending_sync()}
        elif action == "plain-config-save":
            fields(args, "value")
            saved = self.migration.save_plain_config(args["value"])
            sync_res = self._auto_sync_migration("plain_config")
            return {"plainConfig": saved, "sync": sync_res}
        elif action == "takeover-verify":
            fields(args)
            return {"takeover": self.migration.verify_takeover()}
        elif action == "stop-gateway":
            fields(args)
            if self.production:
                self.production.pause_gateway()
            self.gateway.stop_legacy()
        elif action in ("login-gateway", "retry-gateway"):
            fields(args, "mode")
            check(not self.config.market_channel, "ib_retired")
            if self.production and self.production.collect_ib():
                self.gateway.login(args["mode"], action == "retry-gateway", collection=True)
                self.production.allow_gateway()
            else:
                self.gateway.login(args["mode"], action == "retry-gateway")
        elif action == "reconcile":
            s.reconcile(args)
        elif action in ("select", "start", "probe", "orders"):
            raise Refused("ib_retired")
        else:
            if action in ("ibkr", "theta", "databento"):
                fields(args, "value")
                self.save({action: args["value"]})
            elif action == "production":
                fields(args, "value", *(["restore"] if "restore" in args else []))
                if self.production is None:
                    raise Refused("production")
                check(not self.production.manual, "manual_collection")
                from production_policy import prepare, current, RESEARCH

                if session.startswith("web:"):
                    check(
                        type(args["value"]) is dict and not args["value"].keys() & RESEARCH.keys(),
                        "production",
                    )

                try:
                    if self.production.intent:
                        previous = current(self.config)
                        check(type(args["value"]) is dict)
                        incoming = args["value"]
                        fields_locked = ["ib_futures"]
                        if self.production.intent.status()["active"] or previous["ib_futures"]:
                            fields_locked.extend(("indexes", "vx"))
                        elif incoming.get("indexes") != previous["indexes"]:
                            # The pre-migration compatibility form cannot add breadth.
                            # XSP can only be read from a legacy file, and is filtered
                            # from the actual owner even during the shadow period.
                            from production_references import INDEXES

                            allowed = set(INDEXES)
                            if incoming.get("references_only"):
                                allowed.discard("XSP")
                            check(
                                isinstance(incoming.get("indexes", []), list)
                                and all(
                                    isinstance(x, str) and x in allowed
                                    for x in incoming.get("indexes", [])
                                ),
                                "ib_contract",
                                field="indexes",
                                label="迁移前的指数范围",
                                reason="包含不受支持的指数代码。",
                                suggestion="请仅勾选受支持的指数代码。",
                            )
                        for field in fields_locked:
                            check(
                                not incoming.get(field) or incoming[field] == previous[field],
                                "ib_contract",
                                field=field,
                                label="IBKR 参考范围",
                                reason="已启用 Drive 品种清单时，不能通过旧静态表单修改参考范围。",
                                suggestion="请在上方「Drive 品种清单」中调整品种范围。",
                            )

                    self.save(
                        {
                            "production": prepare(
                                self.config, args["value"], uploaded=args.get("restore")
                            )
                        }
                    )
                except Refused as error:
                    if error.current_state is None:
                        error.current_state = self._running_collection_summary()
                    raise
            elif action in ("drive", "library"):
                fields(args, "profile")
                library = self.config.directory / "paper-strategies.conf"
                if action == "drive":
                    imported = import_rclone_payload(args["profile"])
                    remotes_map = imported["remotes"]
                    raw = remotes_map["setup"]
                    if "strategies" not in remotes_map and os.path.lexists(library):
                        check(folder_id(read(library)) != folder_id(raw), "drive_folder")
                    if self.production:
                        self.production.check_drive(raw)
                    snapshots = self.drive.listing(raw)
                    restore_res: dict | None = None
                    # Optionally restore dedicated restricted remotes bundled in Fertile JSON
                    if "strategies" in remotes_map and self.strategy.manual_sync_allowed():
                        write(library, remotes_map["strategies"])
                    if {"research-dev", "research-in", "research-out"} <= set(remotes_map):
                        import tempfile
                        from host_research import directories as check_research_dirs

                        research_ini = b"".join(
                            remotes_map[r] for r in ("research-dev", "research-in", "research-out")
                        )
                        with tempfile.TemporaryDirectory(dir=self.config.directory) as tmp:
                            tmp_path = Path(tmp) / "remotes"
                            write(tmp_path, research_ini)
                            check_research_dirs(self.config, tmp_path)
                        write(self.research_manager.drive, research_ini)
                    layout = None
                    if self.production:
                        from production_catalog import (
                            UnifiedEquityCatalog,
                            _classify_drive_error,
                            discover_drive_layout,
                        )
                        from production_policy import current, encode

                        cfg = current(self.config)
                        cat = UnifiedEquityCatalog(self.root)
                        try:
                            layout = discover_drive_layout(
                                self.drive,
                                paused_sources=cfg.get("external_source_paused", []),
                            )
                        except Exception as exc:
                            err_state = _classify_drive_error(exc)
                            restore_state = (
                                "permission_denied"
                                if err_state == "permission_denied"
                                else "read_failed"
                            )
                            restore_res = cat.record_restore_status(
                                restore_state, str(exc) or type(exc).__name__
                            )
                            layout = {
                                "schema": "drive-layout.v1",
                                "layout_mode": restore_state,
                                "root_notice": restore_state,
                                "needs_root_selection": False,
                                "directories": {},
                                "external_sources": [],
                                "anomalies": [],
                                "auto_restore": restore_res,
                            }
                        else:
                            uni_status = (
                                layout.get("directories", {})
                                .get("universe", {})
                                .get("status", "missing")
                            )
                            if uni_status == "present":
                                try:
                                    restore_res = cat.auto_restore_from_drive(self.drive)
                                except Exception as exc:
                                    err_state = _classify_drive_error(exc)
                                    restore_state = (
                                        "permission_denied"
                                        if err_state == "permission_denied"
                                        else "read_failed"
                                    )
                                    restore_res = cat.record_restore_status(
                                        restore_state, str(exc) or type(exc).__name__
                                    )
                            elif uni_status in ("permission_denied", "read_failed"):
                                restore_res = cat.record_restore_status(uni_status, uni_status)
                            elif uni_status in ("missing", "empty"):
                                restore_res = cat.record_restore_status("remote_empty", "")
                            layout["auto_restore"] = restore_res
                        write(self.production.run / "drive-layout.json", encode(layout))
                        self.production.changed()
                    migration_probe = None
                    try:
                        migration_probe = self.migration.probe_and_restore_plain(layout)
                    except Refused as exc:
                        if str(exc) in (
                            "oauth_revoked",
                            "drive_permission_denied",
                            "cross_batch_inconsistent",
                            "batch_inconsistent",
                            "business_ledger_unavailable",
                            "ledger_schema_incompatible",
                        ):
                            raise
                    drive_format_preflight = None
                    try:
                        import drive_migration

                        mig_meta_state = self.migration.load_state()
                        already_owner = (
                            not self.migration.is_blank_host()
                            and bool(mig_meta_state.get("recipient"))
                            and bool(mig_meta_state.get("last_committed_revision"))
                        )
                        adapter = drive_migration.HostDriveAdapter(self.drive, readonly=True)
                        migrator = drive_migration.FreshHostDriveMigration(
                            backend=adapter,
                            state_dir=self.config.directory,
                            host_id=mig_meta_state.get("publisher_id") or "fresh-host",
                        )
                        drive_format_preflight = migrator.prepare_and_preflight(
                            already_active_owner=already_owner
                        )
                    except Exception as exc:
                        err_info = (
                            exc.to_dict()
                            if isinstance(exc, drive_migration.MigrationError)
                            else {"code": "preflight_error", "message": str(exc)}
                        )
                        drive_format_preflight = {
                            "schema": drive_migration.FRESH_HOST_STATE_SCHEMA,
                            "state": "blocked",
                            "error": err_info,
                            "remote_writes_performed": 0,
                            "business_writes_allowed": False,
                            "checked_at": drive_migration._utc_now(),
                        }
                        try:
                            drive_migration._atomic_write_json(
                                self.config.directory / "fresh-host-migration.json",
                                drive_format_preflight,
                            )
                        except Exception:
                            pass
                    return {
                        "snapshots": snapshots,
                        "format": imported["format"],
                        "purposes": imported["purposes"],
                        "migrationProbe": migration_probe,
                        **({"catalogRestore": restore_res} if restore_res is not None else {}),
                        "driveFormatPreflight": drive_format_preflight,
                    }
                raw = profile(args["profile"], "strategies")
                if os.path.lexists(self.drive.path):
                    check(folder_id(read(self.drive.path)) != folder_id(raw), "drive_folder")
                if self.production:
                    self.production.check_drive(raw)
                check(self.strategy.manual_sync_allowed(), "sync_mode")
                write(library, raw)
            elif action == "list":
                fields(args)
                return {"snapshots": self.drive.listing()}
            elif action == "backup":
                fields(args, "password")
                check(digest(args["password"]) != self.key, "password")
                return {"saved": self.drive.backup(args["password"])}
            elif action in ("preview", "restore"):
                if action == "preview":
                    fields(args, "name", "password")
                else:
                    check(not any(s.subaccounts.armed_channels.values()), "busy")
                    fields(args, "name", "password", "ticket")
                name = args["name"]
                values, checksum = self.drive.preview(name, args["password"])
                binding = (digest(session), self.config.revision(), checksum, name)
                if action == "preview":
                    ticket = secrets.token_urlsafe(24)
                    self.ticket = (binding, ticket, self._now() + 180)
                    return {
                        "preview": {
                            "ticket": ticket,
                            "mode": values.get("ibkr", {}).get("mode"),
                            "theta": "theta" in values,
                            "databento": "databento" in values,
                            "smtp": "smtp" in values,
                            "production": "production" in values,
                        }
                    }
                old = self.ticket
                self.ticket = None
                check(
                    old and old[:2] == (binding, args["ticket"]) and self._now() < old[2],
                    "changed",
                )
                self.save(values)
            elif action == "strategy-source":
                fields(args, "enabled")
                check(not self.gateway.processes, "gateway")
                check(not args["enabled"] or not s.legacy_feed_retired(), "ib_retired")
                s.configure_source(args["enabled"])
            elif action == "sdk":
                fields(args)
                check(not self.onboarding.install or self.onboarding.install.done(), "busy")
                s.sdk_install()
            elif action == "pull":
                fields(args)
                s.pull()
            else:
                raise Refused("invalid")
        return {}

    def _running_collection_summary(self):
        if self.production is None:
            return None
        try:
            import production_policy as policy

            cfg = policy.current(self.config)
        except Exception:
            return None
        source_states = dict(getattr(self.production, "source_states", {}))
        active_sources = []
        if cfg.get("databento"):
            active_sources.append(
                dict(
                    key="databento",
                    label="Databento 美股与 ETF",
                    enabled=True,
                    state=source_states.get("databento", "unknown"),
                    archiving=bool(cfg.get("eq_archive")),
                )
            )
        if cfg.get("ib"):
            active_sources.append(
                dict(
                    key="ib",
                    label="IBKR 参考行情",
                    enabled=True,
                    state=source_states.get("ib", "unknown"),
                    archiving=policy.effective_archive_ib(cfg),
                )
            )
        if cfg.get("theta", "off") != "off":
            active_sources.append(
                dict(
                    key="theta",
                    label=f"ThetaData 期权（{cfg['theta']}）",
                    enabled=True,
                    state=source_states.get("theta", "unknown"),
                    archiving=policy.effective_archive_theta(cfg),
                )
            )
        if cfg.get("macro_source"):
            active_sources.append(
                dict(
                    key="macro",
                    label="宏观、日历和新闻",
                    enabled=True,
                    state="configured",
                    archiving=True,
                )
            )
        return dict(
            saved=False,
            revision=self.config.revision(),
            active_sources=active_sources,
            ib=bool(cfg.get("ib")),
            theta=cfg.get("theta", "off"),
            databento=bool(cfg.get("databento")),
            macro=bool(cfg.get("macro_source")),
            research_snapshot=bool(cfg.get("research_snapshot")),
            market_requests_enabled=bool(cfg.get("market_requests_enabled")),
            drive_colab_enabled=bool(cfg.get("drive_colab_enabled")),
        )

    def stop_services(self, *, shutdown=False):
        # Release hosted compute in parallel with the strategy and Gateway.
        # A long Colab stop must never hold an order process open.
        if self.production and not shutdown:
            self.production.request_shutdown()
        try:
            self.onboarding.close()
            self.strategy.subaccounts.workers.close()
            self.strategy.stop(shutdown=shutdown)
            self.gateway.stop()
        finally:
            if self.production:
                self.production.close()

    def monitor(self):
        if self.lock.acquire(blocking=False):
            try:
                try:
                    check(self.current_key() == self.key)
                except Exception:
                    self.stop_services()
                    with self.auth_lock:
                        self.sessions.clear()
                    return
                self.gateway.poll()
                self.strategy.poll()
                if not self.closing and not (self.root / "run/restore-journal.json").exists():
                    self.onboarding.monitor()
                if not self.closing and not self._drive_migration_write_blocked():
                    self.migration.auto_retry_pending_sync()
                if self.production:
                    self.production.monitor()
            finally:
                self.lock.release()


class Handler(BaseHTTPRequestHandler):
    def log_message(self, *args):
        pass  # Never log a request line, body, headers or raw parser errors.

    def reply(self, status, data, content_type="application/json", extra_headers=None):
        raw = data if isinstance(data, bytes) else json.dumps(data).encode()
        self.send_response(status)
        self.send_header("Cache-Control", "no-store")
        self.send_header("Content-Type", content_type + "; charset=utf-8")
        self.send_header("Content-Length", str(len(raw)))
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("Referrer-Policy", "no-referrer")
        self.send_header("X-Frame-Options", "DENY")
        self.send_header(
            "Content-Security-Policy",
            "default-src 'none'; script-src 'self'; style-src 'self'; connect-src 'self'; base-uri 'none'; form-action 'none'; frame-ancestors 'none'",
        )
        if extra_headers:
            for name, value in extra_headers:
                self.send_header(name, value)
        self.end_headers()
        self.wfile.write(raw)

    def send_error(self, code, message=None, explain=None):
        self.reply(code, {"error": "invalid"})

    def origin(self):
        host = f"127.0.0.1:{getattr(self.server, 'server_port')}"
        check(self.headers.get_all("Host") == [host], "origin")
        return "http://" + host

    def check_same_origin(self):
        check(
            self.headers.get_all("Origin") == [self.origin()]
            and self.headers.get("Sec-Fetch-Site", "same-origin") == "same-origin",
            "origin",
        )

    def bearer_token(self):
        auth = self.headers.get_all("Authorization", [])
        check(len(auth) == 1 and auth[0].startswith("Bearer ") and len(auth[0]) <= 1024, "auth")
        return auth[0][7:]

    def do_GET(self):
        try:
            self.origin()
            name, kind = STATIC[self.path]
            raw = (RESOURCES / name).read_bytes()
        except Exception:
            self.send_error(404)
            return
        self.reply(200, raw, kind)

    def renew_data(self, app):
        self.check_same_origin()
        check("Transfer-Encoding" not in self.headers)
        lengths = self.headers.get_all("Content-Length", [])
        if lengths:
            check(len(lengths) == 1 and lengths[0].isdigit() and int(lengths[0]) <= 1024)
            if int(lengths[0]) > 0:
                self.rfile.read(int(lengths[0]))
        check(not is_background_poll(self.headers), "background_poll_cannot_renew")
        token = self.bearer_token()
        app.authenticate("renew", token)
        expires_in = app.session_expires_in(token)
        return {"expiresIn": expires_in, "expires_in": expires_in}, expires_in

    def request_data(self, app):
        if self.path == "/api/session/renew":
            return self.renew_data(app)
        check(self.path == "/api", "origin")
        self.check_same_origin()
        check(
            self.headers.get_all("Content-Type") == ["application/json"]
            and "Transfer-Encoding" not in self.headers
        )
        lengths = self.headers.get_all("Content-Length", [])
        check(len(lengths) == 1 and lengths[0].isdigit() and 0 < int(lengths[0]) <= 131072)
        token = self.bearer_token()
        body = decode(self.rfile.read(int(lengths[0])))
        fields(body, "action", "args", "revision")
        action = body["action"]
        check(type(action) is str)
        if action == "login":
            session = app.authenticate("login", token)
            expires_in = app.session_expires_in(session)
            # Status also supervises children. Serialize first login with monitor and grants.
            return (
                {
                    "session": session,
                    "expiresIn": expires_in,
                    "expires_in": expires_in,
                    **app.dispatch("status", {}, "", session),
                },
                expires_in,
            )
        if action == "logout":
            app.authenticate("logout", token)
            return {}, None
        background_poll = is_background_poll(self.headers)
        explicit_user = has_explicit_user_action(self.headers)
        should_renew = (not background_poll) and (action not in PASSIVE_ACTIONS or explicit_user)
        app.authenticate(action, token, renew=should_renew)
        result = app.dispatch(action, body["args"], body["revision"], token, renew=False)
        expires_in = app.session_expires_in(token)
        return result, expires_in

    def _finish_api(self, fn):
        try:
            result, expires_in = fn(getattr(self.server, "console"))
        except Refused as error:
            code = str(error)
            payload: dict[str, object] = {"error": code}
            if error.details:
                payload["details"] = error.details
                payload["fields"] = [d["field"] for d in error.details if d.get("field")]
            if error.current_state is not None:
                payload["current_state"] = error.current_state
            self.reply(
                {"auth": 401, "origin": 403, "rate": 429, "busy": 409}.get(code, 400),
                payload,
            )
        except Exception:
            self.reply(400, {"error": "invalid"})
        else:
            extra = (
                [(SESSION_EXPIRES_IN_HEADER, str(expires_in))] if expires_in is not None else None
            )
            self.reply(200, result, extra_headers=extra)

    def do_POST(self):
        self._finish_api(self.request_data)

    def do_PUT(self):
        def handle_put(app):
            check(self.path == "/api/session", "origin")
            return self.renew_data(app)

        self._finish_api(handle_put)


class Server(ThreadingHTTPServer):
    daemon_threads = False

    def __init__(self, app, port=PORT):
        self.console = app
        self.slots = threading.BoundedSemaphore(12)
        super().__init__(("127.0.0.1", port), Handler)

    def handle_error(self, request, client_address):
        pass

    def process_request(self, request, client_address):
        if not self.slots.acquire(blocking=False):
            self.shutdown_request(request)
            return
        assert isinstance(request, socket.socket)
        request.settimeout(8)
        super().process_request(request, client_address)

    def process_request_thread(self, request, client_address):
        try:
            super().process_request_thread(request, client_address)
        finally:
            self.slots.release()

    def service_actions(self):
        self.console.monitor()


def main():
    os.umask(0o077)
    check(os.geteuid() != 0)
    root = Path(os.environ["FERTILE_ROOT"])
    check(root.is_absolute() and root.resolve() == root)
    action = sys.argv[1]
    if action == "ready":
        ready = private_dir(root / "secrets") / ".host-setup.ready"
        if ready.exists():
            pid = read(ready, 12).decode()
            check(pid.isdigit())
            print(pid)
        return
    if action != "serve":
        initialize(private_dir(root / "secrets"), action, sys.stdout)
        return
    release = Path(__file__).resolve().parents[2]
    check(release == (root / "current").resolve() and release.parent == root / "releases")
    app = Console(root, release)
    with exclusive(root / "run/host-setup.lock", create=True), Server(app) as server:
        app.config.recover()
        signal.signal(signal.SIGTERM, lambda *_: sys.exit(0))
        ready = app.config.directory / ".host-setup.ready"
        try:
            if app.production:
                app.production.start()
            app.strategy.resume()
            write(ready, str(os.getpid()).encode())
            with holder_service(app):
                server.serve_forever()
        finally:
            app.closing = True
            ready.unlink(missing_ok=True)
            # Do not let an in-flight console request consume the cleanup window.
            if app.production:
                app.production.request_shutdown()
            with app.lock:
                app.stop_services(shutdown=True)


if __name__ == "__main__":
    try:
        main()
    except Exception:
        sys.exit("无法启动主机配置。请核对运行身份、私有目录、令牌、依赖及本机 8091 端口。")
