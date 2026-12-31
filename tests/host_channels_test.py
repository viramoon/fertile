"""Offline host controls against the same SQLite contract consumed by finance-api."""

from dataclasses import replace
from decimal import Decimal
from io import StringIO
import json
from pathlib import Path
import sys
import tempfile
import time
import unittest
from unittest.mock import patch

REPO = Path(__file__).resolve().parents[1]
sys.path[:0] = [str(REPO / "scripts"), str(REPO / "finance/python"), str(REPO / "tests")]
from fertile_finance.runtime.subaccount_coordinator import (
    CoordinatorError,
    IsolatedBrokerTestDouble,
    QuoteSnapshot,
    SubAccountCoordinator,
    SubAccountTargetIntent,
    default_subaccounts_db_path,
)
from fertile_finance.runtime.subaccount_risk import RiskProfile
from host_config import Refused, admin_token, initialize, private_dir, write
from host_setup import Console
from ibkr_config import CHANNEL_SECRETS, load_dual_channels


class HostChannels(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        for name in ("config", "run", "data", "data/replay"):
            (self.root / name).mkdir(mode=0o700)
        (self.root / "run/control.lock").touch(mode=0o600)
        self.runtime = self.root / "config/runtime.env"
        self.runtime.write_text("FERTILE_MARKET_SOURCE=replay\n")
        self.secrets = private_dir(self.root / "secrets")
        tty = StringIO()
        tty.isatty = lambda: True
        initialize(self.secrets, "initialize", tty)
        self.key = admin_token(self.secrets)
        self.app = Console(self.root, REPO)
        self.session = self.app.authenticate("login", self.key)
        self.subs = self.app.strategy.subaccounts
        self.addCleanup(self.subs.close)
        self.cfg = {}
        for ch in ("paper", "live"):
            profile = {
                "mode": ch,
                "account": ("DU" if ch == "paper" else "U") + "123456",
                "username": "demo_" + ch,
                "password": "synthetic-only",
            }
            self.cfg[ch] = profile
            self.invoke("ibkr-channel", channel=ch, value=profile)

    def invoke(self, action, **args):
        return self.app.dispatch(action, args, self.app.config.revision(), self.session)

    def arm(self, ch, duration=3600):
        return self.invoke(
            "arm-channel-orders",
            channel=ch,
            key=self.key,
            account=self.cfg[ch]["account"],
            confirm=ch.upper(),
            duration_seconds=duration,
        )["channelOrderGrant"]

    def seed_accounts(self):
        coord = self.subs._coordinator()
        self.assertEqual(
            self.subs.path, default_subaccounts_db_path(self.root / "data/replay")
        )
        for ch in ("paper", "live"):
            account = "entity_" + ch
            coord.register_entity_account(
                account, environment=ch, currency="USD", verified_capital="100000.00"
            )
            profile = RiskProfile(
                risk_profile_id="risk_" + ch,
                version=1,
                max_order_notional="5000",
                max_gross_exposure="10000",
                max_daily_buy_notional="10000",
                max_symbol_notional="6000",
                max_daily_orders=20,
                max_daily_loss="1000",
                max_drawdown_bps="900",
                max_quote_age_ns=5_000_000_000,
                max_signal_age_ns=60_000_000_000,
            )
            coord.bind_entity_risk_profile(account, profile)
            coord.register_sub_account(
                account,
                "child",
                allocated_capital="10000.00",
                strategy_id="trial",
                strategy_version="1.0.0",
                strategy_digest="a" * 64,
            )
            coord.bind_subaccount_risk_profile(account, "child", profile)
            if ch == "live":
                coord.record_preflight_check(
                    account, passed=True, preflight_digest="d" * 64
                )
                coord.authorize_live_execution(
                    account, operator="test", issued_ns=time.time_ns()
                )
            coord.set_entity_execution_mode(account, "execution_enabled")
            coord.set_subaccount_execution_mode(account, "child", "execution_enabled")
        return coord

    def targeted(self, ch, target, duration=60):
        self.invoke("probe-channel", channel=ch, target=target)
        return self.invoke(
            "arm-channel-orders",
            channel=ch,
            account=self.cfg[ch]["account"],
            confirm=ch.upper(),
            key=self.key,
            duration_seconds=duration,
            target=target,
        )["status"]["channels"][ch]

    def add_sibling(self, coord, channel):
        account = "other_" + channel
        coord.register_entity_account(
            account, environment=channel, currency="USD", verified_capital="100000"
        )
        with coord.risk_engine._immediate_tx() as db:
            profile = coord.risk_engine._get_bound_entity_profile_tx(db, "entity_" + channel)
        coord.bind_entity_risk_profile(account, profile)
        coord.register_sub_account(
            account,
            "child",
            allocated_capital="10000",
            strategy_id="sibling",
            strategy_version="1.0.0",
            strategy_digest="b" * 64,
        )
        coord.bind_subaccount_risk_profile(account, "child", profile)
        if channel == "live":
            coord.record_preflight_check(account, passed=True, preflight_digest="e" * 64)
            coord.authorize_live_execution(account, operator="test", issued_ns=time.time_ns())
        coord.set_entity_execution_mode(account, "execution_enabled")
        coord.set_subaccount_execution_mode(account, "child", "execution_enabled")

    def assert_execution(self, coord, account, expected):
        ledger = coord.risk_engine.load_entity_ledger(account)
        self.assertEqual(ledger.execution_enabled, expected)
        self.assertEqual(ledger.sub_accounts["child"].execution_enabled, expected)
        self.assertEqual(
            coord.inspect_strategy_switch(account, "child").execution_mode,
            "execution_enabled" if expected else "signal_only",
        )

    def test_channel_stop_covers_siblings_but_not_the_other_environment(self):
        coord = self.seed_accounts()
        for ch in ("paper", "live"):
            self.add_sibling(coord, ch)
            self.targeted(ch, "entity_" + ch)
        self.invoke("stop-channel-orders", channel="live")
        for prefix in ("entity_", "other_"):
            self.assert_execution(coord, prefix + "paper", True)
            self.assert_execution(coord, prefix + "live", False)
            with self.assertRaisesRegex(ValueError, "live_authorization"):
                coord.set_entity_execution_mode(prefix + "live", "execution_enabled")
        self.assertTrue(self.app.status()["channels"]["paper"]["armed"])
        self.invoke("stop-channel-orders", channel="paper")
        for prefix in ("entity_", "other_"):
            self.assert_execution(coord, prefix + "paper", False)

    def test_expiry_and_entity_fence_do_not_disarm_siblings(self):
        coord = self.seed_accounts()
        for ch in ("paper", "live"):
            self.add_sibling(coord, ch)
            self.targeted(ch, "entity_" + ch, duration=2)
        self.invoke("stop-new-orders", scope="entity", account_id="entity_paper")
        with patch("host_subaccounts.time.monotonic", return_value=time.monotonic() + 3):
            status = self.app.status()["channels"]
        for ch in ("paper", "live"):
            self.assertFalse(status[ch]["armed"])
            self.assert_execution(coord, "entity_" + ch, False)
            self.assert_execution(coord, "other_" + ch, True)
        coord.set_entity_execution_mode("other_live", "execution_enabled")

    def test_profile_change_and_gateway_stop_revoke_the_selected_channel(self):
        coord = self.seed_accounts()
        for ch in ("paper", "live"):
            self.add_sibling(coord, ch)
            self.targeted(ch, "entity_" + ch)
        self.invoke("ibkr-channel", channel="paper", value=self.cfg["paper"])
        for prefix in ("entity_", "other_"):
            self.assert_execution(coord, prefix + "paper", False)
            self.assert_execution(coord, prefix + "live", True)
        self.assertIn("liveGrant", self.app.status()["channels"]["live"])
        self.invoke("stop-channel-gateway", channel="live")
        for prefix in ("entity_", "other_"):
            self.assert_execution(coord, prefix + "live", False)
        self.assertNotIn("liveGrant", self.app.status()["channels"]["live"])

    def test_pending_probe_tracks_its_target_and_only_its_original_session(self):
        coord = self.seed_accounts()
        self.add_sibling(coord, "paper")
        sibling = "other_paper"
        probe = self.invoke("probe-channel", channel="paper", target="entity_paper")
        self.assertEqual(
            probe["status"]["channels"]["paper"]["probeTargetAccountId"], "entity_paper"
        )
        other = self.app.authenticate("login", self.key)
        self.assertIsNone(self.app.status(other)["channels"]["paper"]["probeTargetAccountId"])
        self.invoke("stop-new-orders", scope="entity", account_id="entity_paper")
        slot = self.app.status(self.session)["channels"]["paper"]
        self.assertFalse(slot["probed"])
        self.assertIsNone(slot["probeTargetAccountId"])
        self.assert_execution(coord, sibling, True)
        with self.assertRaisesRegex(Refused, "probe"):
            self.arm("paper")
        self.invoke("probe-channel", channel="paper", target=sibling)
        with coord.risk_engine._immediate_tx() as db:
            db.execute(
                "UPDATE subaccount_strategy_bindings SET strategy_version='2.0.0' WHERE account_id=?",
                (sibling,),
            )
        self.assertFalse(self.app.status(self.session)["channels"]["paper"]["probed"])
        self.assert_execution(coord, sibling, True)

    def test_explicit_grant_uses_account_ledger_and_independent_modes(self):
        coord = self.seed_accounts()
        self.subs.disarm_channel("live")
        paper = self.targeted("paper", "entity_paper")
        self.assertEqual(paper["targetAccountId"], "entity_paper")
        self.assertNotIn("liveGrant", paper)
        self.assertNotIn("liveGrant", self.app.status()["channels"]["live"])
        status = self.targeted("live", "entity_live")
        grant = status["liveGrant"]
        self.assertEqual(grant["accountId"], "entity_live")
        self.assertRegex(grant["reference"], r"^grant-live-[a-f0-9]{32}$")
        self.assertEqual(int(grant["expiresNs"]) - int(grant["issuedNs"]), 60 * 10**9)
        self.assertFalse(status["entities"][0]["enabled"])
        self.assertEqual(status["entities"][0]["children"][0]["version"], "1.0.0")
        coord.set_entity_execution_mode("entity_live", "execution_enabled")
        self.assertTrue(self.app.status()["channels"]["live"]["entities"][0]["enabled"])
        self.invoke("stop-channel-orders", channel="live")
        channels = self.app.status()["channels"]
        self.assertNotIn("liveGrant", channels["live"])
        self.assertTrue(channels["paper"]["armed"])
        self.assertTrue(channels["paper"]["entities"][0]["enabled"])

    def test_no_alias_substitution_or_reuse_after_plan_change(self):
        coord = self.seed_accounts()
        with self.assertRaisesRegex(Refused, "target"):
            self.invoke("probe-channel", channel="paper", target="entity_live")
        self.invoke("probe-channel", channel="live", target="entity_live")
        with self.assertRaisesRegex(Refused, "target"):
            self.arm("live")
        self.targeted("live", "entity_live")
        with coord.risk_engine._immediate_tx() as db:
            db.execute(
                "UPDATE subaccount_strategy_bindings SET strategy_version='2.0' WHERE account_id='entity_live'"
            )
        self.assertNotIn("liveGrant", self.app.status()["channels"]["live"])
        with self.assertRaisesRegex(ValueError, "live_authorization"):
            coord.set_entity_execution_mode("entity_live", "execution_enabled")

    def test_replaced_credentials_reboot_and_unknown_receipt_fail_closed(self):
        coord = self.seed_accounts()
        self.targeted("live", "entity_live")
        self.invoke("ibkr-channel", channel="live", value=self.cfg["live"])
        self.assertFalse(self.app.status()["channels"]["live"]["armed"])
        self.targeted("live", "entity_live")
        with coord.risk_engine._immediate_tx() as db:
            db.execute("DELETE FROM entity_live_grants")
        self.assertNotIn("liveGrant", self.app.status()["channels"]["live"])
        self.targeted("live", "entity_live")
        self.subs.on_boot_reset()
        self.assertNotIn("liveGrant", self.app.status()["channels"]["live"])


    def test_target_expiry_does_not_change_other_plan(self):
        coord = self.seed_accounts()
        with coord.risk_engine._immediate_tx() as db:
            db.execute("UPDATE subaccount_strategy_bindings SET strategy_version='2.0' WHERE account_id='entity_paper'")
        self.targeted("paper", "entity_paper")
        self.targeted("live", "entity_live", duration=2)
        with patch("host_subaccounts.time.monotonic", return_value=time.monotonic()+3):
            channels = self.app.status()["channels"]
        self.assertNotIn("liveGrant", channels["live"])
        self.assertFalse(channels["live"]["entities"][0]["enabled"])
        self.assertEqual(channels["paper"]["entities"][0]["children"][0]["version"],"2.0")
        self.assertTrue(channels["paper"]["entities"][0]["enabled"])

    def test_expiry_revokes_only_live_including_bindings_and_grants(self):
        coord = self.seed_accounts()
        for ch in ("paper", "live"):
            self.invoke("probe-channel", channel=ch)
            self.assertTrue(self.arm(ch, 60)["simulated"])
        with patch(
            "host_subaccounts.time.monotonic", return_value=time.monotonic() + 61
        ):
            state = self.app.status()["channels"]
        self.assertFalse(state["live"]["armed"])
        self.assertTrue(state["paper"]["armed"])
        self.assertEqual(state["live"]["subAccountCount"], 1)
        self.assertEqual(state["paper"]["subAccountCount"], 1)
        for ch in ("paper", "live"):
            ledger = coord.risk_engine.load_entity_ledger("entity_" + ch)
            self.assertEqual(ledger.execution_enabled, ch == "paper")
            self.assertEqual(
                ledger.sub_accounts["child"].execution_enabled, ch == "paper"
            )
            self.assertEqual(ledger.unallocated_cash, Decimal("90000.00"))
        with self.assertRaisesRegex(ValueError, "live_authorization"):
            coord.set_entity_execution_mode("entity_live", "execution_enabled")
        self.assertEqual(
            coord.inspect_strategy_switch("entity_live", "child").execution_mode,
            "signal_only",
        )
        self.app.strategy.resume()
        self.assertFalse(self.app.status()["channels"]["paper"]["armed"])
        self.assertFalse(
            self.subs.coordinator.risk_engine.load_entity_ledger(
                "entity_paper"
            ).execution_enabled
        )

    def test_host_stop_between_reservation_and_send_reaches_other_connection(self):
        # The host writes through one connection. A separate Finance worker must
        # observe the stop even after it has already reserved risk and cash.
        self.seed_accounts()
        account = "entity_paper"
        broker = IsolatedBrokerTestDouble(account_id=account, environment="paper")
        now = time.time_ns()
        quote = QuoteSnapshot(
            symbol="AAPL.XNAS",
            bid="199.95",
            ask="200.00",
            bid_size=20,
            ask_size=20,
            observed_ns=now,
        )
        broker.set_quote(quote)

        def stop_in_flight(order):
            self.assertEqual(order.status, "reserved")
            receipt = self.invoke(
                "stop-new-orders",
                scope="sub_account",
                account_id=account,
                sub_account_id="child",
            )["fence"]
            self.assertEqual(receipt["openOrders"], 1)

        with SubAccountCoordinator(
            self.subs.path, reset_execution_on_startup=False
        ) as worker:
            worker.attach_venue_adapter(account, broker)
            if (REPO / "finance/python/fertile_finance/core/market_policy.py").is_file():
                # An unqualified first order must fail even with a fresh quote.
                bare = replace(quote, symbol="AAPL")
                broker.set_quote(bare)
                blocked = worker.coordinate_cycle(
                    account,
                    [SubAccountTargetIntent("child", bare.symbol, 5, now)],
                    {bare.symbol: bare},
                    now_ns=now + 1,
                )
                self.assertEqual(blocked.outcomes[0].reason, "unverified_instrument")
                self.assertFalse(broker.submitted_orders)
            cycle = worker.coordinate_cycle(
                account,
                [SubAccountTargetIntent("child", quote.symbol, 5, now)],
                {quote.symbol: quote},
                now_ns=now + 10,
                pre_send_hook=stop_in_flight,
            )
            self.assertEqual(cycle.outcomes[0].reason, "stop_new_orders_sub_account")
            self.assertEqual(cycle.parent_orders[0].status, "not_sent")
            self.assertEqual(cycle.submitted_broker_order_count, 0)
            self.assertFalse(broker.submitted_orders)
            ledger = worker.risk_engine.load_entity_ledger(account)
            self.assertEqual(ledger.sub_accounts["child"].reserved_cash, Decimal("0"))

    def test_stops_visible_to_coordinator_and_survive_restart(self):
        coord = self.seed_accounts()
        self.invoke(
            "stop-new-orders",
            scope="sub_account",
            account_id="entity_paper",
            sub_account_id="child",
        )
        with self.assertRaisesRegex(CoordinatorError, "stop_new_orders_active"):
            coord.set_subaccount_execution_mode(
                "entity_paper", "child", "execution_enabled"
            )
        self.invoke("stop-new-orders", scope="entity", account_id="entity_paper")
        with self.assertRaisesRegex(CoordinatorError, "stop_new_orders_active"):
            coord.set_entity_execution_mode("entity_paper", "execution_enabled")
        self.assertTrue(
            coord.risk_engine.load_entity_ledger("entity_live").execution_enabled
        )
        receipt = self.invoke("stop-new-orders", scope="global")["fence"]
        self.assertTrue(receipt["active"])
        self.assertEqual((receipt["openOrders"], receipt["openPositions"]), (0, 0))
        self.app.strategy.resume()
        status = self.app.status()["channels"]
        self.assertEqual(status["paper"]["activeFences"], 3)
        self.assertEqual(status["live"]["activeFences"], 1)
        self.assertEqual(len(self.subs.coordinator.risk_engine.active_fences()), 3)
        self.invoke("probe-channel", channel="live")
        with self.assertRaises(Refused):
            self.arm("live")

    def test_probe_is_bound_to_session_channel_and_credential_version(self):
        with self.assertRaisesRegex(Refused, "duplicate_channel_login"):
            self.invoke(
                "ibkr-channel",
                channel="paper",
                value=dict(self.cfg["paper"], username=" DEMO_live "),
            )
        self.assertFalse(load_dual_channels(self.root, read=False)["live"].values)
        self.invoke("probe-channel", channel="live")
        other = self.app.authenticate("login", self.key)
        old, self.session = self.session, other
        self.invoke("probe-channel", channel="paper")
        with self.assertRaisesRegex(Refused, "probe"):
            self.arm("live")
        self.session = old
        for duration in (0, True, 28801, "1"):
            with self.assertRaisesRegex(Refused, "policy"):
                self.arm("live", duration)
        path = self.secrets / CHANNEL_SECRETS["live"]
        previous = self.app.config.revision()
        write(path, path.read_bytes())
        self.assertNotEqual(previous, self.app.config.revision())
        with self.assertRaisesRegex(Refused, "probe"):
            self.arm("live")
        report = json.dumps(self.app.status())
        for cfg in self.cfg.values():
            for key in ("account", "username", "password"):
                self.assertNotIn(cfg[key], report)

    def test_ib_requires_read_only_check_and_reconnect_disarms(self):
        self.runtime.write_text("FERTILE_MARKET_SOURCE=ib\n")
        self.app = Console(self.root, REPO)
        self.session = self.app.authenticate("login", self.key)
        gateway = self.app.gateway
        with self.assertRaisesRegex(Refused, "probe"):
            self.invoke("probe-channel", channel="live")
        tool = self.root / "tools/ibgateway/loopback.so"
        tool.parent.mkdir(parents=True)
        tool.touch()
        gateway.bin = self.root / "fake-ibgateway"
        gateway.bin.write_text("""#!/usr/bin/env python3
from pathlib import Path
import json,os,sys,time
assert sys.argv[1:3] == ["--channel","live"]
assert "IBKR_PASSWORD" not in os.environ
folder=Path(os.environ["FERTILE_ROOT"])/"run/ibgateway-live"
if sys.argv[3]=="check":
    (folder/"checked").touch()
    sys.exit(0)
if sys.argv[3]=="run":
    state=folder/"state.tmp"
    state.write_text(json.dumps({"state":"ready"}))
    state.chmod(0o600)
    os.utime(state, ns=(time.time_ns(), time.time_ns()))
    state.replace(folder/"state.json")
time.sleep(120)
""")
        gateway.bin.chmod(0o700)
        self.addCleanup(gateway.stop)
        self.invoke("login-channel-gateway", channel="live")
        deadline = time.monotonic() + 5
        while gateway.channel_state("live") != "ready" and time.monotonic() < deadline:
            time.sleep(0.02)
        self.invoke("probe-channel", channel="live")
        # A targetless check schedules read-only enrollment. It cannot arm an account.
        gateway.probe_channel("live")
        self.assertTrue((gateway.channel_dir("live") / "checked").exists())
        with self.assertRaisesRegex(Refused, "probe"):
            self.arm("live")
        write(gateway.channel_dir("live") / "state.json", b'{"state":"startup"}')
        gateway.poll()
        self.assertFalse(self.app.status()["channels"]["live"]["armed"])


class AccountProcesses(unittest.TestCase):
    """Exercise the production host's supervision protocol with no Finance upgrade."""

    def setUp(self):
        original = HostChannels()
        self.addCleanup(original.doCleanups)
        original.setUp()
        self.root, self.cfg, self.key = original.root, original.cfg, original.key
        self.release = self.root / "releases/test"
        self.lab = private_dir(self.root / "lab")
        self.quote = self.lab / "execution-grant.json"
        write(self.quote, json.dumps(dict(
            directory=str(self.root / "data"), non_display_execution=True,
            schema="mbp-1", license="synthetic", version="v1",
        )).encode())
        self.runtime = original.runtime
        self.runtime.write_text(
            "FERTILE_MARKET_SOURCE=ib\nFERTILE_ENABLE_ACCOUNTS=1\n"
            f"FERTILE_LAB_ROOT={self.lab}\nWEB_STRATEGY_LAB_PYTHON={sys.executable}\n"
        )
        self.module = self.release / "finance/python/fertile_finance/runtime/account_execution.py"
        self.module.parent.mkdir(parents=True)
        self.module.touch()
        (self.root / "current").symlink_to(self.release)
        for suffix in ("", "-live"):
            cmd = self.release / "finance/scripts" / ("finance-execute" + suffix)
            cmd.parent.mkdir(parents=True, exist_ok=True)
            cmd.write_text("""#!/usr/bin/env python3
import hashlib, json, os, stat, sys
from pathlib import Path
root = Path(os.environ["FERTILE_ROOT"])
channel = "live" if sys.argv[0].endswith("-live") else "paper"
assert sys.argv[1] == "--subaccounts" and len(sys.argv) == 3
assert stat.S_ISFIFO(os.fstat(0).st_mode)
assert os.environ["FERTILE_LAB_ROOT"] == str(root / "lab")
assert os.environ["FERTILE_DATA_ROOT"] == str(root / "data")
assert os.environ["FERTILE_ENABLE_ACCOUNTS"] == "1"
assert not any(k.startswith(("IB_", "IBKR_", "WEB_")) for k in os.environ)
if sys.argv[2] == "--execute":
    assert "FINANCE_EXECUTION_PYTHON" in os.environ
    envelope = json.loads(sys.stdin.buffer.readline())
    assert envelope["schema"] == "account-worker.v1"
    assert envelope["channel"] == channel and envelope["account_id"] == channel + "_desk"
    assert envelope["account"] == ("DU" if channel == "paper" else "U") + "123456"
    routes = root / "data/private-subaccounts" / ("routes-" + channel + ".json")
    assert hashlib.sha256(routes.read_bytes()).hexdigest() == envelope["route_sha256"]
    assert len(envelope["target_sha256"]) == 64
    if channel == "live":
        assert int(envelope["live_grant"]["issuedNs"]) == envelope["issued_ns"]
    else:
        assert envelope["live_grant"] is None
    print("denied" if (root / "deny").exists() else "ready", flush=True)
else:
    assert sys.argv[2] == "--watch" and "FINANCE_EXECUTION_PYTHON" not in os.environ
assert sys.stdin.buffer.read() == b""
(root / (channel + ".closed")).touch()
""")
            cmd.chmod(0o700)
        self.app = Console(self.root, self.release)
        self.addCleanup(self.app.strategy.stop, shutdown=True)
        self.session = self.app.authenticate("login", self.key)
        self.deps = self.app.strategy.subaccounts
        self.pool = self.deps.workers
        self.enterContext(patch.object(self.app.gateway, "probe_channel", autospec=True))
        self.app.strategy.sdk.parent.mkdir(parents=True)
        self.app.strategy.sdk.touch()
        c = self.deps._coordinator()
        for channel in self.cfg:
            alias = channel + "_desk"
            c.register_entity_account(alias, environment=channel, currency="USD", verified_capital="100000")
            risk = RiskProfile(
                risk_profile_id=channel, version=1, max_order_notional="5000",
                max_gross_exposure="10000", max_daily_buy_notional="10000",
                max_symbol_notional="6000", max_daily_orders=20, max_daily_loss="1000",
                max_drawdown_bps="900", max_quote_age_ns=5_000_000_000, max_signal_age_ns=60_000_000_000,
            )
            c.register_sub_account(alias, "alpha", allocated_capital="10000", strategy_id="pair",
                                   strategy_version="1", strategy_digest="c" * 64)
            c.bind_entity_risk_profile(alias, risk)
            c.bind_subaccount_risk_profile(alias, "alpha", risk)
            c.record_preflight_check(alias, passed=True, preflight_digest="a" * 64)
        self.app.strategy.resume()

    def call(self, action, **args):
        result = self.app.dispatch(action, args, self.app.config.revision(), self.session)
        state = result["status"]["channels"]
        for item in self.cfg.values():
            for name in ("account", "username", "password"):
                self.assertNotIn(item[name], json.dumps(result))
        return state

    def routes(self, channel, **overrides):
        value = dict(operation="save", account_id=channel + "_desk", non_display_execution=True,
                     contracts='{"ALT.XNAS":37,"MORE.XNYS":38}')
        value.update(overrides)
        return self.call("ibkr-channel", channel=channel, key=self.key, routes=value)

    def probe(self, channel):
        self.routes(channel)
        self.call("probe-channel", channel=channel, target=channel + "_desk")

    def arm(self, channel):
        return self.call("arm-channel-orders", channel=channel, key=self.key,
                         account=self.cfg[channel]["account"], confirm=channel.upper(),
                         target=channel + "_desk")

    def test_only_one_reader_per_channel_and_no_execution_on_reboot_or_rollback(self):
        started = self.pool.children.copy()
        self.app.monitor()
        self.assertEqual(self.pool.children, started)
        self.assertEqual(set(started), set(self.cfg))
        for channel in self.cfg:
            self.probe(channel)
            state = self.arm(channel)
            self.assertEqual(state[channel]["worker"]["mode"], "execute")
            self.assertFalse(state[channel]["entities"][0]["enabled"])
            self.assertIsNotNone(started[channel].poll())
        with self.assertRaisesRegex(Refused, "ib_retired"):
            self.call("probe", mode="live", account="", confirm="")
        with self.assertRaisesRegex(Refused, "busy"):
            self.call("reconcile", mode="live", account="", confirm="RECONCILE")
        state = self.call("stop-channel-orders", channel="paper")
        self.assertFalse(state["paper"]["armed"])
        self.assertTrue((self.root / "paper.closed").exists())
        self.assertTrue(state["live"]["armed"])
        self.assertEqual(state["paper"]["worker"]["mode"], "watch")
        self.app.strategy.resume()
        for ch in self.call("status").values():
            self.assertFalse(ch["armed"])
            self.assertNotIn("liveGrant", ch)
            self.assertEqual(ch["worker"]["mode"], "watch")
        self.module.unlink()
        self.app.strategy.resume()
        self.assertFalse(self.pool.children)
        self.assertEqual(self.call("status")["live"]["worker"]["reason"], "worker_version")
        with self.assertRaisesRegex(Refused, "worker_version"):
            self.call("probe-channel", channel="live", target="live_desk")
        self.module.touch()
        self.app.strategy.resume()
        self.assertEqual(self.call("status")["live"]["worker"]["mode"], "watch")

    def test_restart_cannot_use_dispatcher_state_as_the_account_lab(self):
        self.app.strategy.stop(shutdown=True)
        reserved = private_dir(self.root / "data/research-dispatcher")
        self.runtime.write_text(self.runtime.read_text().replace(str(self.lab), str(reserved)))
        restarted = Console(self.root, self.release)
        self.addCleanup(restarted.strategy.stop, shutdown=True)
        restarted.strategy.resume()
        workers = restarted.strategy.subaccounts.workers
        self.assertFalse(workers.children)
        self.assertTrue(all(workers.status(ch)["reason"] == "lab" for ch in self.cfg))
        self.assertFalse(list(reserved.iterdir()))

    def test_replaced_route_invalidates_probe_and_revoke_only_stops_bound_channel(self):
        self.probe("paper")
        path = self.pool.routes["paper"]
        self.assertEqual(path.stat().st_mode & 0o777, 0o600)
        self.assertEqual(path.parent.stat().st_mode & 0o777, 0o700)
        revision = self.app.config.revision()
        write(path, path.read_bytes())
        self.assertNotEqual(self.app.config.revision(), revision)
        with self.assertRaisesRegex(Refused, "probe"):
            self.arm("paper")
        for ch in self.cfg:
            self.probe(ch)
            self.arm(ch)
        old = self.pool.children["live"]
        state = self.call("ibkr-channel", channel="paper", key=self.key, routes={"operation":"remove"})
        self.assertFalse(path.exists())
        self.assertFalse(state["paper"]["armed"])
        self.assertIs(old, self.pool.children["live"])
        self.assertTrue(state["live"]["armed"])
        write(self.quote, self.quote.read_bytes())
        self.app.monitor()
        self.assertIsNotNone(old.poll())
        self.assertNotIn("liveGrant", self.call("status")["live"])

    def test_same_version_switch_back_still_invalidates_the_original_probe(self):
        coord = self.deps._coordinator()

        def switch(digest):
            coord.begin_strategy_switch(
                "live_desk", "alpha", new_strategy_id="pair", new_strategy_version="1",
                new_strategy_digest=digest, operator="host_test",
            )
            coord.complete_strategy_switch(
                "live_desk", "alpha", handoff_mode="retain_legacy", operator="host_test",
            )

        self.probe("live")
        first = self.call("status")["live"]["entities"][0]["children"][0]
        self.assertEqual((first["digest"], first["bindingRevision"]), ("c" * 64, 1))
        switch("d" * 64)
        switch("c" * 64)
        with self.assertRaisesRegex(Refused, "probe"):
            self.arm("live")
        row = self.call("status")["live"]
        child = row["entities"][0]["children"][0]
        self.assertEqual((child["digest"], child["bindingRevision"]), ("c" * 64, 3))
        self.assertFalse(row["probed"] or row["armed"])
        self.probe("live")
        self.arm("live")
        switch("e" * 64)
        row = self.call("status")["live"]
        self.assertNotIn("liveGrant", row)
        self.assertFalse(row["armed"])
        self.assertEqual(row["worker"]["mode"], "watch")

    def test_bad_handshake_or_dead_child_cannot_rearm(self):
        self.probe("live")
        (self.root / "deny").touch()
        with self.assertRaisesRegex(Refused,"worker_start"):
            self.arm("live")
        state = self.call("status")["live"]
        self.assertFalse(state["armed"])
        self.assertNotIn("liveGrant",state)
        self.assertFalse(state["probed"])
        (self.root / "deny").unlink()
        self.probe("live")
        self.arm("live")
        child = self.pool.children["live"]
        child.kill()
        child.wait(timeout=5)
        self.app.monitor()
        for _ in range(2):
            state = self.call("status")["live"]
            self.assertNotIn("liveGrant",state)
            self.assertEqual(state["worker"]["mode"],"watch")
            self.assertEqual(state["worker"]["reason"],"worker_exit")
        with self.assertRaisesRegex(Refused, "probe"):
            self.arm("live")

    def test_routes_require_reauthentication_unique_contracts_and_private_grant(self):
        from host_holder import invoke
        args = dict(channel="live", routes=dict(
            operation="save", account_id="live_desk", contracts='{"OTHER.XNYS":7}',
            non_display_execution=True))
        with self.assertRaisesRegex(Refused, "auth"):
            self.call("ibkr-channel", **args)
        req = dict(action="ibkr-channel", args=args, binding="d"*64,
                   revision=self.app.config.revision(), confirmation=None)
        with self.assertRaisesRegex(Refused, "auth"):
            invoke(self.app, req)
        for bad in ('{}','{"OTHER.XNYS":true}','{"OTHER.XNYS":0}',
                    '{"BAD":3}', '{"OTHER.XNYS":4,"OTHER.XNYS":5}',
                    '{"OTHER.XNYS":5,"XYZ.XNAS":5}', '{"OTHER.XNYS":3.5}'):
            with self.subTest(bad=bad), self.assertRaisesRegex(Refused, "route"):
                self.routes("live",contracts=bad)
        with self.assertRaisesRegex(Refused, "target"):
            self.routes("live",account_id="paper_desk")
        with self.assertRaisesRegex(Refused, "route"):
            self.routes("live",non_display_execution=False)
        with self.assertRaises(Refused):
            self.routes("live",directory="unapproved")
        self.quote.chmod(0o644)
        with self.assertRaisesRegex(Refused, "quote_grant"):
            self.routes("live")
        self.assertFalse(self.pool.routes["live"].exists())
        self.quote.chmod(0o600)
        state = invoke(self.app,dict(req,confirmation=self.key,revision=self.app.config.revision()))["status"]
        self.assertEqual(state["channels"]["live"]["worker"]["route"]["contracts"],{"OTHER.XNYS":7})
        self.assertNotIn(str(self.lab),json.dumps(state))

    def test_key_rotation_and_release_changes_revoke_both_without_resuming(self):
        for ch in self.cfg:
            self.probe(ch)
            self.arm(ch)
        self.assertEqual(self.pool.executing, set(self.cfg))
        with self.assertRaisesRegex(Refused, "busy"):
            self.call("restore", name="unused", password="unused", ticket="unused")
        children = tuple(self.pool.children.values())
        current = self.root / "current"
        current.unlink()
        self.app.monitor()
        self.assertTrue(all(child.poll() is not None for child in children))
        self.assertFalse(self.pool.children)
        self.assertFalse(any(self.deps.armed_channels.values()))
        current.symlink_to(self.release)
        self.app.monitor()
        self.assertTrue(all(self.pool.status(ch)["mode"] == "watch" for ch in self.cfg))
        for ch in self.cfg:
            self.probe(ch)
            self.arm(ch)
        tty = StringIO()
        tty.isatty = lambda: True
        initialize(self.root / "secrets", "rotate", tty)
        self.app.monitor()
        self.assertFalse(self.app.sessions)
        self.assertFalse(self.pool.children)
        self.assertFalse(any(self.deps.armed_channels.values()))
        self.assertIsNone(self.deps.grant)
        self.app.monitor()
        self.assertFalse(self.pool.children)

    def test_credential_change_and_live_timeout_never_change_other_channel(self):
        for channel in self.cfg:
            self.probe(channel)
            self.arm(channel)
        paper = self.pool.children["paper"]
        with patch("host_subaccounts.time.monotonic", return_value=time.monotonic()+3601):
            self.app.monitor()
        self.assertTrue(self.deps.armed_channels["paper"])
        self.assertIs(paper,self.pool.children["paper"])
        self.assertFalse(self.deps.armed_channels["live"])
        self.assertTrue((self.root / "live.closed").exists())
        path = self.root / "secrets" / CHANNEL_SECRETS["paper"]
        write(path,path.read_bytes())
        self.app.monitor()
        self.assertIsNotNone(paper.poll())
        self.assertFalse(self.pool.executing)
        self.assertFalse(any(self.deps.armed_channels.values()))


requires_enrollment = unittest.skipUnless(
    hasattr(SubAccountCoordinator, "onboard_ibkr"), "pinned Finance predates managed IBKR accounts",
)


class ProductionChannels(unittest.TestCase):
    """Browser holder RPC through the real monitor, ledger and hot-reloaded manifest."""

    def setUp(self):
        from production_test import Production
        from unittest.mock import Mock

        Production.setUp(self)
        self.addCleanup(self.app.stop_services, shutdown=True)
        self.subs = self.app.strategy.subaccounts
        self.app.strategy.resume()
        self.flow = self.app.onboarding
        self.gateway = self.app.gateway
        self.phase = dict(paper="stopped", live="stopped")
        self.accounts = dict(paper="DU11023", live="U11023")
        self.logins = []

        def login(ch, retry=False):
            self.logins.append(ch)
            slot = self.gateway.channels[ch]
            slot.update(version=self.gateway.channel_credentials(ch).secret_version,
                        started_ns=time.time_ns())
            self.phase[ch] = "waiting_for_2fa" if ch == "live" else "ready"

        self.gateway.available = lambda: True
        self.gateway.login_channel = login
        self.gateway.channel_state = self.phase.get
        self.gateway.stop_channel = lambda ch: self.phase.update({ch: "stopped"})
        self.gateway.probe_channel = Mock()
        self.flow.verify = Mock(side_effect=self.evidence)
        self.app.strategy.sdk.parent.mkdir(parents=True)
        self.app.strategy.sdk.touch()

    def call(self, action, **args):
        from host_holder import invoke
        result = invoke(self.app, dict(
            binding="f" * 64, action=action, args=args, revision=self.cfg.revision(),
            confirmation=self.key if action in ("ibkr-channel", "remove-credential") else None,
        ))["status"]
        for value in (*self.accounts.values(), "synthetic-only", "login-paper", "login-live"):
            self.assertNotIn(value, json.dumps(result))
        return result

    def save(self, ch):
        return self.call("ibkr-channel", channel=ch, value=dict(
            account=self.accounts[ch], mode=ch, username="login-"+ch, password="synthetic-only",
        ))

    def evidence(self, ch, account):
        from fertile_finance.domain.accounting import token
        return dict(
            mode=ch, subject=token("ibkr", account), at_ms=time.time_ns() // 1_000_000,
            read_only=True, currency="USD", account_type="cash" if ch=="paper" else None,
            verified_capital="100.25" if ch=="paper" else None,
        )

    def tick(self):
        self.app.monitor()
        for _, pending in self.flow.pending.values():
            pending.result(timeout=5)
        self.app.monitor()
        return self.call("status")["channels"]

    def test_prior_release_does_not_enroll_or_arm_without_managed_poller(self):
        # The normal CI lock exercises the real old SDK. Also cover a missing SDK after a bump.
        if hasattr(SubAccountCoordinator, "onboard_ibkr"):
            self.app = Console(self.root, self.root / "legacy")
            self.addCleanup(self.app.stop_services, shutdown=True)
        flow = self.app.onboarding
        subs = self.app.strategy.subaccounts
        self.assertFalse(flow.enabled or subs.simulated)
        with patch.object(self.app.gateway, "login_channel") as login, \
                patch.object(self.app.strategy, "sdk_install") as install:
            for ch in self.accounts:
                state = self.save(ch)["channels"][ch]
                self.assertEqual(state["onboarding"]["state"], "disabled")
                self.assertFalse(state["armed"] or state["probed"] or flow.marker(ch).exists())
                with self.assertRaisesRegex(Refused, "production"):
                    self.call("ibkr-channel", channel=ch, market=True)
                for action in ("login-channel-gateway", "probe-channel"):
                    with self.assertRaisesRegex(Refused, "accounts_disabled"):
                        self.call(action, channel=ch)
            self.app.monitor()
            login.assert_not_called()
            install.assert_not_called()
        self.assertFalse(flow.pending or subs.permits or subs.workers.executing)
        self.assertFalse(subs.path.exists() or flow.manifest.exists())

    @requires_enrollment
    def test_empty_ledger_two_channels_2fa_and_no_implicit_grant(self):
        from fertile_finance.runtime.accounts.managed import selections

        self.assertFalse(self.subs.path.exists())
        for ch in self.accounts:
            result = self.save(ch)
            self.assertEqual(result["channels"][ch]["onboarding"]["state"], "saved")
        self.app.monitor()
        states = self.tick()
        self.assertEqual(sorted(self.logins), ["live", "paper"])
        self.assertEqual(states["live"]["onboarding"]["state"], "waiting_for_2fa")
        self.assertEqual(states["paper"]["onboarding"]["state"], "ready")
        self.assertFalse(states["live"]["entities"])
        self.phase["live"] = "ready"
        states = self.tick()
        self.assertEqual(states["live"]["onboarding"]["state"], "reconciliation_required")
        self.assertEqual(self.subs.path, default_subaccounts_db_path(self.root / "data"))
        self.assertFalse((self.root / "data/replay/private-subaccounts").exists())
        self.assertEqual(self.flow.manifest.stat().st_mode & 0o777, 0o600)
        _, plans, failed = selections(self.root / "data", [])
        self.assertFalse(failed)
        self.assertEqual({p.mode: p.ibkr_account for p in plans}, self.accounts)
        self.assertEqual({p.kind for p in plans}, {"cash", "unknown"})
        for ch, state in states.items():
            self.assertFalse(state["armed"] or state["probed"] or state["simulated"])
            self.assertEqual(state["entities"], [dict(
                id=state["onboarding"]["alias"], enabled=False, children=[],
            )])
        for ch in self.accounts:
            self.assertEqual(self.call("ibkr-channel", channel=ch, market=True)["marketChannel"], ch)
            self.tick()
            self.call("probe-channel", channel=ch)
            self.assertEqual(self.tick()[ch]["onboarding"], states[ch]["onboarding"])
        self.assertEqual(len(self.logins), 2)
        self.assertFalse(self.cfg.ib.exists())
        self.cfg.save({"theta": "test-secret"})
        self.assertEqual(self.cfg.export(), {"theta": "test-secret"})
        self.assertFalse(self.subs.grant or self.subs.permits or self.subs.workers.executing)

    @requires_enrollment
    def test_stop_during_verification_then_rotate_and_remove_independently(self):
        self.save("paper")
        self.app.monitor()
        self.app.monitor()
        self.assertIn("paper", self.flow.pending)
        self.call("stop-channel-gateway", channel="paper")
        self.tick()
        self.assertFalse(self.subs.path.exists())
        self.assertEqual(self.logins, ["paper"])
        self.save("paper")
        self.app.monitor()
        first = self.tick()["paper"]["onboarding"]["alias"]
        self.call("stop-channel-gateway", channel="paper")
        self.assertFalse(self.flow.manifest.exists())
        self.accounts["paper"] = "DU90012"
        self.save("paper")
        self.app.monitor()
        second = self.tick()["paper"]["onboarding"]["alias"]
        self.assertTrue(first and second and first != second)
        self.call("stop-channel-gateway", channel="paper")
        self.call("remove-credential", source="paper")
        self.assertFalse(self.flow.manifest.exists())
        self.assertEqual(len(self.tick()["paper"]["entities"]), 2)
        self.assertNotIn("paper", load_dual_channels(self.root))

    @requires_enrollment
    def test_rejected_evidence_never_registers_or_leaks_a_permit(self):
        for changes in (dict(mode="live"), dict(read_only=False), dict(at_ms=1),
                        dict(currency=None), dict(subject="0"*32)):
            with self.subTest(changes=changes):
                self.flow.verify.side_effect = None
                self.flow.verify.return_value = {**self.evidence("paper", self.accounts["paper"]), **changes}
                self.save("paper")
                self.app.monitor()
                self.assertEqual(self.tick()["paper"]["onboarding"]["state"], "retry")
                self.call("stop-channel-gateway", channel="paper")
                self.assertFalse(self.subs.path.exists() or self.flow.manifest.exists())
                self.assertFalse(self.subs.permits)

    def test_plain_replay_and_explicit_disable_do_not_install_or_login(self):
        for settings, expected in (("", "replay"), ("FERTILE_ENABLE_ACCOUNTS=0\n", "disabled")):
            runtime = self.root / "config/runtime.env"
            runtime.write_text("FERTILE_MARKET_SOURCE=" + ("ib" if settings else "replay") + "\n" + settings)
            (self.secrets / "production.enabled").unlink(missing_ok=True)
            app = Console(self.root, REPO)
            self.addCleanup(app.stop_services, shutdown=True)
            session = app.authenticate("login", self.key)
            app.dispatch("ibkr-channel", dict(channel="paper", value=dict(
                account="DU100", mode="paper", username="offline", password="synthetic",
            )), app.config.revision(), session)
            with patch.object(app.gateway, "login_channel") as login:
                app.monitor()
                self.assertEqual(app.status()["channels"]["paper"]["onboarding"]["state"], expected)
                login.assert_not_called()
                self.assertFalse(app.onboarding.manifest.exists())


if __name__ == "__main__":
    unittest.main(verbosity=2)
