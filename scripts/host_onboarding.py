"""One read-only enrollment per configured IBKR channel, owned by the host console."""

from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from decimal import Decimal
import hashlib
from importlib import import_module
import inspect
import json
import os
from pathlib import Path
import re
import sqlite3
import subprocess
import sys
import time

from host_config import check, decode, private_dir, read, sync, write
from ibkr_config import PORTS

_CURRENCY = re.compile(r"[A-Z]{3}", re.ASCII)
_MONEY_FIELDS = (
    "verified_capital",
    "equity",
    "cash",
    "settled_cash",
    "available",
    "excess_liquidity",
    "unrealized_pnl",
)
_COUNT_FIELDS = ("position_count", "open_order_count")


def subject(account):
    return hashlib.sha256(("ibkr\0" + account).encode()).hexdigest()[:32]


def _valid_exact_money(value):
    if value is None or isinstance(value, str) or type(value) is int:
        return True
    if isinstance(value, Decimal):
        return value.is_finite()
    return False


def _valid_nonneg_int(value):
    return value is None or (type(value) is int and value >= 0)


def _canonical_fact(value):
    if isinstance(value, Decimal):
        return format(value, "f")
    raise TypeError(type(value).__name__)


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

    def _onboard_signature_params(self):
        if self.sub.coordinator is not None:
            return inspect.signature(self.sub.coordinator.onboard_ibkr).parameters
        if (
            getattr(self.sub._coordinator, "__func__", None) is type(self.sub)._coordinator
            and not self.sub.path.exists()
        ):
            py_dir = str(self.s.release / "finance/python")
            if py_dir not in sys.path:
                sys.path.insert(0, py_dir)
            mod = import_module("fertile_finance.runtime.subaccount_coordinator")
            return inspect.signature(mod.SubAccountCoordinator.onboard_ibkr).parameters
        return inspect.signature(self.sub._coordinator().onboard_ibkr).parameters

    def _existing_currency(self, ch, subj):
        if not self.sub.path.exists():
            return "USD"
        path = self.sub.ledger_path(ch)
        try:
            with closing(sqlite3.connect(path.as_uri() + "?mode=ro", uri=True, timeout=1)) as db:
                if not db.execute(
                    "SELECT 1 FROM sqlite_master WHERE type='table' AND name='ibkr_entity_bindings'"
                ).fetchone():
                    return "USD"
                row = db.execute(
                    """SELECT e.currency FROM ibkr_entity_bindings b
                       JOIN entity_accounts e USING(account_id)
                       WHERE b.subject=? AND e.environment=?""",
                    (subj, ch),
                ).fetchone()
                if row and isinstance(row[0], str) and _CURRENCY.fullmatch(row[0]):
                    return row[0]
        except (OSError, sqlite3.Error):
            pass
        return "USD"

    def _prune_manifest_if_mismatched(self, ch, alias, account):
        if not self.enabled or not os.path.lexists(self.manifest):
            return
        rows = decode(read(self.manifest))
        check(rows.keys() <= PORTS.keys(), "account")
        current = rows.get(ch)
        if current is None:
            return
        if current.get("id") != alias or current.get("account") != account:
            self.update(ch)

    def register(self, ch, cfg, facts):
        account = cfg.allowed_account
        raw_currency = facts.get("currency")
        unverified_reason = facts.get("unverified_reason")
        has_currency = isinstance(raw_currency, str) and bool(_CURRENCY.fullmatch(raw_currency))
        missing_currency_incomplete = (
            raw_currency is None
            and facts.get("verified_capital") is None
            and unverified_reason == "snapshot_incomplete"
        )
        check(
            facts["mode"] == ch
            and facts["subject"] == subject(account)
            and facts["read_only"] is True
            and (has_currency or missing_currency_incomplete)
            and type(facts["at_ms"]) is int
            and 0 <= time.time_ns() // 1_000_000 - facts["at_ms"] <= 60_000
            and facts["account_type"] in (None, "cash", "margin")
            and (
                unverified_reason is None
                or (isinstance(unverified_reason, str) and bool(unverified_reason))
            )
            and all(_valid_exact_money(facts.get(field)) for field in _MONEY_FIELDS)
            and all(_valid_nonneg_int(facts.get(field)) for field in _COUNT_FIELDS),
            "probe",
        )
        params = self._onboard_signature_params()
        accepts_kwargs = any(p.kind is inspect.Parameter.VAR_KEYWORD for p in params.values())

        def supports(name):
            return accepts_kwargs or name in params

        if not has_currency:
            check(supports("base_currency") and supports("unverified_reason"), "probe")
        ledger_currency = (
            raw_currency if has_currency else self._existing_currency(ch, facts["subject"])
        )
        digest = hashlib.sha256(
            json.dumps(facts, sort_keys=True, allow_nan=False, default=_canonical_fact).encode()
        ).hexdigest()
        kwargs = dict(
            environment=ch,
            subject=facts["subject"],
            currency=ledger_currency,
            verified_capital=facts["verified_capital"],
            evidence_digest=digest,
        )
        optional = (
            ("account_type", facts["account_type"]),
            ("base_currency", raw_currency),
            ("net_liquidation", facts.get("equity")),
            ("cash_balance", facts.get("cash")),
            ("settled_cash", facts.get("settled_cash")),
            ("available_funds", facts.get("available")),
            ("excess_liquidity", facts.get("excess_liquidity")),
            ("unrealized_pnl", facts.get("unrealized_pnl")),
            ("position_count", facts.get("position_count")),
            ("open_order_count", facts.get("open_order_count")),
            ("as_of_ms", facts["at_ms"]),
            ("unverified_reason", unverified_reason),
        )
        for key, value in optional:
            if supports(key):
                kwargs[key] = value
        alias, ready = self.sub._coordinator().onboard_ibkr(**kwargs)
        if has_currency:
            self.update(
                ch,
                dict(
                    id=alias,
                    account=account,
                    currency=raw_currency,
                    type=facts["account_type"] or "unknown",
                ),
            )
        else:
            self._prune_manifest_if_mismatched(ch, alias, account)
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
