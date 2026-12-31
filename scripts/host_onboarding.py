"""One read-only enrollment per configured IBKR channel, owned by the host console."""

from concurrent.futures import ThreadPoolExecutor
import hashlib
import json
import os
from pathlib import Path
import subprocess
import time

from host_config import check, decode, private_dir, read, sync, write
from ibkr_config import PORTS


def subject(account):
    return hashlib.sha256(("ibkr\0" + account).encode()).hexdigest()[:32]


class Onboarding:
    """Only monitor commits results. Background tasks cannot change a ledger or start orders."""

    def __init__(self, app):
        self.s = app.strategy
        self.sub = self.s.subaccounts
        self.gateway = app.gateway
        self.enabled = self.sub.managed
        self.pool = ThreadPoolExecutor(max_workers=3, thread_name_prefix="account-check")
        self.install = None
        self.pending = {}
        self.states = {}
        self.manifest = self.sub.data / "private-accounts/channels.json"

    def marker(self, ch):
        return self.s.config.directory / f"ibkr-{ch}.auto"

    def status(self, ch, configured):
        if not configured:
            return dict(state="unconfigured", alias=None)
        if not self.enabled:
            return dict(state="replay" if self.sub.simulated else "disabled", alias=None)
        state, alias = self.states.get(ch, ("saved", None))
        return dict(state=state, alias=alias)

    def update(self, ch, entry=None):
        # A single console lock serializes both channels. Publish only after SQLite commit.
        if not self.enabled:
            return
        rows = decode(read(self.manifest)) if os.path.lexists(self.manifest) else {}
        check(rows.keys() <= PORTS.keys(), "account")
        if entry:
            rows[ch] = entry
        elif rows.pop(ch, None) is None:
            return
        private_dir(self.manifest.parent)
        if rows:
            write(self.manifest, json.dumps(rows, sort_keys=True).encode())
        else:
            self.manifest.unlink()
            sync(self.manifest.parent)

    def stop(self, ch):
        check(ch in PORTS, "account")
        self.marker(ch).unlink(missing_ok=True)
        sync(self.marker(ch).parent)
        self.pending.pop(ch, None)
        self.states.pop(ch, None)
        self.update(ch)

    def request(self, ch):
        if self.enabled:
            cfg = self.gateway.channel_credentials(ch)
            write(self.marker(ch), json.dumps(cfg.secret_version).encode())
            self.pending.pop(ch, None)
            self.states[ch] = ("saved", None)
            if self.install and self.install.done():
                self.install = None

    def close(self):
        self.pending.clear()
        self.pool.shutdown(wait=False, cancel_futures=True)

    def verify(self, ch, account):
        self.gateway.probe_channel(ch)
        result = subprocess.run(
            [
                self.s.sdk,
                "-I",
                "-B",
                self.s.release / "finance/python/fertile_finance/runtime/accounts/sdk_worker.py",
                "--onboard",
            ],
            input=json.dumps(dict(mode=ch, account=account)).encode(),
            env=self.s.env,
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
            timeout=30,
        )
        check(result.returncode == 0 and len(result.stdout) <= 4096, "probe")
        return decode(result.stdout)

    def register(self, ch, cfg, facts):
        account = cfg.allowed_account
        check(
            facts["mode"] == ch
            and facts["subject"] == subject(account)
            and facts["read_only"] is True
            and facts["currency"]
            and type(facts["at_ms"]) is int
            and 0 <= time.time_ns() // 1_000_000 - facts["at_ms"] <= 60_000
            and facts["account_type"] in (None, "cash", "margin"),
            "probe",
        )
        digest = hashlib.sha256(json.dumps(facts, sort_keys=True).encode()).hexdigest()
        alias, ready = self.sub._coordinator().onboard_ibkr(
            environment=ch,
            subject=facts["subject"],
            currency=facts["currency"],
            verified_capital=facts["verified_capital"],
            evidence_digest=digest,
        )
        self.update(
            ch,
            dict(
                id=alias,
                account=account,
                currency=facts["currency"],
                type=facts["account_type"] or "unknown",
            ),
        )
        self.states[ch] = ("ready" if ready else "reconciliation_required", alias)

    def tick(self, ch):
        if not os.path.lexists(self.marker(ch)):
            return
        state = self.states.get(ch, ("saved", None))[0]
        if state == "retry":
            return
        cfg = self.gateway.channel_credentials(ch)
        check(decode_version(self.marker(ch)) == cfg.secret_version, "changed")
        if not self.gateway.available():
            self.states[ch] = ("installing", None)
            return
        if not self.s.sdk.is_file():
            if self.install is None:
                self.install = self.pool.submit(self.s.sdk_install)
            if self.install.done():
                self.install.result()
                check(self.s.sdk.is_file(), "sdk")
            else:
                self.states[ch] = ("installing", None)
                return
        gateway_state = self.gateway.channel_state(ch)
        if gateway_state == "stopped":
            # Never loop a failed login. IBC itself handles backoff and 2FA.
            check(state in ("saved", "installing"), "gateway")
            self.gateway.login_channel(ch)
            self.states[ch] = ("connecting", None)
            return
        slot = self.gateway.channels[ch]
        check(slot["version"] == cfg.secret_version, "changed")
        if gateway_state != "ready":
            self.pending.pop(ch, None)
            if gateway_state == "needs_attention":
                self.states[ch] = ("retry", None)
            else:
                self.states[ch] = (
                    "waiting_for_2fa" if gateway_state == "waiting_for_2fa" else "connecting",
                    None,
                )
            return
        if state in ("ready", "reconciliation_required"):
            return
        generation = cfg.secret_version, slot["started_ns"]
        if ch not in self.pending:
            self.pending[ch] = generation, self.pool.submit(self.verify, ch, cfg.allowed_account)
            self.states[ch] = ("verifying", None)
            return
        pinned, future = self.pending[ch]
        if future.done():
            del self.pending[ch]
            check(pinned == generation, "changed")
            self.register(ch, cfg, future.result())

    def monitor(self):
        if not self.enabled:
            return
        for ch in PORTS:
            try:
                self.tick(ch)
            except Exception:
                # Broker and SDK exceptions can include login or account identifiers.
                self.pending.pop(ch, None)
                self.states[ch] = ("retry", None)


def decode_version(path: Path):
    return tuple(json.loads(read(path, 256)))
