"""Production Web to setup RPC. The local HTTP service is never proxied."""

from contextlib import contextmanager
import hmac
import json
import os
import re
import socket
from socketserver import StreamRequestHandler, ThreadingUnixStreamServer
import stat
import struct
import threading
import time

from host_config import Refused, check, decode, fields, private_dir, read, sync
from ibkr_config import CHANNEL_SECRETS


SENSITIVE = {
    "ibkr-channel",
    "theta",
    "databento",
    "production",
    "market-intent",
    "market-permission",
    "catalog-restore",
    "catalog-sync",
    "external-source-toggle",
    "migrate-history-plaintext",
    "drive",
    "drive-export",
    "age-bind",
    "age-rotate",
    "age-unlock-apply",
    "plain-config-save",
    "library",
    "restore",
    "remove-credential",
}
ALLOWED = SENSITIVE | {
    "status",
    "market-availability",
    "source-switch-preview",
    "drive-discover",
    "drive-confirm-root",
    "migration-probe",
    "age-unlock-preview",
    "age-retry-sync",
    "takeover-verify",
    "drive-migration-preflight",
    "drive-migration-status",
    "list",
    "backup",
    "preview",
    "probe-channel",
    "enable-channel-authorization",
    "disable-channel-authorization",
    "arm-channel-orders",
    "stop-channel-orders",
    "login-channel-gateway",
    "stop-channel-gateway",
    "stop-new-orders",
    "strategy-source",
    "login-gateway",
    "retry-gateway",
    "stop-gateway",
    "pull",
    "sdk",
    "stop",
    "stop-orders",
    "reconcile",
    "research-status",
    "research-preflight",
    "research-save",
    "research-enable",
    "research-disable",
}


def remove_credential(app, args):
    """Only named, idle integrations. Never remove a ledger or storage key."""
    fields(args, "source")
    target = args["source"]
    cfg = app.config
    if target == "smtp":
        app.mail.remove()
        return
    strategy = app.strategy
    from production_policy import current, remote_enabled, research_snapshot_enabled

    settings = current(cfg)
    if target == "ibkr":
        check(
            not app.gateway.processes and not settings["ib"] and not strategy.auto.exists(), "busy"
        )
        check(strategy.source != "ib", "ib_source")
        with strategy.reconciled():
            unlink_secret(cfg.ib)
    elif target in CHANNEL_SECRETS:
        check(not app.gateway.channels[target]["processes"], "busy")
        if cfg.market_channel == target:
            check(not settings["ib"], "busy")
            unlink_secret(cfg.market_selection)
        app.onboarding.stop(target)
        if os.path.lexists(strategy.subaccounts.auth_state_path):
            strategy.subaccounts.disable_channel_authorization(
                target, operator="holder", reason="credentials_removed"
            )
        else:
            strategy.subaccounts.disarm_channel(target)
        app.channel_probes.pop(target, None)
        unlink_secret(cfg.directory / CHANNEL_SECRETS[target])
    elif target == "databento":
        check(not settings.get("databento", False), "busy")
        unlink_secret(cfg.directory / "databento-key")
    elif target == "theta":
        check(settings["theta"] == "off", "busy")
        unlink_secret(cfg.theta)
    elif target == "drive":
        check(
            not remote_enabled(settings)
            and not research_snapshot_enabled(settings)
            and not settings["drive_colab_enabled"],
            "busy",
        )
        app.ticket = None
        unlink_secret(app.drive.path)
    elif target == "library":
        check(strategy.manual_sync_allowed(), "sync_mode")
        unlink_secret(cfg.directory / "paper-strategies.conf")
    else:
        raise Refused("invalid")
    if app.production:
        app.production.changed()


def unlink_secret(path):
    read(path)
    path.unlink()
    sync(path.parent)


def invoke(app, request):
    fields(request, "binding", "action", "args", "revision", "confirmation")
    binding = request["binding"]
    check(type(binding) is str and re.fullmatch("[0-9a-f]{64}", binding), "auth")
    action = request["action"]
    check(type(action) is str and action in ALLOWED)
    with app.auth_lock:
        check(hmac.compare_digest(app.key, app.current_key()), "auth")
        if action in SENSITIVE:
            from hashlib import sha256

            confirmation = request["confirmation"]
            check(type(confirmation) is str and 0 < len(confirmation) <= 1024, "auth")
            app.verify_key(sha256(confirmation.encode()).digest(), time.monotonic())
        else:
            check(request["confirmation"] is None)
    # The binding is derived from the validated Web session, never from the
    # browser's JSON. It cannot authenticate on the loopback HTTP service.
    return app.dispatch(action, request["args"], request["revision"], "web:" + binding, holder=True)


class _Handler(StreamRequestHandler):
    def handle(self):
        try:
            self.request.settimeout(8)
            _, uid, _ = struct.unpack(
                "3i", self.request.getsockopt(socket.SOL_SOCKET, socket.SO_PEERCRED, 12)
            )
            check(uid == os.getuid(), "auth")
            raw = self.rfile.read(131073)
            check(0 < len(raw) <= 131072)
            result = invoke(getattr(self.server, "app"), decode(raw))
        except Refused as error:
            result: dict[str, object] = {"error": str(error)}
            if error.details:
                result["details"] = error.details
                result["fields"] = [d["field"] for d in error.details if d.get("field")]
            if error.current_state is not None:
                result["current_state"] = error.current_state
        except Exception:
            result = {"error": "invalid"}
        self.wfile.write(json.dumps(result, allow_nan=False).encode())


class _Server(ThreadingUnixStreamServer):
    def handle_error(self, request, client_address):
        pass  # no request body, exception details or credentials in logs


@contextmanager
def holder_service(app):
    if not app.production:
        yield
        return
    path = private_dir(app.root / "run/production") / "holder.sock"
    if os.path.lexists(path):
        info = path.lstat()
        check(stat.S_ISSOCK(info.st_mode) and info.st_uid == os.getuid(), "unsafe")
        path.unlink()  # protected by the existing host-setup process lock
    with _Server(str(path), _Handler) as server:
        path.chmod(0o600)
        setattr(server, "app", app)
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
            yield
        finally:
            server.shutdown()
            thread.join()
            path.unlink(missing_ok=True)
