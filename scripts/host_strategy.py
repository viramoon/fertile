"""Manage only the fixed local strategy processes owned by this console."""

from contextlib import closing, contextmanager, suppress
import hashlib
import json
import os
from pathlib import Path
import re
import shutil
import signal
import sqlite3
import subprocess
import tempfile
import time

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
        self.stream = self.session / "stream.ndjson"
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
        self.children = {}
        self.failure = ""
        self.permit = None
        self.binding = ""
        self.live_deadline = None
        self.subaccounts = DualChannelSubAccountSupervisor(self)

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
        self.permit = None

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

    def check_grant(self, folder):
        command(
            [
                self.env["FINANCE_PYTHON"],
                "-B",
                "-c",
                "from pathlib import Path; from fertile_finance.runtime.paper_feed import grant_label; "
                "import sys; grant_label(Path(sys.argv[1]))",
                folder / "grant.json",
            ],
            dict(self.env, PYTHONPATH=str(self.release / "finance/python")),
            "grant",
        )

    def collector(self, cfg, folder):
        # Recheck permissions before starting capture, including on restart.
        self.check_grant(folder)
        instruments = decode(read(folder / "plan.json"))["instruments"]
        symbols = sorted(set(instruments.values()))
        check(
            symbols
            and all(
                re.fullmatch(r"[A-Z][A-Z0-9-]{0,15}\.(?:XNYS|XNAS|ARCX|ARCA|NASDAQ|NYSE)", s)
                for s in symbols
            ),
            "subscriptions",
        )
        path = self.session / "collector.yaml"
        source = self.release / "finance/config/collector/ib-cloudbox.yaml"
        template = source.read_text()
        cfg_text, count = re.subn(
            r"(?m)^instruments: .*?$", "instruments: " + json.dumps(symbols), template
        )
        check(count == 1 and "\nsource: ib\n" in cfg_text, "collector")
        write(path, cfg_text.encode())
        env = dict(
            self.env,
            IB_ACCOUNT_MODE=cfg.mode,
            IB_ALLOWED_ACCOUNT=cfg.allowed_account,
            IB_GATEWAY_ADDRESS=cfg.address,
            FINANCE_COLLECTOR_CONFIG=str(path),
            FINANCE_COLLECTOR_BIND="127.0.0.1:8083",
        )
        started = time.time_ns()
        self.spawn("collector", [self.release / "bin/finance-collector"], env)
        status = self.data / "finance-state/collector/status.json"
        for _ in range(150):
            check(self.children["collector"].poll() is None, "collector")
            if status.is_file() and status.stat().st_mtime_ns >= started:
                check(
                    decode(status.read_bytes()).get("source") in ("ib", "ib-realtime"), "collector"
                )
                return
            time.sleep(0.1)
        raise Refused("collector")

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

    def select(self, args):
        self.ready()
        fields(args, "binding", "grant", "policy", "asset")
        check(args["asset"] in ("etf", "stock"), "plan")
        raw = args["binding"].encode()
        check(len(raw) <= 4096 and decode(raw).get("kind") == "PaperBinding", "plan")
        grant = args["grant"].encode()
        policy = args["policy"].encode()
        check(len(grant) <= 4096 and len(policy) <= 65536, "plan")
        decode(grant)
        # Recompile from the verified local library. Do not allow experimental bindings.
        with tempfile.TemporaryDirectory(dir=self.session) as temp:
            stage = Path(temp)
            write(stage / "grant.json", grant)
            self.check_grant(stage)
            write(stage / "binding", raw)
            command(
                [
                    self.bin / "finance-strategies",
                    "bind",
                    "--input",
                    stage / "binding",
                    "--output",
                    stage / "plan.json",
                ],
                self.env,
                "plan",
            )
            plan = sha(read(stage / "plan.json"))
            target = decode(read(stage / "plan.json"))["instruments"]["target"]
            if policy:
                self.check_policy(decode(policy), plan, target)
                write(stage / "policy.json", policy)
            contents = {
                "plan": plan,
                "grant": sha(grant),
                "policy": sha(policy) if policy else None,
                "asset": args["asset"],
                "generation": self.credential_generation(),
            }
            folder = self.session / sha(json.dumps(contents, sort_keys=True).encode())
            # A decision DB and stream may not silently change bindings.
            if self.stream.exists():
                check(
                    self.path.exists() and self.selection(previous=True)[0]["plan"] == plan,
                    "window",
                )
            if not folder.exists():
                stage.rename(folder)
            self.auto.unlink(missing_ok=True)
            write(self.path, json.dumps(contents).encode())
            self.selection()
            self.failure = ""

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

    def selection(self, *, previous=False):
        item = decode(read(self.path))
        fields(item, "plan", "asset", "grant", "policy", "generation")
        check(previous or item["generation"] == self.credential_generation(), "rebind")
        folder = self.session / sha(json.dumps(item, sort_keys=True).encode())
        check(item["asset"] in ("etf", "stock"), "plan")
        for name in ("plan", "grant", "policy"):
            if name != "policy" or item[name]:
                check(sha(read(folder / (name + ".json"))) == item[name], "plan")
        return item, folder

    def stamp(self):
        return sha(
            read(self.path) + f"{self.credential_generation()}/{self.data}/{self.source}".encode()
        )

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

    def spawn(self, key, argv, env, approval=None):
        check(key not in self.children, "busy")
        child = subprocess.Popen(
            argv,
            env=env,
            cwd=self.release / "finance",
            stdin=subprocess.PIPE if approval else subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            start_new_session=True,
        )
        self.children[key] = child
        if approval:
            assert child.stdin is not None
            child.stdin.write(json.dumps(approval).encode() + b"\n")
            child.stdin.flush()

    def start(self, auto):
        check(type(auto) is bool and not self.children, "busy")
        # Also guard auto-resume of a pre-migration binding. Keep the original
        # data root and pending-order reconciliation available for that binding.
        check(not self.legacy_feed_retired(), "ib_retired")
        check(
            not self.subaccounts.workers.children
            and not any(self.subaccounts.armed_channels.values()),
            "busy",
        )
        cfg = self.ready()
        item, folder = self.selection()
        self.binding = self.stamp()
        args = ["--plan", folder / "plan.json", "--replay", self.stream, "--follow"]
        feed = [
            self.bin / "finance-paper-feed",
            *args,
            "--asset",
            item["asset"],
            "--grant",
            folder / "grant.json",
        ]
        if self.settings.get("FERTILE_ENABLE_MARKET_RADAR") == "1":
            feed.extend(["--radar-file", self.config.directory / "market-radar.yaml"])
        self.failure = ""
        self.auto.unlink(missing_ok=True)
        try:
            if self.local_feed.exists():
                self.collector(cfg, folder)
            self.spawn("feed", feed, self.env)
            for _ in range(150):
                check(self.children["feed"].poll() is None, "feed")
                if self.stream.is_file():
                    break
                time.sleep(0.1)
            check(self.stream.is_file(), "feed")
            self.spawn("signals", [self.bin / "finance-decision", *args], self.env)
            time.sleep(0.35)
            check(all(p.poll() is None for p in self.children.values()), "signals")
            if auto:
                write(self.auto, self.binding.encode())
        except Exception:
            self.stop()
            raise

    def resume(self):
        # Never auto-restore Paper or Live order execution on boot or service restart.
        self.subaccounts.on_boot_reset()
        if self.auto.exists():
            try:
                check(read(self.auto).decode() == self.stamp(), "changed")
                self.start(True)
            except Exception:
                self.failure = "resume"

    def heartbeat(self, plan):
        path = self.data / "finance-state/decisions/decisions.sqlite3"
        check(path.resolve() == path and path.is_file(), "signals")
        with closing(sqlite3.connect(path.as_uri() + "?mode=ro", uri=True, timeout=1)) as db:
            row = db.execute(
                "SELECT state,plan_sha256,following,at_ns FROM trial_heartbeat WHERE id=1"
            ).fetchone()
        check(
            row
            and row[:3] == ("following", plan, 1)
            and 0 <= time.time_ns() - row[3] <= 45_000_000_000,
            "signals",
        )

    def orders(self, action, args):
        fields(args, "mode", "account", "confirm")
        if action != "reconcile":
            check(
                not self.subaccounts.workers.children
                and not any(self.subaccounts.armed_channels.values()),
                "busy",
            )
        else:
            check(not self.subaccounts.workers.executing, "busy")
        cfg = self.ready()
        check(
            args["mode"] == cfg.mode
            and args["account"] == cfg.allowed_account
            and "orders" not in self.children,
            "account",
        )
        check(self.sdk.is_file(), "sdk")
        item, folder = self.selection()
        check(item["policy"], "policy")
        policy = folder / "policy.json"
        plan = folder / "plan.json"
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
        if action == "reconcile":
            check(args["confirm"] == "RECONCILE", "confirm")
            self.permit = None
            command([*base, "--reconcile-only"], env, "reconcile", 90)
            return
        expected = {"signals", "feed"} | ({"collector"} if self.local_feed.exists() else set())
        check(set(self.children) == expected and self.binding == self.stamp(), "signals")
        self.heartbeat(item["plan"])
        checked = [*base, "--minute-plan", plan]
        if action == "probe":
            self.permit = None
            command([*checked, "--check"], env, "policy")
            probe = [*checked, "--probe"]
            if not live:
                contracts = decode(read(policy))["contracts"]
                check(len(contracts) == 1, "policy")
                probe.append(next(iter(contracts)))
            command(probe, env, "probe", 90)
            self.permit = time.monotonic() + 90
            return
        check(action == "orders" and args["confirm"] == cfg.mode.upper(), "confirm")
        check(not self.subaccounts.globally_stopped(), "stop_new_orders")
        check(self.permit and time.monotonic() < self.permit, "probe")
        self.permit = None
        self.failure = ""
        try:
            if live:
                self.live_deadline = time.monotonic() + 8 * 3600
                approval = dict(
                    action="authorize_live_orders",
                    account=cfg.allowed_account,
                    plan_sha256=item["plan"],
                    policy_sha256=item["policy"],
                    issued_ns=time.time_ns(),
                )
                self.spawn("orders", [*checked, "--follow"], env, approval)
            else:
                self.spawn(
                    "orders", [*base, "--follow", "--intraday", "--verify-every", "300"], env
                )
            time.sleep(0.35)
            check(self.children["orders"].poll() is None, "orders")
        except Exception:
            self.stop(orders_only=True)
            raise

    def stop(self, *, orders_only=False, shutdown=False):
        self.permit = None
        self.live_deadline = None
        for channel in self.subaccounts.workers.executing:
            self.subaccounts.workers.revoke(channel)
        if not orders_only and not shutdown:
            self.auto.unlink(missing_ok=True)
        for name in ("orders",) if orders_only else ("orders", "signals", "feed", "collector"):
            child = self.children.get(name)
            if child is None:
                continue
            if child.stdin:
                with suppress(BrokenPipeError):
                    child.stdin.close()
            if child.poll() is None:
                try:
                    if not child.stdin:
                        os.killpg(child.pid, signal.SIGTERM)
                    child.wait(timeout=15)
                except ProcessLookupError:
                    child.wait(timeout=2)
                except subprocess.TimeoutExpired:
                    with suppress(ProcessLookupError):
                        os.killpg(child.pid, signal.SIGKILL)
                    child.wait(timeout=5)
            del self.children[name]
        try:
            self.subaccounts.disarm_channel("live")
        finally:
            self.subaccounts.disarm_channel("paper")
            if shutdown:
                self.subaccounts.close()

    def poll(self):
        self.subaccounts.poll()
        if not self.children:
            return
        if "orders" in self.children and self.subaccounts.globally_stopped():
            self.stop(orders_only=True)
            self.failure = "stop_new_orders"
        if self.live_deadline is not None and time.monotonic() >= self.live_deadline:
            self.stop(orders_only=True)
            self.failure = "expired"
        try:
            self.ready()
            check(self.binding == self.stamp(), "changed")
            self.selection()
        except Exception:
            self.stop()
            self.failure = "changed"
            return
        for name, child in list(self.children.items()):
            if child.poll() is not None:
                self.stop(orders_only=name == "orders")
                self.failure = name
                break

    def status(self):
        try:
            summary = self.summary()
        except Refused as exc:
            summary = None
            self.failure = "rebind" if str(exc) == "rebind" else "plan"
        except Exception:
            summary = None
            self.failure = "plan"
        following = False
        if "signals" in self.children and summary:
            try:
                self.heartbeat(summary["plan"])
                following = True
            except (Refused, OSError, sqlite3.Error):
                pass
        return {
            "localFeed": self.local_feed.exists(),
            "ibFeedRetired": self.legacy_feed_retired(),
            "baseSource": self.base[0],
            "summary": summary,
            "signals": "signals" in self.children,
            "following": following,
            "orders": "orders" in self.children,
            "liveMinutes": max(0, int((self.live_deadline - time.monotonic()) // 60))
            if self.live_deadline is not None
            else None,
            "auto": self.auto.exists(),
            "sdk": self.sdk.is_file(),
            "selected": summary is not None,
            "probed": bool(self.permit and time.monotonic() < self.permit),
            "failure": self.failure,
            "channels": self.subaccounts.summary(),
        }
