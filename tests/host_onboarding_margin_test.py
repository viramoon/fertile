"""Offline synthetic tests for IBKR Margin/Cash broker valuation onboarding."""

from decimal import Decimal
import json
from pathlib import Path
import sqlite3
import sys
from tempfile import TemporaryDirectory
import time
from types import SimpleNamespace
import unittest

REPO = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO / "scripts"))

from host_config import Refused, private_dir, write  # noqa: E402
from host_onboarding import Onboarding, subject  # noqa: E402


PAPER_ACCOUNT = "paper-synth-alpha"
LIVE_ACCOUNT = "live-synth-beta"


def _now_ms() -> int:
    return time.time_ns() // 1_000_000


def _facts(mode: str, account: str, **overrides):
    base = {
        "mode": mode,
        "subject": subject(account),
        "at_ms": _now_ms(),
        "currency": "USD",
        "account_type": "margin",
        "equity": "142850.37",
        "cash": "-38419.63",
        "available": "64120.50",
        "settled_cash": "-38419.63",
        "excess_liquidity": "59800.25",
        "unrealized_pnl": "11250.00",
        "position_count": 2,
        "open_order_count": 0,
        "read_only": True,
        "verified_capital": None,
        "unverified_reason": "account_type_not_cash",
    }
    base.update(overrides)
    return base


class _LegacyFiveArgCoordinator:
    """Matches the pinned Finance 5-argument onboard_ibkr signature."""

    def __init__(self) -> None:
        self.calls: list[dict] = []

    def onboard_ibkr(
        self,
        *,
        environment: str,
        subject: str,
        currency: str,
        verified_capital,
        evidence_digest: str,
    ):
        self.calls.append(
            dict(
                environment=environment,
                subject=subject,
                currency=currency,
                verified_capital=verified_capital,
                evidence_digest=evidence_digest,
            )
        )
        alias = f"ibkr_{environment[0]}_{subject[:12]}"
        return alias, verified_capital is not None


class _ValuationCoordinator:
    """Matches the extended finance#457 onboard_ibkr signature and state invariants."""

    def __init__(self) -> None:
        self.calls: list[dict] = []
        self.entities: dict[str, dict] = {}
        self.subjects: dict[str, str] = {}

    def onboard_ibkr(
        self,
        *,
        environment: str,
        subject: str,
        currency: str,
        verified_capital,
        evidence_digest: str,
        account_type=None,
        base_currency=None,
        net_liquidation=None,
        cash_balance=None,
        settled_cash=None,
        available_funds=None,
        excess_liquidity=None,
        unrealized_pnl=None,
        position_count=None,
        open_order_count=None,
        as_of_ms=None,
        max_age_ms: int = 360_000,
        unverified_reason=None,
        now_ns=None,
    ):
        call = dict(
            environment=environment,
            subject=subject,
            currency=currency,
            verified_capital=verified_capital,
            evidence_digest=evidence_digest,
            account_type=account_type,
            base_currency=base_currency,
            net_liquidation=net_liquidation,
            cash_balance=cash_balance,
            settled_cash=settled_cash,
            available_funds=available_funds,
            excess_liquidity=excess_liquidity,
            unrealized_pnl=unrealized_pnl,
            position_count=position_count,
            open_order_count=open_order_count,
            as_of_ms=as_of_ms,
            max_age_ms=max_age_ms,
            unverified_reason=unverified_reason,
            now_ns=now_ns,
        )
        self.calls.append(call)
        alias = self.subjects.get(subject)
        if alias is None:
            alias = f"ibkr_{environment[0]}_{subject[:12]}"
            self.subjects[subject] = alias
            cap = Decimal("0") if verified_capital is None else Decimal(str(verified_capital))
            self.entities[alias] = {
                "environment": environment,
                "currency": currency,
                "verified_capital": cap,
                "allocations": {},
                "execution_enabled": False,
                "snapshot": None,
            }
        ent = self.entities[alias]
        assert (ent["environment"], ent["currency"]) == (environment, currency)
        ent["snapshot"] = {
            "account_type": account_type,
            "base_currency": base_currency,
            "net_liquidation": net_liquidation,
            "cash_balance": cash_balance,
            "settled_cash": settled_cash,
            "available_funds": available_funds,
            "excess_liquidity": excess_liquidity,
            "unrealized_pnl": unrealized_pnl,
            "position_count": position_count,
            "open_order_count": open_order_count,
            "as_of_ms": as_of_ms,
            "unverified_reason": unverified_reason,
        }
        ready = ent["verified_capital"] > Decimal("0")
        return alias, ready


def _make_onboarding(root: Path, coordinator):
    data = private_dir(root / "data")
    secrets_dir = private_dir(root / "secrets")
    sub = SimpleNamespace(
        managed=True,
        simulated=False,
        data=data,
        path=data / "private-subaccounts/subaccounts.sqlite3",
        coordinator=coordinator,
        armed_channels={"paper": False, "live": False},
        permits={},
        grant=None,
        _coordinator=lambda: coordinator,
        ledger_path=lambda _ch: data / "private-subaccounts/subaccounts.sqlite3",
    )
    strategy = SimpleNamespace(
        subaccounts=sub,
        config=SimpleNamespace(directory=secrets_dir),
        sdk=root / "sdk/python",
        release=REPO,
        env={},
        sdk_install=lambda: None,
    )
    gateway = SimpleNamespace(
        available=lambda: True,
        channels={},
        channel_credentials=lambda _ch: None,
        channel_state=lambda _ch: "ready",
        probe_channel=lambda _ch: None,
        login_channel=lambda _ch: None,
    )
    app = SimpleNamespace(strategy=strategy, gateway=gateway)
    return Onboarding(app), sub


class HostOnboardingMarginValuationTests(unittest.TestCase):
    def setUp(self):
        self.tmp = TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name).resolve()

    def _cfg(self, account: str):
        return SimpleNamespace(allowed_account=account, secret_version=(1, 1, 1))

    def test_margin_positive_nlv_negative_cash_forwards_exact_valuation(self):
        coord = _ValuationCoordinator()
        flow, sub = _make_onboarding(self.root, coord)
        self.addCleanup(flow.close)

        facts = _facts("live", LIVE_ACCOUNT)
        flow.register("live", self._cfg(LIVE_ACCOUNT), facts)

        self.assertEqual(len(coord.calls), 1)
        call = coord.calls[0]
        self.assertEqual(call["environment"], "live")
        self.assertEqual(call["subject"], subject(LIVE_ACCOUNT))
        self.assertEqual(call["currency"], "USD")
        self.assertEqual(call["base_currency"], "USD")
        self.assertIsNone(call["verified_capital"])
        self.assertEqual(call["account_type"], "margin")
        self.assertEqual(call["net_liquidation"], "142850.37")
        self.assertEqual(call["cash_balance"], "-38419.63")
        self.assertEqual(call["settled_cash"], "-38419.63")
        self.assertEqual(call["available_funds"], "64120.50")
        self.assertEqual(call["excess_liquidity"], "59800.25")
        self.assertEqual(call["unrealized_pnl"], "11250.00")
        self.assertEqual(call["position_count"], 2)
        self.assertEqual(call["open_order_count"], 0)
        self.assertEqual(call["as_of_ms"], facts["at_ms"])
        self.assertEqual(call["unverified_reason"], "account_type_not_cash")
        for value in call.values():
            self.assertNotIsInstance(value, float)

        state, alias = flow.states["live"]
        self.assertEqual(state, "reconciliation_required")
        self.assertTrue(alias.startswith("ibkr_l_"))
        self.assertFalse(sub.armed_channels["live"])
        self.assertFalse(sub.permits)
        self.assertIsNone(sub.grant)
        manifest = json.loads(flow.manifest.read_text(encoding="utf-8"))
        self.assertEqual(
            manifest["live"],
            dict(id=alias, account=LIVE_ACCOUNT, currency="USD", type="margin"),
        )

    def test_negative_net_liquidation_preserved_without_zero_clamping(self):
        coord = _ValuationCoordinator()
        flow, _ = _make_onboarding(self.root, coord)
        self.addCleanup(flow.close)

        facts = _facts(
            "paper",
            PAPER_ACCOUNT,
            equity="-9412.88",
            cash="-52100.04",
            settled_cash="-52100.04",
            available="-12300.00",
            excess_liquidity="-15000.50",
            unrealized_pnl="-18900.12",
            position_count=1,
        )
        flow.register("paper", self._cfg(PAPER_ACCOUNT), facts)

        call = coord.calls[0]
        self.assertEqual(call["net_liquidation"], "-9412.88")
        self.assertEqual(call["cash_balance"], "-52100.04")
        self.assertEqual(call["settled_cash"], "-52100.04")
        self.assertEqual(call["available_funds"], "-12300.00")
        self.assertEqual(call["excess_liquidity"], "-15000.50")
        self.assertEqual(call["unrealized_pnl"], "-18900.12")
        self.assertEqual(flow.states["paper"][0], "reconciliation_required")

    def test_true_zero_cash_account_preserves_zero_values(self):
        coord = _ValuationCoordinator()
        flow, _ = _make_onboarding(self.root, coord)
        self.addCleanup(flow.close)

        facts = _facts(
            "paper",
            PAPER_ACCOUNT,
            account_type="cash",
            equity="0",
            cash="0",
            settled_cash="0",
            available="0",
            excess_liquidity="0",
            unrealized_pnl="0",
            position_count=0,
            open_order_count=0,
            verified_capital=None,
            unverified_reason="zero_cash_balance",
        )
        flow.register("paper", self._cfg(PAPER_ACCOUNT), facts)

        call = coord.calls[0]
        self.assertEqual(call["account_type"], "cash")
        self.assertEqual(call["net_liquidation"], "0")
        self.assertEqual(call["cash_balance"], "0")
        self.assertEqual(call["settled_cash"], "0")
        self.assertEqual(call["available_funds"], "0")
        self.assertEqual(call["excess_liquidity"], "0")
        self.assertEqual(call["unrealized_pnl"], "0")
        self.assertEqual(call["position_count"], 0)
        self.assertEqual(call["open_order_count"], 0)
        self.assertIsNone(call["verified_capital"])
        self.assertEqual(call["unverified_reason"], "zero_cash_balance")
        self.assertEqual(flow.states["paper"][0], "reconciliation_required")

    def test_cash_eligible_onboarding_becomes_ready_with_exact_decimal(self):
        coord = _ValuationCoordinator()
        flow, sub = _make_onboarding(self.root, coord)
        self.addCleanup(flow.close)

        facts = _facts(
            "paper",
            PAPER_ACCOUNT,
            account_type="cash",
            equity=Decimal("25000.50"),
            cash=Decimal("25000.50"),
            settled_cash=Decimal("25000.50"),
            available=Decimal("25000.50"),
            excess_liquidity=Decimal("25000.50"),
            unrealized_pnl=Decimal("0"),
            position_count=0,
            open_order_count=0,
            verified_capital=Decimal("25000.50"),
            unverified_reason=None,
        )
        flow.register("paper", self._cfg(PAPER_ACCOUNT), facts)

        call = coord.calls[0]
        self.assertEqual(call["verified_capital"], Decimal("25000.50"))
        self.assertEqual(call["net_liquidation"], Decimal("25000.50"))
        self.assertIsNone(call["unverified_reason"])
        self.assertEqual(flow.states["paper"][0], "ready")
        self.assertFalse(sub.armed_channels["paper"])
        manifest = json.loads(flow.manifest.read_text(encoding="utf-8"))
        self.assertEqual(manifest["paper"]["type"], "cash")
        self.assertEqual(manifest["paper"]["currency"], "USD")

    def test_snapshot_incomplete_missing_currency_records_placeholder_without_fake_manifest(self):
        coord = _ValuationCoordinator()
        flow, _ = _make_onboarding(self.root, coord)
        self.addCleanup(flow.close)

        facts = _facts(
            "live",
            LIVE_ACCOUNT,
            currency=None,
            account_type="margin",
            equity=None,
            cash=None,
            settled_cash=None,
            available=None,
            excess_liquidity=None,
            unrealized_pnl=None,
            position_count=0,
            open_order_count=0,
            verified_capital=None,
            unverified_reason="snapshot_incomplete",
        )
        flow.register("live", self._cfg(LIVE_ACCOUNT), facts)

        call = coord.calls[0]
        self.assertEqual(call["currency"], "USD")
        self.assertIsNone(call["base_currency"])
        self.assertIsNone(call["net_liquidation"])
        self.assertEqual(call["unverified_reason"], "snapshot_incomplete")
        self.assertEqual(flow.states["live"][0], "reconciliation_required")
        # Never publish a guessed currency to channels.json when base_currency is absent.
        self.assertFalse(flow.manifest.exists())

    def test_snapshot_incomplete_missing_currency_reuses_existing_non_usd_binding(self):
        coord = _ValuationCoordinator()
        flow, sub = _make_onboarding(self.root, coord)
        self.addCleanup(flow.close)

        # Pre-seed an existing EUR binding in SQLite and matching channels.json entry.
        private_dir(sub.path.parent)
        alias = f"ibkr_l_{subject(LIVE_ACCOUNT)[:12]}"
        with sqlite3.connect(sub.path) as db:
            db.execute(
                "CREATE TABLE entity_accounts (account_id TEXT PRIMARY KEY, environment TEXT, currency TEXT)"
            )
            db.execute(
                "CREATE TABLE ibkr_entity_bindings (subject TEXT PRIMARY KEY, account_id TEXT)"
            )
            db.execute(
                "INSERT INTO entity_accounts VALUES (?, ?, ?)",
                (alias, "live", "EUR"),
            )
            db.execute(
                "INSERT INTO ibkr_entity_bindings VALUES (?, ?)",
                (subject(LIVE_ACCOUNT), alias),
            )
        coord.subjects[subject(LIVE_ACCOUNT)] = alias
        coord.entities[alias] = {
            "environment": "live",
            "currency": "EUR",
            "verified_capital": Decimal("0"),
            "allocations": {},
            "execution_enabled": False,
            "snapshot": None,
        }
        private_dir(flow.manifest.parent)
        write(
            flow.manifest,
            json.dumps(
                {"live": dict(id=alias, account=LIVE_ACCOUNT, currency="EUR", type="margin")}
            ).encode(),
        )

        facts = _facts(
            "live",
            LIVE_ACCOUNT,
            currency=None,
            equity=None,
            cash=None,
            settled_cash=None,
            available=None,
            excess_liquidity=None,
            unrealized_pnl=None,
            verified_capital=None,
            unverified_reason="snapshot_incomplete",
        )
        flow.register("live", self._cfg(LIVE_ACCOUNT), facts)

        call = coord.calls[0]
        self.assertEqual(call["currency"], "EUR")
        self.assertIsNone(call["base_currency"])
        self.assertEqual(call["unverified_reason"], "snapshot_incomplete")
        # Same bound account keeps its previously verified EUR channels.json entry.
        manifest = json.loads(flow.manifest.read_text(encoding="utf-8"))
        self.assertEqual(manifest["live"]["currency"], "EUR")

    def test_snapshot_incomplete_missing_currency_prunes_mismatched_manifest_entry(self):
        coord = _ValuationCoordinator()
        flow, _ = _make_onboarding(self.root, coord)
        self.addCleanup(flow.close)

        private_dir(flow.manifest.parent)
        write(
            flow.manifest,
            json.dumps(
                {
                    "live": dict(
                        id="ibkr_l_previous0000",
                        account="live-previous-acct",
                        currency="USD",
                        type="margin",
                    )
                }
            ).encode(),
        )
        facts = _facts(
            "live",
            LIVE_ACCOUNT,
            currency=None,
            equity=None,
            cash=None,
            settled_cash=None,
            available=None,
            excess_liquidity=None,
            unrealized_pnl=None,
            verified_capital=None,
            unverified_reason="snapshot_incomplete",
        )
        flow.register("live", self._cfg(LIVE_ACCOUNT), facts)
        self.assertFalse(flow.manifest.exists())

    def test_snapshot_incomplete_with_known_currency_forwards_missing_fields(self):
        coord = _ValuationCoordinator()
        flow, _ = _make_onboarding(self.root, coord)
        self.addCleanup(flow.close)

        facts = _facts(
            "live",
            LIVE_ACCOUNT,
            currency="USD",
            account_type=None,
            equity="12000.00",
            cash=None,
            settled_cash=None,
            available=None,
            excess_liquidity=None,
            unrealized_pnl=None,
            verified_capital=None,
            unverified_reason="snapshot_incomplete",
        )
        flow.register("live", self._cfg(LIVE_ACCOUNT), facts)

        call = coord.calls[0]
        self.assertEqual(call["currency"], "USD")
        self.assertEqual(call["base_currency"], "USD")
        self.assertIsNone(call["account_type"])
        self.assertEqual(call["net_liquidation"], "12000.00")
        self.assertIsNone(call["cash_balance"])
        self.assertEqual(call["unverified_reason"], "snapshot_incomplete")
        manifest = json.loads(flow.manifest.read_text(encoding="utf-8"))
        self.assertEqual(manifest["live"]["type"], "unknown")

    def test_invalid_probe_inputs_and_float_money_rejected_before_coordinator(self):
        coord = _ValuationCoordinator()
        flow, _ = _make_onboarding(self.root, coord)
        self.addCleanup(flow.close)

        bad_cases = [
            # Missing currency without snapshot_incomplete reason
            dict(currency=None, verified_capital=None, unverified_reason=None),
            # Missing currency with verified_capital present
            dict(currency=None, verified_capital="100.25", unverified_reason="snapshot_incomplete"),
            # Float money fields must never pass through
            dict(equity=142850.37),
            dict(cash=-10.5),
            dict(available=100.0),
            dict(excess_liquidity=50.25),
            dict(unrealized_pnl=0.0),
            # Non-finite Decimal
            dict(equity=Decimal("NaN")),
            # Bool or negative count
            dict(position_count=True),
            dict(open_order_count=-1),
            # Invalid currency format
            dict(currency="us"),
            # Empty unverified_reason string
            dict(unverified_reason=""),
        ]
        for overrides in bad_cases:
            with self.subTest(overrides=overrides):
                with self.assertRaisesRegex(Refused, "probe"):
                    flow.register(
                        "live",
                        self._cfg(LIVE_ACCOUNT),
                        _facts("live", LIVE_ACCOUNT, **overrides),
                    )
        self.assertEqual(coord.calls, [])
        self.assertFalse(flow.manifest.exists())

    def test_legacy_five_arg_coordinator_backward_compatible(self):
        coord = _LegacyFiveArgCoordinator()
        flow, _ = _make_onboarding(self.root, coord)
        self.addCleanup(flow.close)

        margin_facts = _facts("live", LIVE_ACCOUNT)
        flow.register("live", self._cfg(LIVE_ACCOUNT), margin_facts)
        self.assertEqual(len(coord.calls), 1)
        self.assertEqual(
            set(coord.calls[0]),
            {"environment", "subject", "currency", "verified_capital", "evidence_digest"},
        )
        self.assertEqual(flow.states["live"][0], "reconciliation_required")

        cash_facts = _facts(
            "paper",
            PAPER_ACCOUNT,
            account_type="cash",
            equity="5000.00",
            cash="5000.00",
            settled_cash="5000.00",
            available="5000.00",
            verified_capital="5000.00",
            unverified_reason=None,
        )
        flow.register("paper", self._cfg(PAPER_ACCOUNT), cash_facts)
        self.assertEqual(len(coord.calls), 2)
        self.assertEqual(coord.calls[1]["verified_capital"], "5000.00")
        self.assertEqual(flow.states["paper"][0], "ready")

        # Legacy 5-arg coordinator cannot persist missing base_currency / unverified_reason.
        incomplete_no_ccy = _facts(
            "live",
            LIVE_ACCOUNT,
            currency=None,
            equity=None,
            cash=None,
            settled_cash=None,
            available=None,
            excess_liquidity=None,
            unrealized_pnl=None,
            verified_capital=None,
            unverified_reason="snapshot_incomplete",
        )
        with self.assertRaisesRegex(Refused, "probe"):
            flow.register("live", self._cfg(LIVE_ACCOUNT), incomplete_no_ccy)
        self.assertEqual(len(coord.calls), 2)

    def test_paper_live_isolation_and_reconnect_refresh_preserves_allocations_and_never_arms(self):
        coord = _ValuationCoordinator()
        flow, sub = _make_onboarding(self.root, coord)
        self.addCleanup(flow.close)

        # Enroll Paper Cash (funded) and Live Margin (unverified placeholder).
        paper_cash = _facts(
            "paper",
            PAPER_ACCOUNT,
            account_type="cash",
            equity="10000.00",
            cash="10000.00",
            settled_cash="10000.00",
            available="10000.00",
            excess_liquidity="10000.00",
            unrealized_pnl="0",
            position_count=0,
            open_order_count=0,
            verified_capital="10000.00",
            unverified_reason=None,
        )
        live_margin = _facts("live", LIVE_ACCOUNT)
        flow.register("paper", self._cfg(PAPER_ACCOUNT), paper_cash)
        flow.register("live", self._cfg(LIVE_ACCOUNT), live_margin)

        paper_state, paper_alias = flow.states["paper"]
        live_state, live_alias = flow.states["live"]
        self.assertEqual(paper_state, "ready")
        self.assertEqual(live_state, "reconciliation_required")
        self.assertNotEqual(paper_alias, live_alias)

        # Simulate operator allocating Paper capital into a sub-account.
        coord.entities[paper_alias]["allocations"]["alpha"] = Decimal("4000.00")

        # Reconnect / refresh both channels with updated broker valuations.
        flow.register(
            "live",
            self._cfg(LIVE_ACCOUNT),
            _facts(
                "live",
                LIVE_ACCOUNT,
                equity="145100.15",
                cash="-36200.00",
                available="66000.00",
                excess_liquidity="61500.00",
                unrealized_pnl="13500.00",
            ),
        )
        flow.register(
            "paper",
            self._cfg(PAPER_ACCOUNT),
            _facts(
                "paper",
                PAPER_ACCOUNT,
                account_type="cash",
                equity="10250.00",
                cash="6250.00",
                settled_cash="6250.00",
                available="6250.00",
                excess_liquidity="6250.00",
                unrealized_pnl="250.00",
                position_count=1,
                open_order_count=0,
                verified_capital=None,
                unverified_reason="existing_positions_present",
            ),
        )

        # Verify strict Paper/Live isolation, preserved allocations, and no implicit arming.
        self.assertEqual(flow.states["live"], ("reconciliation_required", live_alias))
        self.assertEqual(flow.states["paper"], ("ready", paper_alias))
        self.assertEqual(
            coord.entities[live_alias]["snapshot"]["net_liquidation"], "145100.15"
        )
        self.assertEqual(coord.entities[live_alias]["verified_capital"], Decimal("0"))
        self.assertEqual(coord.entities[live_alias]["allocations"], {})
        self.assertEqual(
            coord.entities[paper_alias]["verified_capital"], Decimal("10000.00")
        )
        self.assertEqual(
            coord.entities[paper_alias]["allocations"], {"alpha": Decimal("4000.00")}
        )
        self.assertEqual(
            coord.entities[paper_alias]["snapshot"]["net_liquidation"], "10250.00"
        )
        self.assertFalse(coord.entities[paper_alias]["execution_enabled"])
        self.assertFalse(coord.entities[live_alias]["execution_enabled"])
        self.assertFalse(any(sub.armed_channels.values()))
        self.assertFalse(sub.permits)
        self.assertIsNone(sub.grant)

        manifest = json.loads(flow.manifest.read_text(encoding="utf-8"))
        self.assertEqual(set(manifest), {"paper", "live"})
        self.assertEqual(manifest["paper"]["id"], paper_alias)
        self.assertEqual(manifest["live"]["id"], live_alias)


if __name__ == "__main__":
    unittest.main(verbosity=2)
