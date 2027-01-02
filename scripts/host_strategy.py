"""Manage only the fixed local strategy processes owned by this console."""

from contextlib import closing, contextmanager
import hashlib
import json
import os
from pathlib import Path
import re
import shutil
import sqlite3
import subprocess
import tempfile

from host_config import Refused, check, decode, exclusive, fields, private_dir, read, write, sync
from host_subaccounts import DualChannelSubAccountSupervisor
from ibkr_config import load_ibkr
import production_market
from runtime_root import (
    host_database_binding,
    market_data,
    read_settings,
    restored_strategy_data,
    strategy_database_version,
)


def sha(raw):
    return hashlib.sha256(raw).hexdigest()


def command(argv, env, code, timeout=40):
    try:
        subprocess.run(
            argv,
            env=env,
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            check=True,
            timeout=timeout,
        )
    except (OSError, subprocess.SubprocessError):
        raise Refused(code) from None


class Strategy:
    def __init__(self, config, release):
        self.config = config
        self.root = config.root
        self.release = release
        self.bin = release / "finance/scripts"
        self.session = private_dir(self.root / "strategy-session")
        self.local_feed = self.session / "ib.enabled"
        self.auto = self.session / "signals.enabled"
        self.path = self.session / "selection.json"
        self.sdk = self.session / ("sdk-" + release.name) / "bin/python"
        self.settings = read_settings(self.root / "config/runtime.env")
        self.base = market_data(self.root, self.settings)
        self.source, self.data = self.data_source()
        self.env = {
            "HOME": str(self.root),
            "PATH": os.environ["PATH"],
            "LANG": "C.UTF-8",
            "FINANCE_PYTHON": str(release / "runtime/venv/bin/python"),
            "FINANCE_STRATEGY_BIN": str(release / "bin/finance-strategy"),
            "FERTILE_DATA_ROOT": str(self.data),
            "FERTILE_MARKET_SOURCE": self.source,
            "FERTILE_ROOT": str(self.root),
            "FERTILE_PROFILE": self.settings.get("FERTILE_PROFILE", "stable"),
            "FINANCE_CONFIG_DIR": str(release / "finance/config"),
            "PYTHONDONTWRITEBYTECODE": "1",
        }
        if os.environ.get("LD_LIBRARY_PATH"):
            self.env["LD_LIBRARY_PATH"] = os.environ["LD_LIBRARY_PATH"]
        self.failure = ""
        self.subaccounts = DualChannelSubAccountSupervisor(self)

    @property
    def children(self):
        return self.subaccounts.workers.children

    def data_source(self):
        if not os.path.lexists(self.local_feed):
            return self.base
        check(
            self.base == ("replay", self.root / "data/replay")
            and read(self.local_feed) == b"ib-v1\n",
            "ib_source",
        )
        # Use the regular IB data root and ledger, never the replay subdirectory.
        return "ib", self.root / "data"

    def legacy_feed_retired(self):
        return production_market.supported(self.release)

    def configure_source(self, enabled):
        check(type(enabled) is bool and not self.children, "busy")
        check(
            self.base == ("replay", self.root / "data/replay")
            and read_settings(self.root / "config/runtime.env") == self.settings,
            "ib_source",
        )
        self.auto.unlink(missing_ok=True)
        if enabled:
            read(self.config.ib, 8192)
            check(load_ibkr(self.root, read=False).allowed_account, "account")
            write(self.local_feed, b"ib-v1\n")
        else:
            with self.reconciled():
                self.local_feed.unlink(missing_ok=True)
                sync(self.session)
        self.source, self.data = self.data_source()
        self.env.update(FERTILE_MARKET_SOURCE=self.source, FERTILE_DATA_ROOT=str(self.data))
        self.failure = ""

    @contextmanager
    def reconciled(self, replacement=None):
        """Keep the prior account's ledger available until its pending orders are settled."""
        if not os.path.lexists(self.config.ib):
            yield
            return
        read(self.config.ib, 8192)
        old = load_ibkr(self.root, read=False)
        account = old.allowed_account
        if not account or (
            replacement and replacement["account"] == account and replacement["mode"] == old.mode
        ):
            # A credential refresh for this exact account may be needed to reconcile.
            yield
            return
        data = self.data if self.source == "ib" else self.root / "data"
        directory = data / "finance-state/decisions"
        ledger = directory / f"{old.mode}-{sha(account.encode())[:24]}.sqlite3"
        check(ledger.resolve() == ledger, "unsafe")
        if not ledger.exists():
            yield
            return
        with exclusive(ledger):
            try:
                with closing(
                    sqlite3.connect(ledger.as_uri() + "?mode=ro", uri=True, timeout=1)
                ) as db:
                    pending = db.execute(
                        "SELECT 1 FROM executions WHERE status='pending' LIMIT 1"
                    ).fetchone()
                check(pending is None, "pending")
            except sqlite3.Error:
                raise Refused("pending") from None
            yield

    def sdk_install(self):
        uv = shutil.which("uv")
        check(uv and self.sdk.parents[1].parent == self.session, "sdk")
        check(not os.path.lexists(self.sdk.parents[1]), "sdk")
        lock = self.release / "fertile/deploy/setup/requirements-sdk.txt"
        with tempfile.TemporaryDirectory(dir=self.session) as temp:
            dest = Path(temp) / "sdk"
            common = [uv, "--no-config", "--no-cache", "--no-python-downloads"]
            downloads = {
                **self.env,
                **{
                    k: os.environ[k]
                    for k in ("HTTPS_PROXY", "NO_PROXY", "SSL_CERT_FILE")
                    if k in os.environ
                },
            }
            command(
                [*common, "venv", "--relocatable", "--python", self.env["FINANCE_PYTHON"], dest],
                self.env,
                "sdk",
            )
            command(
                [
                    *common,
                    "pip",
                    "install",
                    "--python",
                    dest / "bin/python",
                    "--no-deps",
                    "--only-binary",
                    ":all:",
                    "--require-hashes",
                    "-r",
                    lock,
                ],
                downloads,
                "sdk",
                120,
            )
            command(
                [dest / "bin/python", "-I", "-B", "-c", "import ibapi.client, google.protobuf"],
                self.env,
                "sdk",
            )
            dest.rename(self.sdk.parents[1])

    def manual_sync_allowed(self):
        """A running console cannot reuse a stale configuration to edit a publisher."""
        try:
            current = read_settings(self.root / "config/runtime.env")
            return (
                self.settings == current
                and current.get("FERTILE_ENABLE_STRATEGY_SYNC") == "0"
                and current.get("FERTILE_ENABLE_STRATEGY_PUBLISH", "0") == "0"
                and os.environ.get("FERTILE_HOST_SYNC_MANAGED", "0") == "0"
                and not restored_strategy_data(self.root, current)
                and os.environ.get("FERTILE_HOST_SYNC_DB_VERSION", "")
                == host_database_binding(strategy_database_version(self.root))
            )
        except (ValueError, OSError):
            return False

    def pull(self):
        check(self.manual_sync_allowed(), "sync_mode")
        self.ready()
        path = self.config.directory / "paper-strategies.conf"
        read(path)
        check(self.manual_sync_allowed(), "sync_mode")
        command(
            [self.bin / "finance-strategies", "sync", "--config", path, "--pull-only"],
            self.env,
            "sync",
            150,
        )
        self.last_pull_result = "ok"

    @staticmethod
    def check_policy(policy, plan, target):
        check(
            policy.get("plan_sha256") == plan
            and type(policy.get("contracts")) is dict
            and list(policy["contracts"]) == [target]
            and type(policy["contracts"][target]) is int
            and 0 < policy["contracts"][target] < 2**31 - 1
            and all(
                type(policy.get(key)) is int and policy[key] > 0
                for key in (
                    "max_shares",
                    "max_session_buys",
                    "max_signal_age_seconds",
                    "max_deviation_bps",
                )
            )
            and all(
                type(policy.get(key)) is str
                and re.fullmatch(r"[0-9]{1,25}(?:\.[0-9]{1,18})?", policy[key])
                for key in ("max_order_usd", "max_session_buy_usd")
            ),
            "policy",
        )

    def summary(self):
        if not self.path.exists():
            return None
        item, folder = self.selection()
        target = decode(read(folder / "plan.json"))["instruments"]["target"]
        limits = None
        if item["policy"]:
            policy = decode(read(folder / "policy.json"))
            self.check_policy(policy, item["plan"], target)
            limits = {
                k: policy[k]
                for k in (
                    "max_shares",
                    "max_order_usd",
                    "max_session_buys",
                    "max_session_buy_usd",
                    "max_signal_age_seconds",
                    "max_deviation_bps",
                )
            }
            limits["con_id"] = policy["contracts"][target]
        return dict(plan=item["plan"], target=target, limits=limits)

    def credential_generation(self):
        # Bind even a read-only grant to the local credential file. Never hash a
        # short account number or expose the username in the selection record.
        ib = self.config.ib.lstat()
        return [ib.st_dev, ib.st_ino, ib.st_ctime_ns]

    def selection(self):
        item = decode(read(self.path))
        fields(item, "plan", "asset", "grant", "policy", "generation")
        check(item["generation"] == self.credential_generation(), "rebind")
        folder = self.session / sha(json.dumps(item, sort_keys=True).encode())
        check(item["asset"] in ("etf", "stock"), "plan")
        for name in ("plan", "grant", "policy"):
            if name != "policy" or item[name]:
                check(sha(read(folder / (name + ".json"))) == item[name], "plan")
        return item, folder

    def ready(self):
        check(
            self.source == "ib"
            and self.data.resolve() == self.data
            and self.data.is_dir()
            and not self.session.is_relative_to(self.data)
            and (self.source, self.data) == self.data_source()
            and self.settings == read_settings(self.root / "config/runtime.env"),
            "ib_source",
        )
        read(self.config.ib, 8192)
        cfg = load_ibkr(self.root, address=self.settings.get("IB_GATEWAY_ADDRESS"), read=False)
        check(cfg.allowed_account, "account")
        return cfg

    def resume(self):
        self.subaccounts.on_boot_reset()
        if self.auto.exists():
            # A legacy follow marker is never an instruction to arm a channel.
            self.auto.unlink()
            self.failure = "resume"

    def reconcile(self, args):
        fields(args, "mode", "account", "confirm")
        check(not self.subaccounts.workers.executing, "busy")
        cfg = self.ready()
        check(
            args["mode"] == cfg.mode and args["account"] == cfg.allowed_account,
            "account",
        )
        check(self.sdk.is_file(), "sdk")
        item, folder = self.selection()
        check(item["policy"], "policy")
        policy = folder / "policy.json"
        check(cfg.allowed_account is not None, "account")
        env = dict(
            self.env,
            FINANCE_EXECUTION_PYTHON=str(self.sdk),
            IB_ACCOUNT_MODE=cfg.mode,
            IB_ALLOWED_ACCOUNT=cfg.allowed_account,
        )
        live = cfg.mode == "live"
        if live:
            env["IB_LIVE_GATEWAY_ADDRESS"] = "127.0.0.1:4004"
            base = [self.bin / "finance-execute-live", "--policy", policy]
        else:
            env["IB_PAPER_GATEWAY_ADDRESS"] = "127.0.0.1:4003"
            base = [self.bin / "finance-execute", "--mode", "paper", "--policy", policy]
        check(args["confirm"] == "RECONCILE", "confirm")
        command([*base, "--reconcile-only"], env, "reconcile", 90)

    def stop(self, *, orders_only=False, shutdown=False, preserve_authorization=False):
        for channel in self.subaccounts.workers.executing:
            self.subaccounts.workers.revoke(channel)
        if not orders_only and not shutdown:
            self.auto.unlink(missing_ok=True)
        try:
            if shutdown or preserve_authorization:
                reason = "service_shutdown" if shutdown else "stop_new_orders_active"
                self.subaccounts.suspend_channel_execution("live", reason=reason)
            elif os.path.lexists(self.subaccounts.auth_state_path):
                self.subaccounts.disable_channel_authorization("live", reason="operator_stop")
            else:
                self.subaccounts.disarm_channel("live")
        finally:
            if shutdown or preserve_authorization:
                reason = "service_shutdown" if shutdown else "stop_new_orders_active"
                self.subaccounts.suspend_channel_execution("paper", reason=reason)
            elif os.path.lexists(self.subaccounts.auth_state_path):
                self.subaccounts.disable_channel_authorization("paper", reason="operator_stop")
            else:
                self.subaccounts.disarm_channel("paper")
            if shutdown:
                self.subaccounts.close()

    def poll(self):
        self.subaccounts.poll()

    def library_status(self):
        dedicated = (self.config.directory / "paper-strategies.conf").exists()
        discovered_path = None
        version = None
        layout_path = self.root / "run/production/drive-layout.json"
        if layout_path.is_file():
            try:
                layout = decode(read(layout_path, 2 * 1024 * 1024))
                dirs = layout.get("directories") or {}
                strat_dir = dirs.get("strategies")
                if isinstance(strat_dir, dict) and strat_dir.get("status") == "present":
                    discovered_path = str(strat_dir.get("path", "strategies"))
                    version = strat_dir.get("version") or f"entries:{strat_dir.get('entries', 0)}"
            except (OSError, ValueError, Refused):
                pass
        if not discovered_path and (self.config.directory / "setup-rclone.conf").exists():
            discovered_path = "strategies"
        if dedicated:
            source = "dedicated"
            sync_status = "manual_readonly" if self.manual_sync_allowed() else "managed_sync"
        elif discovered_path:
            source = "discovered"
            sync_status = "discovered_from_drive"
        else:
            source = "none"
            sync_status = "unconfigured"
        return {
            "source": source,
            "discoveredPath": discovered_path,
            "version": version,
            "syncStatus": sync_status,
            "lastPullResult": getattr(self, "last_pull_result", "none"),
            "grantsTradingAuthority": False,
        }

    def status(self):
        try:
            summary = self.summary()
        except Refused as exc:
            summary = None
            self.failure = "rebind" if str(exc) == "rebind" else "plan"
        except Exception:
            summary = None
            self.failure = "plan"
        return {
            "localFeed": self.local_feed.exists(),
            "ibFeedRetired": self.legacy_feed_retired(),
            "baseSource": self.base[0],
            "summary": summary,
            "signals": False,
            "following": False,
            "orders": False,
            "liveMinutes": None,
            "auto": self.auto.exists(),
            "sdk": self.sdk.is_file(),
            "selected": summary is not None,
            "probed": False,
            "failure": self.failure,
            "channels": self.subaccounts.summary(),
            "strategyLibrary": self.library_status(),
        }
