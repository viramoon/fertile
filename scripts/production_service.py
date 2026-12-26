"""Small process owner for a production console. All durable work lives in Finance."""

from contextlib import suppress
import os
import signal
import sqlite3
import socket
import stat
import subprocess
import threading
import time

from host_config import check, decode, private_dir, read, write
from host_drive import folder_id
from ibkr_config import load_ibkr
import production_policy as policy
from production_status import observe, query

RETRY = 60


def listening(port):
    try:
        with socket.create_connection(("127.0.0.1", port), timeout=0.2):
            return True
    except OSError:
        return False


def signal_group(child, sig):
    if child.poll() is None:
        with suppress(ProcessLookupError):
            os.killpg(child.pid, sig)


class Job:
    def __init__(self, name):
        self.name = name
        self.process = None
        self.next = 0
        self.success = False
        self.failed = False
        self.failures = 0

    def retry(self, now, reason):
        self.failed = True
        self.failures += 1
        delay = min(900, RETRY * 2 ** min(4, self.failures - 1))
        self.next = now + delay
        # Keep provider arguments, paths, environment and raw exception text out of journald.
        print("production", self.name, reason, f"retry_in={delay}s", flush=True)
        return "retrying"

    def tick(self, env, cwd, argv, *, interval=None, prepare=None):
        """None for daemons, positive delay for periodic jobs, zero for one pass."""
        now = time.monotonic()
        if self.process is not None:
            status = self.process.poll()
            if status is None:
                return "running" if interval is None else "starting"
            self.process = None
            if status != 0 or interval is None:
                return self.retry(now, f"exit={status}")
            self.failed = False
            self.failures = 0
            self.success = True
            self.next = now + interval if interval else float("inf")
        if now < self.next:
            return "retrying" if self.failed else "running"
        try:
            if prepare:
                prepare()
            self.process = subprocess.Popen(
                argv,
                cwd=cwd,
                env=env,
                start_new_session=True,
                stdin=subprocess.DEVNULL,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
            )
        except (OSError, ValueError):
            return self.retry(now, "start_failed")
        return "starting"


class Production:
    def __init__(self, console):
        self.app = console
        self.root = console.root
        self.config = console.config
        self.release = console.strategy.release
        self.scripts = self.release / "fertile/scripts"
        self.bin = self.release / "finance/scripts"
        self.data = self.root / "data"
        self.ledger = private_dir(self.data / "market-radar")
        self.run = private_dir(self.root / "run/production")
        self.paused = self.run / "gateway.paused"
        self.env = dict(
            console.strategy.env,
            FERTILE_MARKET_SOURCE="ib",
            FERTILE_DATA_ROOT=str(self.data),
            FERTILE_RESEARCH_ROOT=str(self.data / "research"),
        )
        check(
            read(self.config.directory / "production.enabled") == b"production-v1\n", "production"
        )
        # A manually enabled Finance owner is authoritative during migration.
        # Never point a second collector at its journals, Terminal or Gateway.
        self.manual = any(
            console.strategy.settings.get(flag) == "1"
            for flag in ("FERTILE_ENABLE_MARKET_RADAR", "FERTILE_ENABLE_OPTION_HISTORY")
        )
        self.gateway_due = 0
        self.gateway_status = "unconfigured"
        self.gateway_installed = False
        self.jobs = {}
        self.shutdown = threading.Event()
        self.dirty = threading.Event()
        self.thread = threading.Thread(target=self.loop, name="production", daemon=True)
        self.generation = None
        self.last_radar = None
        self.refresh = 0
        self.detail: dict = {}
        self.errors = set()

    def summary(self):
        if self.manual:
            return {"manual": True}
        try:
            result = policy.summary(self.config)
            if not self.config.production.exists():
                for key, value in self.existing_licenses():
                    result[key] = value
            return result
        except Exception:
            return {"invalid": True}

    def existing_licenses(self):
        for file, sql, key in (
            ("minutes-v1.sqlite", "SELECT ib_license FROM handoff WHERE id=1", "ib_license"),
            ("options-v1.sqlite", "SELECT license FROM option_owner WHERE id=1", "theta_license"),
            ("tape-v1.sqlite", "SELECT license FROM tape_owner WHERE id=1", "theta_license"),
        ):
            path = self.ledger / file
            if path.exists():
                try:
                    row = query(path, sql)
                except sqlite3.Error:
                    raise ValueError("license") from None
                check(row and policy.TOKEN.fullmatch(row[0]), "license")
                yield key, row[0]

    def check_settings(self, cfg):
        check(not self.manual, "manual_collection")
        policy.validate(cfg)
        previous = policy.current(self.config)
        if previous["key"]:
            check(
                all(cfg[key] == previous[key] for key in ("primary", "backup", "key", "password"))
                and cfg.get("legacy") == previous.get("legacy"),
                "drive_folder",
            )
        for rkey in ("research_dev", "research_holdout"):
            if previous.get(rkey):
                check(cfg.get(rkey) == previous[rkey], "drive_folder")
        if policy.remote_enabled(cfg):
            policy.drive_profile(self.config, cfg)
        if policy.research_snapshot_enabled(cfg):
            policy.research_drive_profile(self.config, cfg)
        policy.cache_directory(self.config, cfg)
        for key, value in self.existing_licenses():
            if cfg["ib"] if key == "ib_license" else cfg["theta"] != "off":
                check(value == cfg[key], "license")

    def check_drive(self, raw):
        cfg = policy.current(self.config)
        excluded = [
            ("root_folder_id = " + cfg[k]).encode()
            for k in ("primary", "backup", "research_dev", "research_holdout")
            if cfg.get(k)
        ]
        if excluded:
            check(folder_id(raw) not in excluded, "drive_folder")

    def start(self):
        if not self.manual:
            self.thread.start()

    def close(self):
        self.shutdown.set()
        self.changed()
        if self.thread.is_alive():
            self.thread.join(timeout=30)

    def changed(self):
        self.dirty.set()

    def collect_ib(self):
        return not self.manual and policy.current(self.config)["ib"] and self.config.ib.exists()

    def pause_gateway(self):
        write(self.paused, b"paused\n")

    def allow_gateway(self):
        self.paused.unlink(missing_ok=True)
        self.gateway_due = 0

    def monitor(self):
        # Called by the console with its strategy/Gateway lock held. Reconnects,
        # 2FA timeouts and user intervention remain the existing Gateway's job.
        gateway = self.app.gateway
        try:
            desired = self.collect_ib() and not self.paused.exists()
            if not desired:
                if gateway.collection and gateway.processes and not self.app.strategy.children:
                    gateway.stop()
                self.gateway_status = "disabled" if self.paused.exists() else "unconfigured"
            elif not self.gateway_installed:
                self.gateway_status = "starting"
            elif not gateway.processes:
                self.gateway_status = "waiting"
                if time.monotonic() >= self.gateway_due and not self.app.strategy.children:
                    self.gateway_due = time.monotonic() + 300
                    cfg = gateway.credentials(True)
                    gateway.login(cfg.mode, False, collection=True)
            else:
                state = gateway.state()
                self.gateway_status = {
                    "ready": "running",
                    "startup": "starting",
                    "backoff": "retrying",
                    "needs_attention": "attention",
                    "waiting_for_2fa": "waiting",
                }.get(state, "waiting")
        except Exception:
            self.gateway_status = "attention"

    def stop(self, *names):
        children = []
        for name in names:
            job = self.jobs.pop(name, None)
            if job and job.process is not None:
                signal_group(job.process, signal.SIGTERM)
                children.append(job.process)
        deadline = time.monotonic() + 16
        for child in children:
            try:
                child.wait(timeout=max(0, deadline - time.monotonic()))
            except subprocess.TimeoutExpired:
                signal_group(child, signal.SIGKILL)
                child.wait(timeout=4)

    def job(self, name, argv, interval=None, **kwargs):
        self.required.add(name)
        job = self.jobs.setdefault(name, Job(name))
        return job.tick(kwargs.pop("env", self.env), self.root, argv, interval=interval, **kwargs)

    def done(self, name):
        return name in self.jobs and self.jobs[name].success

    def reset_socket(self):
        path = self.run / "radar.sock"
        if os.path.lexists(path):
            info = path.lstat()
            check(stat.S_ISSOCK(info.st_mode) and info.st_uid == os.getuid(), "unsafe")
            with socket.socket(socket.AF_UNIX) as sock:
                sock.settimeout(0.3)
                try:
                    sock.connect(str(path))
                except ConnectionRefusedError:
                    path.unlink()
                else:
                    raise ValueError("radar already active")

    def radar(self, settings, private, connection=None):
        if not settings:
            self.last_radar = None
            return "waiting"
        path = private / "radar.json"
        env = dict(self.env, FINANCE_MARKET_RADAR_FILE=str(path))
        if "ib" in settings:
            if connection is None or not connection.allowed_account:
                raise ValueError("missing collection account")
            env.update(
                IB_GATEWAY_ADDRESS=connection.address,
                IB_ACCOUNT_MODE=connection.mode,
                IB_ALLOWED_ACCOUNT=connection.allowed_account,
            )
        raw = policy.encode(settings)
        if raw != self.last_radar:
            self.stop("radar")
            policy.save(path, raw)
            self.last_radar = raw
        state = self.job(
            "radar",
            [self.release / "bin/finance-api", "serve-radar", self.run / "radar.sock"],
            env=env,
            prepare=self.reset_socket,
        )
        if state == "running" and not (self.run / "radar.sock").is_socket():
            return "starting"
        return state

    def schedule(self, cfg, private):
        states = {}
        jobs = [self.env["FINANCE_PYTHON"], "-I", "-B", self.scripts / "production_jobs.py"]
        ingest = [self.bin / "finance-ingest", "--data-root", self.data]
        history = private / "history.json"
        for key, installer in (
            ("gateway", "install-ibgateway.sh"),
            ("terminal", "install-theta.sh"),
        ):
            states[key] = self.job("install-" + key, ["/bin/bash", self.scripts / installer], 0)
        self.gateway_installed = self.done("install-gateway")
        if self.gateway_installed:
            states["gateway"] = self.gateway_status
        ib = cfg["ib"] and self.config.ib.exists()
        theta = cfg["theta"] != "off" and self.config.theta.exists()
        if self.done("install-terminal"):
            states["terminal"] = "unconfigured"
            if theta:
                if "terminal" not in self.jobs and (listening(25503) or listening(25520)):
                    states["terminal"] = "attention"
                else:
                    state = self.job("terminal", ["/bin/bash", self.scripts / "theta-terminal.sh"])
                    states["terminal"] = (
                        "waiting" if state == "running" and not listening(25503) else state
                    )

        states["drive"] = "unconfigured"
        if self.app.drive.path.exists():
            states["drive"] = self.job(
                "drive",
                [
                    "/usr/bin/rclone",
                    "--config",
                    self.app.drive.path,
                    "--retries",
                    "1",
                    "--low-level-retries",
                    "1",
                    "--contimeout",
                    "10s",
                    "--timeout",
                    "30s",
                    "lsf",
                    "setup:",
                    "--max-depth",
                    "1",
                    "--dirs-only",
                ],
                300,
            )
        states["macro"] = "disabled"
        if cfg["macro_source"]:
            states["macro"] = self.job("macro", [*jobs, "macro"], 300)
        states["research"] = (
            "running" if (self.data / "research/research-v2").is_dir() else "waiting"
        )

        # Recovery may take the radar directory's exclusive lock. Only cold
        # creation waits for it. An installed local ledger always wins.
        cold = False
        restored = {}
        archive = []
        for key in ("ib", "theta"):
            alias = key + "-index"
            if not cfg["archive_" + key]:
                restored[key] = True
                continue
            missing = not self.done("resume-" + key)
            if missing and (
                "resume-" + key not in self.jobs
                or self.jobs["resume-" + key].next <= time.monotonic()
            ):
                self.stop("radar")
            state = self.job(
                "resume-" + key,
                [*ingest, "resume", "--config", history, "--series", alias, "--recover-legacy"],
                0,
            )
            restored[key] = self.done("resume-" + key)
            if not restored[key]:
                cold |= state == "starting"
                archive.append("retrying" if state == "retrying" else "recovering")
                continue
            archive.append(
                self.job(
                    "checkpoint-" + key,
                    [*ingest, "checkpoint", "--config", history, "--series", alias, "--release"],
                    60,
                )
            )
            channels = list(policy.CHANNELS[key])[:-1]
            if key == "theta":
                channels = [
                    name
                    for name in channels
                    if (
                        self.ledger
                        / (
                            "option-days-v1.sqlite"
                            if name in ("theta-oi", "theta-chain")
                            else "tape-v1.sqlite"
                        )
                    ).exists()
                ]
            elif not (self.ledger / "minutes-v1.sqlite").exists():
                channels = []
            if channels:
                archive.append(
                    self.job(
                        "archive-" + key,
                        [
                            *ingest,
                            "archive",
                            "--config",
                            history,
                            "--series",
                            *channels,
                            "--limit",
                            "100",
                            "--release",
                        ],
                        15,
                    )
                )
        if history.exists():
            archive.append(
                self.job("trim", [self.bin / "finance-history", "--config", history, "trim"], 600)
            )
        if cfg["macro_source"]:
            archive.append(states["macro"])
        if policy.research_snapshot_enabled(cfg) and (private / "research-snapshot.json").exists():
            archive.append(self.job("research-snapshot", [*jobs, "research-snapshot"], 120))
        states["archive"] = next(
            (s for s in ("retrying", "recovering", "starting", "running") if s in archive),
            "disabled",
        )

        states["universe"] = "unconfigured"
        minutes = self.ledger / "minutes-v1.sqlite"
        if ib and restored["ib"]:
            if not minutes.exists() and (
                "universe" not in self.jobs or self.jobs["universe"].next <= time.monotonic()
            ):
                self.stop("radar")
            states["universe"] = self.job(
                "universe",
                [*ingest, "automatic", "--approved", "--ib-license", cfg["ib_license"]],
                21600,
            )
            cold |= not minutes.exists() and states["universe"] == "starting"
        ib_ready = ib and restored["ib"] and minutes.exists() and not self.paused.exists()
        connection = None
        if ib_ready:
            # Bad or rotated IB credentials must not block an independent
            # Theta history stream (or the ongoing Drive publications).
            try:
                connection = load_ibkr(self.root, read=False)
                ib_ready = bool(connection.allowed_account)
            except (OSError, ValueError, RuntimeError):
                ib_ready = False
            if not ib_ready:
                states["gateway"] = "attention"
        contracts = {}
        if ib_ready and cfg["vx"]:
            self.job("vx", [*jobs, "vx"], 86400)
            if self.done("vx"):
                contracts = decode(read(self.run / "vx.json"))
            elif self.jobs["vx"].failed:
                states["universe"] = "attention"
        theta_ready = theta and restored["theta"]
        settings = policy.radar(cfg, ib_ready, theta_ready, contracts)
        states["radar"] = self.radar({} if cold else settings, private, connection)
        if not ib and not theta:
            states["radar"] = "unconfigured"
        states["ibkr"] = (
            "unconfigured"
            if not ib
            else "recovering"
            if not restored["ib"]
            else (states["radar"] if ib_ready and states["gateway"] == "running" else "waiting")
        )
        states["theta"] = (
            "unconfigured"
            if not theta
            else "recovering"
            if not restored["theta"]
            else (
                states["terminal"]
                if cfg["theta"] != "pro" or states["terminal"] != "running"
                else states["radar"]
            )
        )
        states["options"] = "unconfigured" if not theta else "waiting"
        if theta_ready and states["terminal"] == "running":
            states["options"] = self.job(
                "options",
                [
                    self.bin / "finance-options",
                    "--config",
                    private / "options.json",
                    "--data-root",
                    self.data,
                    "sync",
                    "--follow",
                ],
            )
            if (self.ledger / "tape-v1.sqlite").exists() and cfg["theta"] == "pro":
                result = self.job("snapshots", [*ingest, "snapshots", "--follow"])
                if result == "retrying":
                    states["options"] = result
        return states

    def tick(self):
        self.required = set()
        if self.dirty.is_set():
            self.dirty.clear()
            self.generation = None
        generation = []
        for path in self.config.paths.values():
            try:
                info = path.lstat()
                generation.append((info.st_ino, info.st_ctime_ns))
            except FileNotFoundError:
                generation.append(None)
        if self.generation != generation:
            self.stop(*(k for k in self.jobs if not k.startswith("install-")))
            cfg = policy.current(self.config)
            self.private = policy.materialize(self.config, cfg)
            self.generation = generation
            self.cfg = cfg
            self.last_radar = None
            self.refresh = 0
        cache = policy.cache_directory(self.config, self.cfg)
        states = self.schedule(self.cfg, self.private)
        self.stop(*(self.jobs.keys() - self.required))
        if time.monotonic() >= self.refresh:
            self.detail, self.errors = observe(
                self.ledger, cache, self.cfg["budget_gib"], run_dir=self.run
            )
            if (
                self.cfg["macro_source"]
                and self.done("macro")
                and (self.run / "events.json").exists()
            ):
                macro_cov = decode(read(self.run / "events.json"))
                wm_file = self.run / "research-snapshot-status.json"
                if wm_file.exists():
                    try:
                        wm_products = decode(read(wm_file)).get("products", {})
                        if isinstance(wm_products, dict) and isinstance(
                            wm_products.get("macro"), str
                        ):
                            macro_cov["research_snapshot_at"] = wm_products["macro"]
                    except Exception:
                        pass
                self.detail["coverage"].append(macro_cov)
            self.refresh = time.monotonic() + 60
        for key in self.errors:
            states[key] = "attention"
        if "research_dispatcher" in self.detail:
            states["research"] = str(self.detail["research_dispatcher"]["status"])
        services = [dict(component=name, state=value) for name, value in states.items()]
        write(self.run / "status.json", policy.encode(dict(self.detail, services=services)))
        pending_total = sum(
            int(row.get("pending", 0)) for row in self.detail.get("coverage", [])
        )
        trading_alert = bool(self.app.strategy.failure) or any(
            states.get(k) == "attention" for k in ("gateway", "ibkr", "radar")
        )
        backlog_tripped = pending_total > 50 or bool(self.errors)
        write(
            self.run / "research-health.json",
            policy.encode(
                dict(
                    healthy=not (backlog_tripped or trading_alert),
                    ingest_backlog_count=pending_total,
                    ingest_backlog_tripped=backlog_tripped,
                    trading_health_alert=trading_alert,
                    observed_at=int(time.time()),
                    reason=(
                        "trading_alert"
                        if trading_alert
                        else ("ingest_backlog_high" if backlog_tripped else "ok")
                    ),
                )
            ),
        )

    def loop(self):
        try:
            while not self.shutdown.is_set():
                try:
                    self.tick()
                except Exception:
                    self.stop(*self.jobs)
                    self.generation = None
                    print("production configuration or storage unavailable", flush=True)
                    self.shutdown.wait(30)
                self.dirty.wait(3)
        finally:
            self.stop(*self.jobs)
            self.gateway_installed = False
            (self.run / "status.json").unlink(missing_ok=True)
