"""Offline host controls against the same SQLite contract consumed by finance-api."""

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
sys.path[:0] = [str(REPO / "scripts"), str(REPO / "finance/python")]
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
            symbol="AAPL",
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
            cycle = worker.coordinate_cycle(
                account,
                [SubAccountTargetIntent("child", "AAPL", 5, now)],
                {"AAPL": quote},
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
    (folder/"state.json").write_text(json.dumps({"state":"ready"}))
    (folder/"state.json").chmod(0o600)
time.sleep(120)
""")
        gateway.bin.chmod(0o700)
        self.addCleanup(gateway.stop)
        self.invoke("login-channel-gateway", channel="live")
        self.invoke("probe-channel", channel="live")
        self.assertTrue((gateway.channel_dir("live") / "checked").exists())
        self.assertFalse(self.arm("live")["simulated"])
        write(gateway.channel_dir("live") / "state.json", b'{"state":"startup"}')
        gateway.poll()
        self.assertFalse(self.app.status()["channels"]["live"]["armed"])


if __name__ == "__main__":
    unittest.main(verbosity=2)
