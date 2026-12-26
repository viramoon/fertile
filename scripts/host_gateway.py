"""Own only the read-only Gateway explicitly started in this local session."""

import os
import signal
import subprocess
import time

from host_config import check, decode, exclusive, private_dir, read
from host_strategy import command
from ibkr_config import load_dual_channels, load_ibkr


class ManagedGateway:
    def __init__(self, strategy):
        self.s = strategy
        self.bin = strategy.release / "fertile/scripts/ibgateway.sh"
        self.directory = strategy.root / "run/ibgateway"
        self.processes = []
        self.started_ns = 0
        self.collection = False
        self.version = None
        self.channels = {
            "paper": {"processes": [], "started_ns": 0, "version": None},
            "live": {"processes": [], "started_ns": 0, "version": None},
        }

    def available(self):
        return (self.s.root / "tools/ibgateway/loopback.so").is_file()

    def _slot_state(self, procs, directory, started_ns):
        if not procs:
            return "stopped" if self.available() else "external"
        path = directory / "state.json"
        if path.is_file():
            state = decode(read(path, 8192)).get("state")
            if state in ("waiting_for_2fa", "needs_attention", "backoff"):
                return state
            if state == "ready" and path.stat().st_mtime_ns >= started_ns:
                return "ready"
        return "startup"

    def state(self):
        return self._slot_state(self.processes, self.directory, self.started_ns)

    def channel_dir(self, channel: str):
        check(channel in ("paper", "live"), "account")
        return self.s.root / f"run/ibgateway-{channel}"

    def channel_state(self, channel: str) -> str:
        slot = self.channels[channel]
        return self._slot_state(slot["processes"], self.channel_dir(channel), slot["started_ns"])

    def dual_states(self) -> dict[str, str]:
        return {ch: self.channel_state(ch) for ch in ("paper", "live")}

    def credentials(self, collection):
        if not collection:
            return self.s.ready()
        # This is the same read-only Gateway. Collecting data cannot select
        # an account for a strategy or create a strategy-session grant.
        read(self.s.config.ib, 8192)
        cfg = load_ibkr(self.s.root, address=self.s.settings.get("IB_GATEWAY_ADDRESS"), read=False)
        check(cfg.allowed_account, "account")
        return cfg

    def channel_credentials(self, channel: str):
        check(channel in ("paper", "live"), "account")
        dual = load_dual_channels(self.s.root, read=False)
        check(channel in dual, "account")
        cfg = dual[channel]
        check(cfg.allowed_account, "account")
        return cfg

    def probe_channel(self, channel: str) -> None:
        check(self.channel_state(channel) == "ready", "probe")
        command([self.bin, "--channel", channel, "check"], self.s.env, "probe")
        check(self.channel_state(channel) == "ready", "probe")

    def login(self, mode, retry, *, collection=False):
        check(not any(slot["processes"] for slot in self.channels.values()), "gateway")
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

    def login_channel(self, channel: str, retry: bool = False):
        check(channel in ("paper", "live") and self.available(), "gateway")
        check(not self.s.subaccounts.simulated, "ib_source")
        check(not self.processes and not self.s.children, "gateway")
        cfg = self.channel_credentials(channel)
        slot = self.channels[channel]
        if retry:
            check(self.channel_state(channel) in ("needs_attention", "waiting_for_2fa"), "gateway")
            self.s.subaccounts.disarm_channel(channel)
            command([self.bin, "--channel", channel, "reset"], self.s.env, "gateway")
            return
        check(not slot["processes"], "gateway")
        path = private_dir(self.channel_dir(channel))
        with exclusive(path / "launcher.lock", create=True):
            check(not (path / "process.json").exists(), "gateway")
        slot["version"] = cfg.secret_version
        slot["started_ns"] = time.time_ns()
        try:
            for action in ("xvfb", "run"):
                slot["processes"].append(
                    subprocess.Popen(
                        [self.bin, "--channel", channel, action],
                        env=self.s.env,
                        stdin=subprocess.DEVNULL,
                        stdout=subprocess.DEVNULL,
                        stderr=subprocess.DEVNULL,
                        start_new_session=True,
                    )
                )
                time.sleep(0.35)
                check(all(p.poll() is None for p in slot["processes"]), "gateway")
        except Exception:
            self.stop_channel(channel)
            raise

    @staticmethod
    def _terminate_list(procs: list) -> None:
        while procs:
            child = procs[-1]
            if child.poll() is None:
                try:
                    os.killpg(child.pid, signal.SIGTERM)
                    child.wait(timeout=25)
                except ProcessLookupError:
                    child.wait(timeout=2)
                except subprocess.TimeoutExpired:
                    child.kill()
                    child.wait(timeout=5)
            procs.pop()

    def stop_channel(self, channel: str):
        check(channel in ("paper", "live"), "account")
        slot = self.channels[channel]
        self._terminate_list(slot["processes"])
        slot["version"] = None

    def stop(self):
        self._terminate_list(self.processes)
        self.version = None
        for ch in ("paper", "live"):
            if self.channels[ch]["processes"]:
                self.s.subaccounts.disarm_channel(ch)
                self.stop_channel(ch)

    def poll(self):
        if self.processes:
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
        for ch, slot in self.channels.items():
            if not slot["processes"]:
                continue
            try:
                check(self.channel_credentials(ch).secret_version == slot["version"])
                check(all(p.poll() is None for p in slot["processes"]))
                if ch in self.s.subaccounts.versions and self.channel_state(ch) != "ready":
                    self.s.subaccounts.disarm_channel(ch)
            except Exception:
                self.s.subaccounts.disarm_channel(ch)
                self.stop_channel(ch)
