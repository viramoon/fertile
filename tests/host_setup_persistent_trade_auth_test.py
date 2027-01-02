"""Offline regression tests for #308: Paper / Live independent persistent trade authorization."""

from contextlib import closing
from dataclasses import dataclass
import hashlib
from http.client import HTTPConnection
from io import StringIO
import json
from pathlib import Path
import secrets
import shutil
import sqlite3
import subprocess
import sys
import tempfile
import threading
import unittest
from unittest.mock import patch

REPO = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO / "scripts"))

from host_config import Refused, admin_token, initialize, private_dir, write  # noqa: E402
from host_holder import invoke as holder_invoke  # noqa: E402
from host_onboarding import subject  # noqa: E402
from host_setup import Console, Server  # noqa: E402
from ibkr_config import CHANNEL_SECRETS  # noqa: E402


SCHEMA_SQL = """
CREATE TABLE IF NOT EXISTS entity_accounts (
    account_id TEXT PRIMARY KEY,
    environment TEXT NOT NULL,
    currency TEXT NOT NULL,
    verified_capital TEXT NOT NULL,
    unallocated_cash TEXT NOT NULL,
    execution_enabled INTEGER NOT NULL DEFAULT 0,
    risk_profile_id TEXT,
    risk_profile_version INTEGER,
    risk_profile_digest TEXT,
    reconciliation_clean INTEGER NOT NULL DEFAULT 1,
    reconciliation_reason TEXT,
    external_quarantined INTEGER NOT NULL DEFAULT 0,
    updated_ns INTEGER NOT NULL
);
CREATE TABLE IF NOT EXISTS virtual_sub_accounts (
    account_id TEXT NOT NULL,
    sub_account_id TEXT NOT NULL,
    risk_profile_id TEXT,
    risk_profile_version INTEGER,
    risk_profile_digest TEXT,
    allocated_capital TEXT NOT NULL,
    execution_enabled INTEGER NOT NULL DEFAULT 0,
    updated_ns INTEGER NOT NULL,
    PRIMARY KEY (account_id, sub_account_id)
);
CREATE TABLE IF NOT EXISTS ibkr_entity_bindings (
    subject TEXT PRIMARY KEY,
    account_id TEXT NOT NULL UNIQUE,
    enrollment_digest TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS entity_connection_status (
    account_id TEXT PRIMARY KEY,
    venue TEXT NOT NULL,
    connection_state TEXT NOT NULL DEFAULT 'connected',
    read_only_market_gateway INTEGER NOT NULL DEFAULT 1,
    preflight_passed INTEGER NOT NULL DEFAULT 1,
    preflight_digest TEXT,
    preflight_at_ns INTEGER,
    updated_ns INTEGER NOT NULL
);
CREATE TABLE IF NOT EXISTS subaccount_strategy_bindings (
    account_id TEXT NOT NULL,
    sub_account_id TEXT NOT NULL,
    binding_revision INTEGER NOT NULL DEFAULT 1,
    strategy_id TEXT,
    strategy_version TEXT,
    strategy_digest TEXT,
    execution_mode TEXT NOT NULL DEFAULT 'signal_only',
    switch_state TEXT NOT NULL DEFAULT 'steady',
    updated_ns INTEGER NOT NULL,
    PRIMARY KEY (account_id, sub_account_id)
);
CREATE TABLE IF NOT EXISTS stop_new_orders_fences (
    scope TEXT NOT NULL,
    account_id TEXT NOT NULL,
    sub_account_id TEXT NOT NULL,
    active INTEGER NOT NULL,
    allow_close_only INTEGER NOT NULL DEFAULT 0,
    operator TEXT NOT NULL,
    reason TEXT NOT NULL,
    triggered_at_ns INTEGER NOT NULL,
    PRIMARY KEY (scope, account_id, sub_account_id)
);
CREATE TABLE IF NOT EXISTS symbol_quarantine_fences (
    account_id TEXT NOT NULL,
    instrument_symbol TEXT NOT NULL,
    active INTEGER NOT NULL DEFAULT 1,
    PRIMARY KEY (account_id, instrument_symbol)
);
CREATE TABLE IF NOT EXISTS order_reservations (
    tracking_id TEXT PRIMARY KEY,
    account_id TEXT NOT NULL,
    sub_account_id TEXT NOT NULL,
    status TEXT NOT NULL,
    updated_ns INTEGER NOT NULL
);
CREATE TABLE IF NOT EXISTS coordinated_parent_orders (
    parent_tracking_id TEXT PRIMARY KEY,
    account_id TEXT NOT NULL,
    environment TEXT NOT NULL,
    status TEXT NOT NULL,
    updated_ns INTEGER NOT NULL
);
"""


def _live_grants_sql(*, with_persistent_column: bool) -> str:
    if with_persistent_column:
        return """
        CREATE TABLE IF NOT EXISTS entity_live_grants (
            account_id TEXT PRIMARY KEY,
            operator TEXT NOT NULL,
            parent_profile_digest TEXT NOT NULL,
            issued_ns INTEGER NOT NULL,
            armed_ns INTEGER NOT NULL,
            expires_ns INTEGER NOT NULL,
            persistent INTEGER NOT NULL DEFAULT 0,
            account_subject TEXT,
            revoked INTEGER NOT NULL DEFAULT 0,
            updated_ns INTEGER NOT NULL
        );
        """
    return """
    CREATE TABLE IF NOT EXISTS entity_live_grants (
        account_id TEXT PRIMARY KEY,
        operator TEXT NOT NULL,
        parent_profile_digest TEXT NOT NULL,
        issued_ns INTEGER NOT NULL,
        armed_ns INTEGER NOT NULL,
        expires_ns INTEGER NOT NULL,
        revoked INTEGER NOT NULL DEFAULT 0,
        updated_ns INTEGER NOT NULL
    );
    """


@dataclass
class _GrantObj:
    account_id: str
    operator: str
    parent_profile_digest: str
    issued_ns: int
    armed_ns: int
    expires_ns: int | None
    persistent: bool = False


class _FakeClock:
    def __init__(
        self, mono: float = 10_000.0, wall_ns: int = 1_800_000_000_000_000_000
    ):
        self.mono = mono
        self.wall_ns = wall_ns

    def monotonic(self) -> float:
        return self.mono

    def time_ns(self) -> int:
        return self.wall_ns

    def advance(self, seconds: float) -> None:
        self.mono += seconds
        self.wall_ns += int(seconds * 1_000_000_000)


class _SyntheticCoordinatorBase:
    """Offline SQLite coordinator double matching finance's table contract."""

    def __init__(
        self, db_path: Path, *, with_persistent_column: bool, clock: _FakeClock
    ):
        self.db_path = db_path
        self.with_persistent_column = with_persistent_column
        self.clock = clock
        self.calls: list[dict[str, object]] = []
        self.risk_engine = type("_Risk", (), {"_live_grants": {}})()

    def close(self) -> None:
        pass

    def handle_broker_reconnect(self, account_id: str | None = None) -> None:
        now = self.clock.time_ns()
        with closing(sqlite3.connect(self.db_path)) as db, db:
            if self.with_persistent_column:
                if account_id is None:
                    db.execute(
                        "UPDATE entity_live_grants SET revoked=1, updated_ns=? WHERE revoked=0 AND persistent=0",
                        (now,),
                    )
                else:
                    db.execute(
                        "UPDATE entity_live_grants SET revoked=1, updated_ns=? WHERE account_id=? AND revoked=0 AND persistent=0",
                        (now, account_id),
                    )
            else:
                if account_id is None:
                    db.execute(
                        "UPDATE entity_live_grants SET revoked=1, updated_ns=?", (now,)
                    )
                else:
                    db.execute(
                        "UPDATE entity_live_grants SET revoked=1, updated_ns=? WHERE account_id=?",
                        (now, account_id),
                    )
            where = "WHERE environment='live'" + (
                " AND account_id=?" if account_id is not None else ""
            )
            args = (now, account_id) if account_id is not None else (now,)
            db.execute(
                f"UPDATE entity_accounts SET execution_enabled=0, updated_ns=? {where}",
                args,
            )

    def trigger_stop_new_orders(
        self, scope: str, *, operator: str, reason: str, **targets
    ):
        now = self.clock.time_ns()
        account_id = targets.get("account_id", "")
        sub_id = targets.get("sub_account_id", "")
        with closing(sqlite3.connect(self.db_path)) as db, db:
            db.execute(
                """INSERT INTO stop_new_orders_fences
                   (scope, account_id, sub_account_id, active, allow_close_only, operator, reason, triggered_at_ns)
                   VALUES (?, ?, ?, 1, 0, ?, ?, ?)
                   ON CONFLICT(scope, account_id, sub_account_id)
                   DO UPDATE SET active=1, operator=excluded.operator, reason=excluded.reason, triggered_at_ns=excluded.triggered_at_ns""",
                (scope, account_id, sub_id, operator, reason, now),
            )
        fence = type("_Fence", (), {"active": True})()
        return type(
            "_Snap", (), {"fence": fence, "open_orders": (), "open_positions": {}}
        )()


class _LegacyFinanceCoordinator(_SyntheticCoordinatorBase):
    """Simulates locked older finance submodule (no `persistent` parameter, max 8h TTL)."""

    def authorize_live_execution(
        self,
        account_id: str,
        *,
        operator: str,
        issued_ns: int,
        ttl_ns: int = 3_600 * 10**9,
        now_ns: int | None = None,
    ) -> _GrantObj:
        assert 1 <= ttl_ns <= 8 * 3600 * 10**9
        ts = self.clock.time_ns() if now_ns is None else now_ns
        expires = issued_ns + ttl_ns
        with closing(sqlite3.connect(self.db_path)) as db, db:
            digest = db.execute(
                "SELECT risk_profile_digest FROM entity_accounts WHERE account_id=?",
                (account_id,),
            ).fetchone()[0]
            db.execute(
                """INSERT INTO entity_live_grants
                   (account_id, operator, parent_profile_digest, issued_ns, armed_ns, expires_ns, revoked, updated_ns)
                   VALUES (?, ?, ?, ?, ?, ?, 0, ?)
                   ON CONFLICT(account_id) DO UPDATE SET
                       operator=excluded.operator, parent_profile_digest=excluded.parent_profile_digest,
                       issued_ns=excluded.issued_ns, armed_ns=excluded.armed_ns,
                       expires_ns=excluded.expires_ns, revoked=0, updated_ns=excluded.updated_ns""",
                (account_id, operator, digest, issued_ns, ts, expires, ts),
            )
        self.calls.append(
            {"mode": "legacy", "account_id": account_id, "ttl_ns": ttl_ns}
        )
        return _GrantObj(
            account_id, operator, digest, issued_ns, ts, expires, persistent=False
        )


class _Finance459Coordinator(_SyntheticCoordinatorBase):
    """Simulates upstream finance#459 (supports `persistent=True`, `ttl_ns=None`)."""

    def authorize_live_execution(
        self,
        account_id: str,
        *,
        operator: str,
        issued_ns: int,
        ttl_ns: int | None = 3_600 * 10**9,
        persistent: bool = False,
        now_ns: int | None = None,
    ) -> _GrantObj:
        ts = self.clock.time_ns() if now_ns is None else now_ns
        expires_db = 0 if persistent else issued_ns + int(ttl_ns or 0)
        with closing(sqlite3.connect(self.db_path)) as db, db:
            digest = db.execute(
                "SELECT risk_profile_digest FROM entity_accounts WHERE account_id=?",
                (account_id,),
            ).fetchone()[0]
            sub_row = db.execute(
                "SELECT subject FROM ibkr_entity_bindings WHERE account_id=?",
                (account_id,),
            ).fetchone()
            acct_subject = sub_row[0] if sub_row else None
            db.execute(
                """INSERT INTO entity_live_grants
                   (account_id, operator, parent_profile_digest, issued_ns, armed_ns, expires_ns,
                    persistent, account_subject, revoked, updated_ns)
                   VALUES (?, ?, ?, ?, ?, ?, ?, ?, 0, ?)
                   ON CONFLICT(account_id) DO UPDATE SET
                       operator=excluded.operator, parent_profile_digest=excluded.parent_profile_digest,
                       issued_ns=excluded.issued_ns, armed_ns=excluded.armed_ns,
                       expires_ns=excluded.expires_ns, persistent=excluded.persistent,
                       account_subject=excluded.account_subject, revoked=0, updated_ns=excluded.updated_ns""",
                (
                    account_id,
                    operator,
                    digest,
                    issued_ns,
                    ts,
                    expires_db,
                    1 if persistent else 0,
                    acct_subject,
                    ts,
                ),
            )
        self.calls.append(
            {
                "mode": "finance459",
                "account_id": account_id,
                "persistent": persistent,
                "ttl_ns": ttl_ns,
            }
        )
        return _GrantObj(
            account_id,
            operator,
            digest,
            issued_ns,
            ts,
            None if persistent else expires_db,
            persistent=persistent,
        )


def _seed_subaccounts_db(
    db_path: Path,
    accounts: dict[str, str],
    *,
    with_persistent_column: bool,
    now_ns: int,
) -> None:
    private_dir(db_path.parent)
    with closing(sqlite3.connect(db_path)) as db, db:
        db.executescript(SCHEMA_SQL)
        db.executescript(
            _live_grants_sql(with_persistent_column=with_persistent_column)
        )
        for ch, acct in accounts.items():
            alias = f"entity_{ch}"
            digest = ("a" if ch == "paper" else "b") * 64
            db.execute(
                """INSERT OR REPLACE INTO entity_accounts
                   (account_id, environment, currency, verified_capital, unallocated_cash,
                    execution_enabled, risk_profile_id, risk_profile_version, risk_profile_digest,
                    reconciliation_clean, external_quarantined, updated_ns)
                   VALUES (?, ?, 'USD', '100000.00', '90000.00', 0, ?, 1, ?, 1, 0, ?)""",
                (alias, ch, f"risk_{ch}", digest, now_ns),
            )
            db.execute(
                """INSERT OR REPLACE INTO ibkr_entity_bindings (subject, account_id, enrollment_digest)
                   VALUES (?, ?, ?)""",
                (subject(acct), alias, "c" * 64),
            )
            db.execute(
                """INSERT OR REPLACE INTO entity_connection_status
                   (account_id, venue, connection_state, read_only_market_gateway,
                    preflight_passed, preflight_digest, preflight_at_ns, updated_ns)
                   VALUES (?, 'ibkr', 'connected', 1, 1, ?, ?, ?)""",
                (alias, "d" * 64, now_ns, now_ns),
            )
            db.execute(
                """INSERT OR REPLACE INTO virtual_sub_accounts
                   (account_id, sub_account_id, risk_profile_id, risk_profile_version,
                    risk_profile_digest, allocated_capital, execution_enabled, updated_ns)
                   VALUES (?, 'alpha', ?, 1, ?, '10000.00', 0, ?)""",
                (alias, f"risk_{ch}", digest, now_ns),
            )
            db.execute(
                """INSERT OR REPLACE INTO subaccount_strategy_bindings
                   (account_id, sub_account_id, binding_revision, strategy_id, strategy_version,
                    strategy_digest, execution_mode, switch_state, updated_ns)
                   VALUES (?, 'alpha', 1, 'strat_1', '1.0.0', ?, 'signal_only', 'steady', ?)""",
                (alias, "e" * 64, now_ns),
            )
    db_path.chmod(0o600)


class PersistentTradeAuthTests(unittest.TestCase):
    def _build_env(self, *, with_workers: bool = False, finance459: bool = True):
        root = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        for name in ("config", "run", "data", "data/replay"):
            (root / name).mkdir(mode=0o700)
        (root / "run/control.lock").touch(mode=0o600)
        secrets_dir = private_dir(root / "secrets")
        tty = StringIO()
        tty.isatty = lambda: True
        initialize(secrets_dir, "initialize", tty)
        key = admin_token(secrets_dir)
        clock = _FakeClock()

        release = REPO
        if with_workers:
            release = root / "releases/test"
            lab = private_dir(root / "lab")
            quote = lab / "execution-grant.json"
            write(
                quote,
                json.dumps(
                    {
                        "directory": str(root / "data"),
                        "non_display_execution": True,
                        "schema": "mbp-1",
                        "license": "synthetic",
                        "version": "v1",
                    }
                ).encode(),
            )
            (root / "config/runtime.env").write_text(
                "FERTILE_MARKET_SOURCE=ib\nFERTILE_ENABLE_ACCOUNTS=1\n"
                f"FERTILE_LAB_ROOT={lab}\nWEB_STRATEGY_LAB_PYTHON={sys.executable}\n"
            )
            mod = (
                release / "finance/python/fertile_finance/runtime/account_execution.py"
            )
            mod.parent.mkdir(parents=True)
            mod.touch()
            (root / "current").symlink_to(release)
            for suffix in ("", "-live"):
                cmd = release / "finance/scripts" / ("finance-execute" + suffix)
                cmd.parent.mkdir(parents=True, exist_ok=True)
                cmd.write_text(
                    """#!/usr/bin/env python3
import json, os, sys
from pathlib import Path
root = Path(os.environ["FERTILE_ROOT"])
ch = "live" if sys.argv[0].endswith("-live") else "paper"
if sys.argv[2] == "--execute":
    line = sys.stdin.buffer.readline()
    env = json.loads(line)
    (root / f"{ch}-envelopes.jsonl").open("a").write(json.dumps(env) + "\\n")
    print("ready", flush=True)
sys.stdin.buffer.read()
"""
                )
                cmd.chmod(0o700)
        else:
            (root / "config/runtime.env").write_text("FERTILE_MARKET_SOURCE=replay\n")

        accounts = {"paper": "DU123456", "live": "U123456"}
        app = Console(root, release, clock=clock.monotonic)
        self.addCleanup(app.strategy.stop, shutdown=True)
        if with_workers:
            app.strategy.sdk.parent.mkdir(parents=True, exist_ok=True)
            app.strategy.sdk.touch()
            app.gateway.available = lambda: True
            phase = {"paper": "ready", "live": "ready"}
            app.gateway.channel_state = phase.get
            app.gateway.probe_channel = lambda ch: None
        else:
            phase = {"paper": "ready", "live": "ready"}

        session = app.authenticate("login", key)
        for ch, acct in accounts.items():
            app.dispatch(
                "ibkr-channel",
                {
                    "channel": ch,
                    "value": {
                        "mode": ch,
                        "account": acct,
                        "username": f"demo_{ch}",
                        "password": "synthetic-only",
                    },
                },
                app.config.revision(),
                session,
            )

        subs = app.strategy.subaccounts
        _seed_subaccounts_db(
            subs.path,
            accounts,
            with_persistent_column=finance459,
            now_ns=clock.time_ns(),
        )
        coord_cls = _Finance459Coordinator if finance459 else _LegacyFinanceCoordinator
        coord = coord_cls(subs.path, with_persistent_column=finance459, clock=clock)
        subs._coordinator = lambda *, startup=False, _c=coord: _c

        if with_workers:
            subs.workers.booted = True
            subs.workers.watch()
            for ch in ("paper", "live"):
                app.dispatch(
                    "ibkr-channel",
                    {
                        "channel": ch,
                        "key": key,
                        "routes": {
                            "operation": "save",
                            "account_id": f"entity_{ch}",
                            "non_display_execution": True,
                            "contracts": '{"SYN.XNYS":37}',
                        },
                    },
                    app.config.revision(),
                    session,
                )
        return root, release, key, clock, app, session, accounts, coord, phase

    def _enable(self, app, session, key, ch, account, *, target=None, probe=True):
        alias = f"entity_{ch}" if target is None else target
        if probe:
            app.dispatch(
                "probe-channel",
                {"channel": ch, "target": alias},
                app.config.revision(),
                session,
            )
        return app.dispatch(
            "enable-channel-authorization",
            {
                "channel": ch,
                "account": account,
                "confirm": ch.upper(),
                "key": key,
                "target": alias,
            },
            app.config.revision(),
            session,
        )

    def test_default_off_persistent_beyond_8h_12h_48h_and_session_expiry(self):
        for finance459 in (True, False):
            with self.subTest(finance459=finance459):
                root, _, key, clock, app, session, accounts, coord, _ = self._build_env(
                    with_workers=False, finance459=finance459
                )
                with (
                    patch(
                        "host_subaccounts.time.monotonic", side_effect=clock.monotonic
                    ),
                    patch("host_subaccounts.time.time_ns", side_effect=clock.time_ns),
                ):
                    # First boot: strictly OFF by default on both channels
                    initial = app.status(session)["channels"]
                    for ch in ("paper", "live"):
                        self.assertFalse(initial[ch]["authorizationEnabled"])
                        self.assertEqual(initial[ch]["authorizationMode"], "off")
                        self.assertFalse(initial[ch]["executing"])
                        self.assertEqual(initial[ch]["executionState"], "stopped")
                        self.assertIn(
                            "authorization_disabled", initial[ch]["blockReasons"]
                        )

                    # Enable Live persistent trade authorization
                    reply = self._enable(app, session, key, "live", accounts["live"])
                    self.assertTrue(reply["channelAuthorization"]["authorized"])
                    self.assertFalse(reply["channelAuthorization"]["idempotent"])
                    live = reply["status"]["channels"]["live"]
                    self.assertTrue(live["authorizationEnabled"])
                    self.assertEqual(live["authorizationMode"], "persistent")
                    self.assertEqual(live["authorizationAccountId"], "entity_live")
                    self.assertIsNotNone(live["authorizationUpdatedAt"])
                    self.assertEqual(live["executionState"], "executing")
                    self.assertTrue(live["executing"])
                    self.assertEqual(live["blockReasons"], [])
                    self.assertIsNone(live["liveGrantMinutes"])
                    if finance459:
                        self.assertTrue(live["liveGrant"]["persistent"])
                        self.assertIsNone(live["liveGrant"]["expiresNs"])
                        self.assertEqual(coord.calls[-1]["persistent"], True)
                        self.assertIsNone(coord.calls[-1]["ttl_ns"])
                    else:
                        self.assertEqual(coord.calls[-1]["mode"], "legacy")

                    # Persisted file is 0600 inside 0700 dir and NEVER stores plaintext account or key
                    auth_file = app.strategy.subaccounts.auth_state_path
                    self.assertEqual(auth_file.stat().st_mode & 0o777, 0o600)
                    self.assertEqual(auth_file.parent.stat().st_mode & 0o777, 0o700)
                    raw = auth_file.read_text()
                    for secret in (
                        accounts["live"],
                        accounts["paper"],
                        key,
                        "synthetic-only",
                    ):
                        self.assertNotIn(secret, raw)
                    self.assertIn(subject(accounts["live"]), raw)

                    # Advance 12 hours and 48 hours: STILL authorized & executing with NO expiry!
                    for hours in (12, 36):
                        clock.advance(hours * 3600)
                        st = app.strategy.subaccounts.summary()["live"]
                        self.assertTrue(st["authorizationEnabled"])
                        self.assertEqual(st["authorizationMode"], "persistent")
                        self.assertEqual(st["executionState"], "executing")
                        self.assertTrue(st["executing"])
                        self.assertTrue(st["armed"])
                        self.assertIsNone(st["liveGrantMinutes"])
                        self.assertEqual(st["blockReasons"], [])

                    # Login session expires (#306): HTTP returns 401, yet persistent trade auth stays ON!
                    server = Server(app, port=0)
                    port = server.server_address[1]
                    t = threading.Thread(target=server.serve_forever, daemon=True)
                    t.start()
                    self.addCleanup(server.shutdown)
                    self.addCleanup(server.server_close)
                    conn = HTTPConnection("127.0.0.1", port, timeout=5)
                    conn.request(
                        "POST",
                        "/api",
                        body=json.dumps(
                            {"action": "status", "args": {}, "revision": ""}
                        ),
                        headers={
                            "Host": f"127.0.0.1:{port}",
                            "Origin": f"http://127.0.0.1:{port}",
                            "Content-Type": "application/json",
                            "Authorization": f"Bearer {session}",
                        },
                    )
                    resp = conn.getresponse()
                    resp.read()
                    conn.close()
                    self.assertEqual(resp.status, 401)
                    # Persistent authorization & execution untouched after session expiry
                    after_exp = app.strategy.subaccounts.summary()["live"]
                    self.assertTrue(after_exp["authorizationEnabled"])
                    self.assertTrue(after_exp["executing"])
                    self.assertEqual(after_exp["blockReasons"], [])

                    # Re-login and logout explicitly: persistent authorization still untouched!
                    new_session = app.authenticate("login", key)
                    app.authenticate("logout", new_session)
                    after_logout = app.strategy.subaccounts.summary()["live"]
                    self.assertTrue(after_logout["authorizationEnabled"])
                    self.assertTrue(after_logout["executing"])

    def test_idempotent_enable_disable_blocks_immediately_and_stays_off_after_reboot(
        self,
    ):
        root, release, key, clock, app, session, accounts, coord, phase = (
            self._build_env(with_workers=True, finance459=True)
        )
        with (
            patch("host_subaccounts.time.monotonic", side_effect=clock.monotonic),
            patch("host_subaccounts.time.time_ns", side_effect=clock.time_ns),
        ):
            first = self._enable(app, session, key, "live", accounts["live"])
            self.assertFalse(first["channelAuthorization"]["idempotent"])
            first_grant = dict(first["status"]["channels"]["live"]["liveGrant"])
            first_pid = app.strategy.subaccounts.workers.children["live"].pid

            # Idempotent second enable without fresh probe -> keeps exact same grant & worker!
            second = self._enable(
                app, session, key, "live", accounts["live"], probe=False
            )
            self.assertTrue(second["channelAuthorization"]["idempotent"])
            self.assertEqual(
                second["status"]["channels"]["live"]["liveGrant"], first_grant
            )
            self.assertEqual(
                app.strategy.subaccounts.workers.children["live"].pid, first_pid
            )

            # Verify persistent account-worker.v1 envelope written to worker
            envelopes = [
                json.loads(line)
                for line in (root / "live-envelopes.jsonl").read_text().splitlines()
            ]
            self.assertEqual(len(envelopes), 1)
            self.assertEqual(envelopes[0]["schema"], "account-worker.v1")
            self.assertEqual(envelopes[0]["live_grant"]["persistent"], True)
            self.assertIsNone(envelopes[0]["live_grant"]["expiresNs"])

            # Disable -> immediately blocks new orders, stops execute worker back to watch, revokes DB grant
            dis1 = app.dispatch(
                "disable-channel-authorization",
                {"channel": "live"},
                app.config.revision(),
                session,
            )
            self.assertFalse(dis1["channelAuthorization"]["idempotent"])
            live_off = dis1["status"]["channels"]["live"]
            self.assertFalse(live_off["authorizationEnabled"])
            self.assertEqual(live_off["authorizationMode"], "off")
            self.assertFalse(live_off["executing"])
            self.assertFalse(live_off["armed"])
            self.assertEqual(live_off["worker"]["mode"], "watch")
            self.assertEqual(live_off["executionState"], "watching")
            self.assertIn("authorization_disabled", live_off["blockReasons"])
            with closing(sqlite3.connect(app.strategy.subaccounts.path)) as db:
                revoked = db.execute(
                    "SELECT revoked FROM entity_live_grants WHERE account_id='entity_live'"
                ).fetchone()[0]
                self.assertEqual(revoked, 1)

            # Idempotent second disable -> succeeds cleanly with idempotent=True
            dis2 = app.dispatch(
                "disable-channel-authorization",
                {"channel": "live"},
                app.config.revision(),
                session,
            )
            self.assertTrue(dis2["channelAuthorization"]["idempotent"])

            # Reboot & gateway reconnect -> strictly stays OFF!
            app.strategy.stop(shutdown=True)
            app.strategy.resume()
            phase["live"] = "startup"
            app.gateway.poll()
            phase["live"] = "ready"
            after_reboot = app.strategy.subaccounts.summary()["live"]
            self.assertFalse(after_reboot["authorizationEnabled"])
            self.assertFalse(after_reboot["executing"])
            self.assertEqual(after_reboot["worker"]["mode"], "watch")

    def test_manual_restart_reconciles_only_the_original_disconnect(self):
        root, _, key, clock, app, session, accounts, _, _ = self._build_env(
            with_workers=True
        )
        subs = app.strategy.subaccounts

        def probe():
            app.dispatch(
                "probe-channel",
                {"channel": "live", "target": "entity_live"},
                app.config.revision(),
                session,
            )

        def arm():
            app.dispatch(
                "arm-channel-orders",
                dict(
                    channel="live",
                    target="entity_live",
                    account=accounts["live"],
                    confirm="LIVE",
                    key=key,
                    duration_seconds=600,
                ),
                app.config.revision(),
                session,
            )

        with (
            closing(sqlite3.connect(subs.path, isolation_level=None)) as db,
            patch("host_subaccounts.time.monotonic", side_effect=clock.monotonic),
            patch("host_subaccounts.time.time_ns", side_effect=clock.time_ns),
        ):
            self._enable(app, session, key, "paper", accounts["paper"])
            insert = (
                "INSERT INTO coordinated_parent_orders VALUES "
                "(?, 'entity_live', 'live', 'uncertain_disconnected', 1)"
            )
            db.execute(insert, ("original",))
            with self.assertRaisesRegex(Refused, "pending"):
                self._enable(app, session, key, "live", accounts["live"])
            self.assertFalse(subs.is_persistent_enabled("live"))
            probe()
            db.execute("UPDATE coordinated_parent_orders SET updated_ns=2")
            with self.assertRaisesRegex(Refused, "changed"):
                arm()
            db.execute(
                "UPDATE entity_accounts SET execution_enabled=1 WHERE account_id='entity_live'"
            )
            probe()
            with self.assertRaisesRegex(Refused, "pending"):
                arm()
            db.execute(
                "UPDATE entity_accounts SET execution_enabled=0 WHERE account_id='entity_live'"
            )
            probe()
            with (
                patch.object(
                    subs, "_has_pending_decision_orders", return_value=(True, False)
                ),
                self.assertRaisesRegex(Refused, "pending"),
            ):
                arm()
            self.assertFalse((root / "live-envelopes.jsonl").exists())
            probe()
            arm()
            subs.poll()
            self.assertTrue(subs.armed_channels["live"])
            self.assertFalse(subs.is_persistent_enabled("live"))
            self.assertEqual(
                db.execute(
                    "SELECT execution_enabled FROM entity_accounts WHERE account_id='entity_live'"
                ).fetchone(),
                (0,),
            )
            db.execute(insert, ("new",))
            subs.poll()
            self.assertFalse(subs.armed_channels["live"])
            self.assertTrue(subs.armed_channels["paper"])
            self.assertNotIn("live", subs._recovering)
            db.execute(
                "UPDATE coordinated_parent_orders SET status='filled' WHERE parent_tracking_id='new'"
            )
            probe()
            arm()
            db.execute(
                "DELETE FROM coordinated_parent_orders WHERE parent_tracking_id='original'"
            )
            subs.poll()
            self.assertFalse(subs.armed_channels["live"])
            self.assertTrue(subs.armed_channels["paper"])
            db.execute(insert, ("original",))
            probe()
            arm()
            db.execute("UPDATE coordinated_parent_orders SET status='filled'")
            subs.poll()
            self.assertTrue(subs.armed_channels["live"])
            self.assertNotIn("live", subs._recovering)
            db.execute(
                "UPDATE coordinated_parent_orders SET status='uncertain_disconnected' WHERE parent_tracking_id='original'"
            )
            subs.poll()
            self.assertFalse(subs.armed_channels["live"])
            self.assertTrue(subs.armed_channels["paper"])

    def test_reboot_and_reconnect_preserve_choice_and_gate_on_full_reverification(self):
        root, release, key, clock, app, session, accounts, coord, phase = (
            self._build_env(with_workers=True, finance459=True)
        )
        subs = app.strategy.subaccounts
        with (
            patch("host_subaccounts.time.monotonic", side_effect=clock.monotonic),
            patch("host_subaccounts.time.time_ns", side_effect=clock.time_ns),
        ):
            self._enable(app, session, key, "live", accounts["live"])
            self.assertEqual(subs.summary()["live"]["executionState"], "executing")

            # Simulate service shutdown + reboot while gateway is NOT ready yet
            app.strategy.stop(shutdown=True)
            phase["live"] = "stopped"
            subs._coordinator = lambda *, startup=False, _c=coord: _c
            subs.on_boot_reset()
            st = subs.summary()["live"]
            self.assertTrue(st["authorizationEnabled"])
            self.assertEqual(st["executionState"], "blocked")
            self.assertFalse(st["executing"])
            self.assertIn("gateway_not_ready", st["blockReasons"])
            self.assertEqual(st["worker"]["mode"], "watch")

            # Gateway becomes ready -> full verification passes -> resumes cleanly!
            phase["live"] = "ready"
            st = subs.summary()["live"]
            self.assertTrue(st["authorizationEnabled"])
            self.assertEqual(st["executionState"], "executing")
            self.assertTrue(st["executing"])
            self.assertEqual(st["blockReasons"], [])
            self.assertEqual(st["worker"]["mode"], "execute")

            # Now test EVERY single blocking condition during reconnect!
            def disconnect_inject_reconnect(inject_fn, expected_reason, cleanup_fn):
                phase["live"] = "startup"
                subs.suspend_channel_execution("live", reason="gateway_not_ready")
                inject_fn()
                before_envelopes = len(
                    (root / "live-envelopes.jsonl").read_text().splitlines()
                )
                phase["live"] = "ready"
                blocked = subs.summary()["live"]
                self.assertTrue(
                    blocked["authorizationEnabled"],
                    f"switch preserved for {expected_reason}",
                )
                self.assertEqual(
                    blocked["executionState"],
                    "blocked",
                    f"blocked for {expected_reason}",
                )
                self.assertFalse(
                    blocked["executing"], f"not executing for {expected_reason}"
                )
                self.assertIn(expected_reason, blocked["blockReasons"])
                self.assertEqual(blocked["worker"]["mode"], "watch")
                after_envelopes = len(
                    (root / "live-envelopes.jsonl").read_text().splitlines()
                )
                self.assertEqual(
                    after_envelopes,
                    before_envelopes,
                    "must NEVER start duplicate execution",
                )
                cleanup_fn()

            # (a) Open order_reservations
            disconnect_inject_reconnect(
                lambda: sqlite3.connect(subs.path).executescript(
                    "INSERT INTO order_reservations VALUES ('r1','entity_live','alpha','submitted_open',1);"
                ),
                "pending_orders_detected",
                lambda: sqlite3.connect(subs.path).executescript(
                    "DELETE FROM order_reservations WHERE tracking_id='r1';"
                ),
            )

            # (b) Uncertain coordinated_parent_orders
            disconnect_inject_reconnect(
                lambda: sqlite3.connect(subs.path).executescript(
                    "INSERT INTO coordinated_parent_orders VALUES ('p1','entity_live','live','uncertain_disconnected',1);"
                ),
                "pending_orders_detected",
                lambda: sqlite3.connect(subs.path).executescript(
                    "DELETE FROM coordinated_parent_orders WHERE parent_tracking_id='p1';"
                ),
            )

            # (c) Legacy decision ledger pending order
            dec_dir = subs.data / "finance-state/decisions"
            dec_dir.mkdir(parents=True, exist_ok=True)
            dec_path = (
                dec_dir
                / f"live-{hashlib.sha256(accounts['live'].encode()).hexdigest()[:24]}.sqlite3"
            )

            def _make_pending_dec():
                with closing(sqlite3.connect(dec_path)) as db, db:
                    db.execute(
                        "CREATE TABLE IF NOT EXISTS executions (id INT, status TEXT)"
                    )
                    db.execute("INSERT INTO executions VALUES (1, 'pending')")

            disconnect_inject_reconnect(
                _make_pending_dec,
                "pending_orders_detected",
                lambda: dec_path.unlink(missing_ok=True),
            )

            # (d) Corrupt / unreadable decision ledger -> fail closed
            disconnect_inject_reconnect(
                lambda: dec_path.write_bytes(b"not-a-valid-sqlite-database"),
                "ledger_unreadable",
                lambda: dec_path.unlink(missing_ok=True),
            )

            # (e) reconciliation_clean = 0
            disconnect_inject_reconnect(
                lambda: sqlite3.connect(subs.path).executescript(
                    "UPDATE entity_accounts SET reconciliation_clean=0 WHERE account_id='entity_live';"
                ),
                "reconciliation_required",
                lambda: sqlite3.connect(subs.path).executescript(
                    "UPDATE entity_accounts SET reconciliation_clean=1 WHERE account_id='entity_live';"
                ),
            )

            # (f) external_quarantined = 1
            disconnect_inject_reconnect(
                lambda: sqlite3.connect(subs.path).executescript(
                    "UPDATE entity_accounts SET external_quarantined=1 WHERE account_id='entity_live';"
                ),
                "external_positions_quarantined",
                lambda: sqlite3.connect(subs.path).executescript(
                    "UPDATE entity_accounts SET external_quarantined=0 WHERE account_id='entity_live';"
                ),
            )

            # (g) Active stop_new_orders_fences (entity scope)
            disconnect_inject_reconnect(
                lambda: app.dispatch(
                    "stop-new-orders",
                    {"scope": "entity", "account_id": "entity_live"},
                    app.config.revision(),
                    session,
                ),
                "stop_new_orders_active",
                lambda: sqlite3.connect(subs.path).executescript(
                    "DELETE FROM stop_new_orders_fences;"
                ),
            )

            # (h) Risk profile digest changed
            disconnect_inject_reconnect(
                lambda: sqlite3.connect(subs.path).executescript(
                    f"UPDATE entity_accounts SET risk_profile_digest='{'f' * 64}' WHERE account_id='entity_live';"
                ),
                "risk_profile_missing",
                lambda: sqlite3.connect(subs.path).executescript(
                    f"UPDATE entity_accounts SET risk_profile_digest='{'b' * 64}' WHERE account_id='entity_live';"
                ),
            )

            # (i) Strategy binding revision bumped / switch_state != steady
            disconnect_inject_reconnect(
                lambda: sqlite3.connect(subs.path).executescript(
                    "UPDATE subaccount_strategy_bindings SET binding_revision=2 WHERE account_id='entity_live';"
                ),
                "strategy_binding_missing",
                lambda: sqlite3.connect(subs.path).executescript(
                    "UPDATE subaccount_strategy_bindings SET binding_revision=1 WHERE account_id='entity_live';"
                ),
            )

            # (j) Account identity changed in ibkr_entity_bindings -> NEVER transfers permission!
            disconnect_inject_reconnect(
                lambda: sqlite3.connect(subs.path).executescript(
                    f"UPDATE ibkr_entity_bindings SET subject='{subject('U999999')}' WHERE account_id='entity_live';"
                ),
                "account_identity_changed",
                lambda: sqlite3.connect(subs.path).executescript(
                    f"UPDATE ibkr_entity_bindings SET subject='{subject(accounts['live'])}' WHERE account_id='entity_live';"
                ),
            )

            # After all faults cleared, reconnect resumes cleanly!
            recovered = subs.summary()["live"]
            self.assertEqual(recovered["executionState"], "executing")
            self.assertTrue(recovered["executing"])
            self.assertEqual(recovered["blockReasons"], [])

    def test_paper_and_live_channel_isolation(self):
        _, _, key, clock, app, session, accounts, _, _ = self._build_env(
            with_workers=False, finance459=True
        )
        with (
            patch("host_subaccounts.time.monotonic", side_effect=clock.monotonic),
            patch("host_subaccounts.time.time_ns", side_effect=clock.time_ns),
        ):
            # Paper ON, Live OFF
            self._enable(app, session, key, "paper", accounts["paper"])
            st = app.status(session)["channels"]
            self.assertTrue(st["paper"]["authorizationEnabled"])
            self.assertTrue(st["paper"]["executing"])
            self.assertFalse(st["live"]["authorizationEnabled"])
            self.assertFalse(st["live"]["executing"])

            # Reboot preserves Paper ON and Live OFF independently
            app.strategy.subaccounts.on_boot_reset()
            st = app.status(session)["channels"]
            self.assertTrue(st["paper"]["authorizationEnabled"])
            self.assertTrue(st["paper"]["executing"])
            self.assertFalse(st["live"]["authorizationEnabled"])
            self.assertFalse(st["live"]["executing"])

            # Reverse: enable Live, disable Paper -> Live ON, Paper OFF
            self._enable(app, session, key, "live", accounts["live"])
            app.dispatch(
                "disable-channel-authorization",
                {"channel": "paper"},
                app.config.revision(),
                session,
            )
            st = app.status(session)["channels"]
            self.assertFalse(st["paper"]["authorizationEnabled"])
            self.assertFalse(st["paper"]["executing"])
            self.assertTrue(st["live"]["authorizationEnabled"])
            self.assertTrue(st["live"]["executing"])

    def test_legacy_temporary_grant_never_silently_upgrades_to_persistent(self):
        for with_persistent_column in (False, True):
            with self.subTest(with_persistent_column=with_persistent_column):
                _, _, key, clock, app, session, accounts, _, _ = self._build_env(
                    with_workers=False, finance459=with_persistent_column
                )
                subs = app.strategy.subaccounts
                now = clock.time_ns()
                # Inject a legacy active temporary grant directly into DB (no channel-authorizations.json)
                with closing(sqlite3.connect(subs.path)) as db, db:
                    if with_persistent_column:
                        db.execute(
                            """INSERT INTO entity_live_grants
                               (account_id, operator, parent_profile_digest, issued_ns, armed_ns,
                                expires_ns, persistent, account_subject, revoked, updated_ns)
                               VALUES ('entity_live', 'legacy-ref', ?, ?, ?, ?, 0, ?, 0, ?)""",
                            (
                                "b" * 64,
                                now,
                                now,
                                now + 3600 * 10**9,
                                subject(accounts["live"]),
                                now,
                            ),
                        )
                    else:
                        db.execute(
                            """INSERT INTO entity_live_grants
                               (account_id, operator, parent_profile_digest, issued_ns, armed_ns,
                                expires_ns, revoked, updated_ns)
                               VALUES ('entity_live', 'legacy-ref', ?, ?, ?, ?, 0, ?)""",
                            ("b" * 64, now, now, now + 3600 * 10**9, now),
                        )
                with (
                    patch(
                        "host_subaccounts.time.monotonic", side_effect=clock.monotonic
                    ),
                    patch("host_subaccounts.time.time_ns", side_effect=clock.time_ns),
                ):
                    subs.on_boot_reset()
                    st = subs.summary()["live"]
                    self.assertFalse(st["authorizationEnabled"])
                    self.assertEqual(st["authorizationMode"], "off")
                    self.assertTrue(st["legacyTemporaryDetected"])
                    self.assertFalse(st["executing"])
                    self.assertIn(
                        "legacy_temporary_authorization_not_migrated",
                        st["blockReasons"],
                    )
                    self.assertIn("authorization_disabled", st["blockReasons"])
                    self.assertFalse(subs.auth_state_path.exists())

                    # Explicit enable clears legacy flag and activates persistent auth
                    self._enable(app, session, key, "live", accounts["live"])
                    st2 = subs.summary()["live"]
                    self.assertTrue(st2["authorizationEnabled"])
                    self.assertFalse(st2["legacyTemporaryDetected"])
                    self.assertEqual(st2["blockReasons"], [])

    def test_changing_channel_account_revokes_and_never_transfers_authorization(self):
        root, _, key, clock, app, session, accounts, _, _ = self._build_env(
            with_workers=False, finance459=True
        )
        with (
            patch("host_subaccounts.time.monotonic", side_effect=clock.monotonic),
            patch("host_subaccounts.time.time_ns", side_effect=clock.time_ns),
        ):
            self._enable(app, session, key, "live", accounts["live"])
            self.assertTrue(
                app.status(session)["channels"]["live"]["authorizationEnabled"]
            )
            # Replace Live profile with a DIFFERENT broker account -> must immediately revoke!
            app.dispatch(
                "ibkr-channel",
                {
                    "channel": "live",
                    "value": {
                        "mode": "live",
                        "account": "U888888",
                        "username": "demo_live_new",
                        "password": "synthetic-new",
                    },
                },
                app.config.revision(),
                session,
            )
            st = app.status(session)["channels"]["live"]
            self.assertFalse(st["authorizationEnabled"])
            self.assertFalse(st["executing"])
            self.assertFalse(st["armed"])
            # Even after reboot, stays OFF (never transferred to U888888!)
            app.strategy.subaccounts.on_boot_reset()
            st2 = app.status(session)["channels"]["live"]
            self.assertFalse(st2["authorizationEnabled"])
            self.assertFalse(st2["executing"])
            # Verify channel secret file was updated
            self.assertTrue((root / "secrets" / CHANNEL_SECRETS["live"]).exists())

    def test_holder_socket_persistent_auth_and_admin_key_verification(self):
        _, _, key, clock, app, _, accounts, _, _ = self._build_env(
            with_workers=False, finance459=True
        )
        binding = secrets.token_hex(32)
        with (
            patch("host_subaccounts.time.monotonic", side_effect=clock.monotonic),
            patch("host_subaccounts.time.time_ns", side_effect=clock.time_ns),
        ):
            holder_invoke(
                app,
                {
                    "binding": binding,
                    "action": "probe-channel",
                    "args": {"channel": "paper", "target": "entity_paper"},
                    "revision": app.config.revision(),
                    "confirmation": None,
                },
            )
            # Wrong admin key rejected
            with self.assertRaisesRegex(Refused, "auth"):
                holder_invoke(
                    app,
                    {
                        "binding": binding,
                        "action": "enable-channel-authorization",
                        "args": {
                            "channel": "paper",
                            "account": accounts["paper"],
                            "confirm": "PAPER",
                            "key": "wrong-key",
                            "target": "entity_paper",
                        },
                        "revision": app.config.revision(),
                        "confirmation": None,
                    },
                )
            # Correct admin key accepted
            res = holder_invoke(
                app,
                {
                    "binding": binding,
                    "action": "enable-channel-authorization",
                    "args": {
                        "channel": "paper",
                        "account": accounts["paper"],
                        "confirm": "PAPER",
                        "key": key,
                        "target": "entity_paper",
                    },
                    "revision": app.config.revision(),
                    "confirmation": None,
                },
            )
            self.assertTrue(res["status"]["channels"]["paper"]["authorizationEnabled"])
            self.assertNotIn(accounts["paper"], json.dumps(res))
            self.assertNotIn(key, json.dumps(res))
            # Holder disable works immediately
            res2 = holder_invoke(
                app,
                {
                    "binding": binding,
                    "action": "disable-channel-authorization",
                    "args": {"channel": "paper"},
                    "revision": app.config.revision(),
                    "confirmation": None,
                },
            )
            self.assertFalse(
                res2["status"]["channels"]["paper"]["authorizationEnabled"]
            )

    @unittest.skipUnless(shutil.which("node"), "needs node")
    def test_setup_js_persistent_trade_auth_suite(self):
        script = REPO / "tests/host_setup_persistent_trade_auth_js_test.mjs"
        result = subprocess.run(
            ["node", str(script)],
            cwd=REPO,
            capture_output=True,
            text=True,
            timeout=30,
            check=False,
        )
        self.assertEqual(
            result.returncode,
            0,
            msg=f"node test failed:\nSTDOUT:\n{result.stdout}\nSTDERR:\n{result.stderr}",
        )
        self.assertIn("PASS #308", result.stdout)


if __name__ == "__main__":
    unittest.main(verbosity=2)
