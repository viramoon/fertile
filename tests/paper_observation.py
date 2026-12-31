"""Verify the real read-only collector against the offline SDK trial's submitted orders."""

from datetime import datetime, timezone
from decimal import Decimal
import json
from threading import Event
from types import SimpleNamespace


def verify(folder, receipts, now, symbol, account, held):
    import diagnostic_events
    import diagnostics
    from fertile_finance.domain.accounting import Balance, token
    from fertile_finance.runtime.accounts import ibkr, inputs, store
    from fertile_finance.runtime.accounts.__main__ import collect

    assert held == 0 and len(receipts) >= 2
    plan = inputs.Account(
        "trial", "ibkr", "paper", "cash", "USD", options={"reconcile_paper": True}
    )
    assert ibkr.identity(plan) == (account, 4002)
    contract = SimpleNamespace(
        conId=37,
        secType="STK",
        symbol=symbol.split(".")[0],
        localSymbol="",
        multiplier="",
        currency="USD",
    )
    # The offline gateway acknowledges a complete synthetic fill. Feed a
    # distinct execution price and a fee through the normal IB adapter.
    fills = []
    expected = Decimal(0)
    for index, (stamp, order) in enumerate(receipts):
        side = 1 if order.action == "BUY" else -1
        quantity = Decimal(str(order.totalQuantity))
        price = Decimal(str(order.lmtPrice)) - side * Decimal("0.01")
        cost = Decimal("0.11")
        expected -= side * quantity * price + cost
        execution = SimpleNamespace(
            execId=f"synthetic-{index}",
            time=datetime.fromtimestamp(stamp // 1_000_000_000, timezone.utc).strftime(
                "%Y%m%d-%H:%M:%S"
            ),
            price=price,
            shares=quantity,
            side=order.action,
            orderRef=order.orderRef,
        )
        fee = SimpleNamespace(commissionAndFees=cost, currency="USD")
        fills.append(ibkr._trade(plan, contract, execution, fee))
    cash = Decimal(1000) + expected
    balance = Balance(now, "USD", cash, cash, [])
    batch = inputs.Snapshot(token("ibkr", account), balance, fills)
    for _ in range(2):
        assert collect(folder, 30, [plan], False, Event(), fetch=lambda *_: batch) == 0
    with store.writer(folder) as db:
        payload = json.loads(db.execute("SELECT payload FROM account_view").fetchone()[0])
        orders = [
            json.loads(row[0])
            for row in db.execute("SELECT payload FROM activity_view WHERE kind='order'")
        ]
    assert "paper_ledger" not in payload["issues"]
    assert payload["reconciliation"] == {
        "orders": len(receipts),
        "confirmed": len(receipts),
        "position_differences": 0,
    }
    assert len(orders) == payload["fills"] == len(receipts)
    assert Decimal(payload["realized"]) == expected
    assert Decimal(payload["known_fees"]) == len(receipts) * Decimal("0.11")

    settings = diagnostic_events.load(
        folder, {"FERTILE_DATA_ROOT": str(folder), "FERTILE_RUN_MODE": "debug"}
    )
    evidence = diagnostic_events.finance_evidence(
        settings,
        now,
        decision_start=now - 300_000,
        minute=True,
        account_start=now - 60_000,
        reconcile=True,
    )
    assert evidence["complete"] and evidence["reconciliation_recorded"]
    all_events = diagnostics.report(settings, 1, None, now)
    assert not all_events["invalid_segments"]
    assert all_events["counts"]["feed:published"] == 210
    assert all_events["counts"]["reconciliation:confirmed"] == len(receipts)
    for order in orders:
        assert order["price"] != order["limit_price"] and order["fee"] == "0.11"
        matches = diagnostics.report(settings, 1, order["trace"], now)["events"]
        assert {e["phase"] for e in matches} >= {
            "feed",
            "indicator",
            "decision",
            "risk",
            "execution",
            "reconciliation",
        }
        assert {"submitted", "confirmed"} <= {e["code"] for e in matches}
        encoded = json.dumps(matches)
        assert account not in encoded and symbol not in encoded and "ft-" not in encoded
    print("PASS correlated read-only Paper fills, exact fees, net P&L and private trace evidence")
