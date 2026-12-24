"""Own only the read-only Gateway explicitly started in this local session."""

import os
import signal
import subprocess
import time

from host_config import check, decode, exclusive, private_dir, read
from host_strategy import command
from ibkr_config import load_ibkr


class ManagedGateway:
    def __init__(self, strategy):
        self.s = strategy
        self.bin = strategy.release / "fertile/scripts/ibgateway.sh"
        self.directory = strategy.root / "run/ibgateway"
        self.processes = []
        self.started_ns = 0
        self.collection = False
        self.version = None

    def available(self):
        return (self.s.root / "tools/ibgateway/loopback.so").is_file()

    def state(self):
        if not self.processes:
            return "stopped" if self.available() else "external"
        path = self.directory / "state.json"
        if path.is_file():
            state = decode(read(path, 8192)).get("state")
            if state in ("waiting_for_2fa", "needs_attention", "backoff"):
                return state
            if state == "ready" and path.stat().st_mtime_ns >= self.started_ns:
                return "ready"
        return "startup"

    def credentials(self, collection):
        if not collection:
            return self.s.ready()
        # This is the same read-only Gateway. Collecting data cannot select
        # an account for a strategy or create a strategy-session grant.
        read(self.s.config.ib, 8192)
        cfg = load_ibkr(self.s.root, address=self.s.settings.get("IB_GATEWAY_ADDRESS"), read=False)
        check(cfg.allowed_account, "account")
        return cfg

    def login(self, mode, retry, *, collection=False):
        check(not self.s.children and self.available(), "gateway")
        collection = self.collection if retry else collection
        cfg = self.credentials(collection)
        check(cfg.mode == mode, "account")
        if retry:
            check(self.state() in ("needs_attention", "waiting_for_2fa"), "gateway")
            command([self.bin, "reset"], self.s.env, "gateway")
            return
        check(not self.processes, "gateway")
        path = private_dir(self.directory)
        with exclusive(path / "launcher.lock", create=True):
            check(not (path / "process.json").exists(), "gateway")
        self.collection = collection
        self.version = cfg.secret_version
        self.started_ns = time.time_ns()
        try:
            for action in ("xvfb", "run"):
                self.processes.append(
                    subprocess.Popen(
                        [self.bin, action],
                        env=self.s.env,
                        stdin=subprocess.DEVNULL,
                        stdout=subprocess.DEVNULL,
                        stderr=subprocess.DEVNULL,
                        start_new_session=True,
                    )
                )
                time.sleep(0.35)
                check(all(p.poll() is None for p in self.processes), "gateway")
        except Exception:
            self.stop()
            raise

    def stop(self):
        while self.processes:
            child = self.processes[-1]
            if child.poll() is None:
                try:
                    os.killpg(child.pid, signal.SIGTERM)
                    child.wait(timeout=25)
                except ProcessLookupError:
                    child.wait(timeout=2)
                except subprocess.TimeoutExpired:
                    child.kill()
                    child.wait(timeout=5)
            self.processes.pop()
        self.version = None

    def poll(self):
        if not self.processes:
            return
        try:
            check(self.credentials(self.collection).secret_version == self.version)
            check(all(p.poll() is None for p in self.processes))
            if self.s.children and self.state() != "ready":
                self.s.stop()
                self.s.failure = "gateway"
        except Exception:
            self.s.stop()
            self.stop()
            self.s.failure = "gateway"
