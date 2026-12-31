"""Offline release rehearsal of the host to both real Finance account CLI processes."""

from contextlib import ExitStack
from datetime import datetime
from decimal import Decimal
import json
import os
from pathlib import Path
import secrets
import socket
import sys
import time
from types import SimpleNamespace
from unittest.mock import Mock, patch


def offline(event, _args):
    if event == "socket.getaddrinfo" or (
        event in ("socket.connect", "socket.sendto", "socket.bind")
        and _args[0].family != socket.AF_UNIX
    ):
        raise RuntimeError("network forbidden in account rehearsal")


def packages(sdk):
    return (
        sdk.parent.parent
        / "lib"
        / f"python{sys.version_info.major}.{sys.version_info.minor}"
        / "site-packages"
    )


def child(tests):
    """Only the clock and the wire are replaced. Run the actual follow loop until EOF."""
    sys.addaudithook(offline)
    assert sys.argv[1:4] == ["-B", "-m", "fertile_finance.runtime.account_execution"]
    channel, mode = sys.argv[4:]
    assert channel in {"paper", "live"} and mode in {"--watch", "--execute"}
    assert not any(k.startswith(("IB_", "IBKR_", "WEB_")) for k in os.environ)
    assert ("FINANCE_EXECUTION_PYTHON" in os.environ) == (mode == "--execute")
    sys.path.insert(0, str(tests))
    from test_accounts_execution import worker, paper_gateway, databento_l1, _offline, ACCOUNTS

    root = Path(os.environ["FERTILE_DATA_ROOT"])

    def now():
        return int((root / "clock").read_text())

    venue = SimpleNamespace(
        messages=[],
        connections=[],
        positions={},
        completed=[],
        fills=[],
        drop=False,
        contract=37,
        partial=None,
        before_send=Mock(),
    )
    with ExitStack() as stack:
        stack.enter_context(patch.object(time, "time_ns", side_effect=now))
        stack.enter_context(patch.object(databento_l1, "time_ns", side_effect=now))
        clock = stack.enter_context(patch.object(paper_gateway, "datetime"))
        clock.now.side_effect = lambda zone: datetime.fromtimestamp(now() // 10**9, zone)
        if mode == "--execute":
            sys.path.insert(0, str(packages(Path(os.environ["FINANCE_EXECUTION_PYTHON"]))))
            wrapper, base, contract, order = _offline(venue)

            # Simulate a broker retaining a fill across separate SDK sessions.
            # No execution acknowledgement reaches the disconnected first client.
            lost = root / f"{channel}.pending"
            venue.drop = (root / f"{channel}.disconnect").is_file() and not lost.exists()

            def serialize(value):
                return {"decimal": str(value)} if isinstance(value, Decimal) else vars(value)

            def deserialize(value):
                return Decimal(value["decimal"]) if "decimal" in value else SimpleNamespace(**value)

            if lost.exists():
                completed, fill = json.loads(lost.read_text(), object_hook=deserialize)
                venue.messages.append(None)
                venue.completed.append(completed)
                venue.fills.append(fill)
                venue.positions[ACCOUNTS[channel]] = fill[0].shares

            class Broker(base):
                def placeOrderProtoBuf(self, message):
                    item = message.order
                    assert item.account == ACCOUNTS[channel]
                    assert venue.connections[-1][1] == {"paper": 4003, "live": 4004}[channel]
                    with (root / f"{channel}.orders").open("a") as log:
                        print(item.action, item.totalQuantity, item.tif, item.orderType, file=log)
                    try:
                        super().placeOrderProtoBuf(message)
                    except OSError:
                        if venue.drop:
                            lost.write_text(
                                json.dumps([venue.completed[0], venue.fills[0]], default=serialize)
                            )
                        raise

            stack.enter_context(
                patch.object(
                    paper_gateway, "_native", return_value=(wrapper, Broker, contract, order)
                )
            )
        else:
            stack.enter_context(
                patch.object(
                    paper_gateway, "_native", side_effect=AssertionError("watch opened SDK")
                )
            )
        raise SystemExit(worker.main(sys.argv[4:]))


def read_only_gateway(app, root):
    tool = root / "tools/ibgateway/loopback.so"
    tool.parent.mkdir(parents=True)
    tool.touch()
    command = app.gateway.bin = root / "offline-ibgateway"
    command.write_text("""#!/usr/bin/env python3
import os, sys, time
from pathlib import Path
flag, channel, action = sys.argv[1:]
assert flag == "--channel" and channel in {"paper", "live"}
assert not any(k.startswith(("IB_", "IBKR_")) for k in os.environ)
folder = Path(os.environ["FERTILE_ROOT"]) / "run" / ("ibgateway-" + channel)
if action == "check":
    (folder / "checked").touch()
    sys.exit(0)
assert action in {"run", "xvfb"}
if action == "run":
    path = folder / "state.json"
    path.write_text('{"state":"ready"}')
    path.chmod(0o600)
time.sleep(120)
""")
    command.chmod(0o700)


def main(release, sdk, *, declaration):
    checkout = Path(__file__).resolve().parents[1]
    tests = checkout / "finance/tests"
    sys.path[:0] = [
        str(release / "fertile/scripts"),
        str(release / "finance/python"),
        str(tests),
        str(packages(sdk)),
    ]
    from test_accounts_execution import AccountWorker, SYMBOL, ACCOUNTS, DAY, SECOND
    from fertile_finance.runtime import account_strategies as rules
    from host_config import initialize, private_dir, admin_token, write
    from host_holder import invoke
    from host_setup import Console

    with ExitStack() as scope:
        fixture = AccountWorker()
        scope.callback(fixture.doCleanups)
        fixture.setUp()
        root = private_dir(fixture.root / "host")
        os.environ["PATH"] = os.defpath
        private_dir(root / "run")
        (root / "run/control.lock").touch(mode=0o600)
        private_dir(root / "config")
        selected = private_dir(private_dir(root / "releases") / release.name)
        (root / "current").symlink_to(selected)
        (selected / "finance").symlink_to(release / "finance")
        # The package command launches a synthetic interpreter shim, never a real SDK connection.
        runner = selected / "runtime/venv/bin/python"
        runner.parent.mkdir(parents=True)
        runner.write_text(
            f"#!{sys.executable}\nimport sys\nsys.path.insert(0, {str(checkout / 'tests')!r})\n"
            f"from host_account_bridge import child\nchild({str(tests)!r})\n"
        )
        runner.chmod(0o700)
        (root / "config/runtime.env").write_text(
            f"FERTILE_ENABLE_ACCOUNTS=1\nFERTILE_DATA_ROOT={fixture.root}\nFERTILE_MARKET_SOURCE=ib\n"
            f"FERTILE_LAB_ROOT={fixture.lab}\nWEB_STRATEGY_LAB_PYTHON={runner}\n"
        )
        folder = private_dir(root / "secrets")
        initialize(folder, "initialize", Mock(isatty=Mock(return_value=True)))
        key = admin_token(folder)
        binding = secrets.token_hex(32)
        app = Console(root, selected)
        scope.callback(app.stop_services, shutdown=True)
        read_only_gateway(app, root)
        host = app.strategy.subaccounts
        assert host.path == fixture.db
        local_sdk = app.strategy.sdk
        local_sdk.parent.mkdir(parents=True)
        local_sdk.symlink_to(sdk)
        modules = packages(local_sdk)
        modules.mkdir(parents=True)
        # Mirror only the order SDK, including the metadata checked by paper_gateway._native().
        source = packages(sdk)
        for pattern in ("ibapi", "google", "nautilus_ibapi-*.dist-info", "protobuf-*.dist-info"):
            matches = list(source.glob(pattern))
            assert len(matches) == 1, f"expected one SDK entry matching {pattern}"
            entry = matches[0]
            (modules / entry.name).symlink_to(entry)

        def call(action, **args):
            result = invoke(
                app,
                dict(
                    action=action,
                    args=args,
                    revision=app.config.revision(),
                    binding=binding,
                    confirmation=key if action == "ibkr-channel" else None,
                ),
            )
            for secret in [key, *ACCOUNTS.values()]:
                assert secret not in json.dumps(result)
            return result["status"]["channels"]

        def clock(stamp):
            fixture.now = stamp
            write(fixture.root / "clock", str(stamp).encode())

        def receipt(channel, sub="alpha", **expected):
            until = time.monotonic() + 30
            last = {}
            while time.monotonic() < until:
                app.monitor()
                for row in fixture.dispatch("account-strategies", {})["receipts"]:
                    if row["channel"] != channel or row["sub_account_id"] != sub:
                        continue
                    last = row
                    if all(row[k] == v for k, v in expected.items()):
                        return row
                time.sleep(0.05)
            raise AssertionError((channel, expected, last, host.workers.status(channel)))

        def orders(channel):
            log = fixture.root / f"{channel}.orders"
            return log.read_text().splitlines() if log.exists() else []

        def check_fill(channel, row, side, quantity):
            # Older account workers publish the live signal without a terminal order.
            if hasattr(rules, "order_result"):
                parent = coord.list_parent_orders(aliases[channel])[-1]
                assert row["last_order"] == dict(
                    status="filled",
                    side=side,
                    requested=quantity,
                    filled=quantity,
                    at_ns=str(parent.updated_ns),
                )

        clock(fixture.now)
        strategies = {ch: fixture.run_id for ch in ACCOUNTS}
        inputs = {ch: [SYMBOL] for ch in ACCOUNTS}
        if declaration:
            from fertile_finance.runtime.lab_files import digest
            from fertile_finance.runtime.strategy_lab_execution import approve

            (fixture.root / "live.disconnect").touch(mode=0o600)
            candidate, pins = fixture.declaration()
            choice = approve(fixture.lab, candidate, "declaration")
            assert (choice["holding_bars"], choice["inputs"]) == (2, [SYMBOL, "ALT.XNAS"])
            strategies["paper"] = candidate
            inputs["paper"] = choice["inputs"]
        # Start with no entities. Only the broker transport is fake. Exercise
        # account updates, the holder RPC, auto-login, and the host's real enrollment.
        import test_accounts_channels as readonly
        from dataclasses import asdict
        from fertile_finance.runtime.accounts import ibkr, inputs as account_inputs
        from test_subaccount_coordinator_and_reconcile import _child_profile, _parent_profile

        scope.enter_context(patch.multiple(readonly, PAPER=ACCOUNTS["paper"], LIVE=ACCOUNTS["live"]))

        def verify(ch, account):
            app.gateway.probe_channel(ch)
            driver = readonly.sdk(amount="100000", available="100000", settled="100000")
            return json.loads(account_inputs.encode(asdict(ibkr.onboarding(ch, account, sdk=driver))))

        app.onboarding.verify = verify
        app.strategy.resume()
        coord = host._coordinator()
        for ch in ACCOUNTS:
            state = call(
                "ibkr-channel",
                channel=ch,
                value=dict(
                    mode=ch, account=ACCOUNTS[ch], username="fixture_" + ch, password="offline"
                ),
            )
            assert not state[ch]["entities"]
        until = time.monotonic() + 15
        while True:
            app.monitor()
            state = call("status")
            if all(row["onboarding"]["state"] == "ready" for row in state.values()):
                break
            assert time.monotonic() < until, {ch: row["onboarding"] for ch, row in state.items()}
            time.sleep(0.05)
        aliases = {ch: row["onboarding"]["alias"] for ch, row in state.items()}
        for ch, alias in aliases.items():
            assert not state[ch]["armed"] and not state[ch]["probed"] and not orders(ch)
            assert not state[ch]["entities"][0]["enabled"]
            coord.register_sub_account(
                alias, "alpha", allocated_capital="10000",
                strategy_id="momentum-rule" if declaration and ch == "paper" else "pair",
                strategy_version="1", strategy_digest=strategies[ch],
            )
            coord.bind_entity_risk_profile(alias, _parent_profile("parent-" + ch))
            coord.bind_subaccount_risk_profile(alias, "alpha", _child_profile("sub-" + ch, "10000"))
        if not declaration:
            # A sibling on the same Live account starts in observation mode.
            account = aliases["live"]
            fixture.coordinator.register_sub_account(
                account,
                "late",
                allocated_capital="10000",
                strategy_id="pair",
                strategy_version="1",
                strategy_digest=fixture.run_id,
            )
            fixture.coordinator.bind_subaccount_risk_profile(
                account, "late", _child_profile("sub-late", "10000")
            )
        for ch, alias in aliases.items():
            call(
                "ibkr-channel",
                channel=ch,
                routes=dict(
                    operation="save",
                    account_id=alias,
                    contracts=json.dumps({SYMBOL: 37}),
                    non_display_execution=True,
                ),
            )
            row = receipt(ch, inputs=inputs[ch], strategy_digest=strategies[ch])
            assert row["status"] == "blocked" and not orders(ch)
        assert all(state["worker"]["mode"] == "watch" for state in call("status").values())

        def arm(ch):
            alias = aliases[ch]
            probe = call("probe-channel", channel=ch, target=alias)[ch]
            child = probe["entities"][0]["children"][0]
            assert probe["probeTargetAccountId"] == alias
            assert (child["id"], child["digest"], child["bindingRevision"]) == (
                "alpha",
                strategies[ch],
                1,
            )
            assert (app.gateway.channel_dir(ch) / "checked").is_file()
            status = call(
                "arm-channel-orders",
                channel=ch,
                account=ACCOUNTS[ch],
                target=alias,
                confirm=ch.upper(),
                key=key,
                duration_seconds=6 * 3600,
            )
            assert status[ch]["worker"]["mode"] == "execute" and status[ch]["armed"]
            assert not status[ch]["entities"][0]["enabled"]

        def enable(ch):
            coord.set_entity_execution_mode(aliases[ch], "execution_enabled")
            coord.set_subaccount_execution_mode(aliases[ch], "alpha", "execution_enabled")

        for ch in aliases:
            arm(ch)
            assert not orders(ch)
            enable(ch)
        # The ready handshake precedes the first binding read. Wait for any
        # observation-only cycle in progress to finish without an opening quote.
        clock(DAY.opens - SECOND // 2)
        for ch in aliases:
            receipt(ch, at_ns=str(fixture.now), status="blocked", reason="local_quote_unavailable")
            assert not orders(ch)
        clock(DAY.opens + SECOND)
        fixture.publish()
        if declaration:
            receipt("paper", reason="stale_input")
            assert not orders("paper")
            update = pins("2")
            rules.extend(fixture.lab, update, digest(update))
        paper_qty = 19 if declaration else 20
        row = receipt("paper", held=paper_qty, target=paper_qty)
        assert Decimal(row["stop_price"]) == 90
        check_fill("paper", row, "buy", paper_qty)
        if declaration:
            receipt("live", status="reconcile_required")
            until = time.monotonic() + 15
            while host.armed_channels["live"] and time.monotonic() < until:
                app.monitor()
                time.sleep(0.05)
            state = call("status")
            assert state["paper"]["armed"] and not state["live"]["armed"]
            assert state["live"]["worker"]["mode"] == "watch"
            assert "liveGrant" not in state["live"]
            assert len(coord.list_parent_orders(aliases["live"], active_only=True)) == 1
            assert orders("live") == ["BUY 20 IOC LMT"]
            clock(fixture.now + SECOND)
            fixture.publish()
            arm("live")
            enable("live")
        row = receipt("live", held=20, target=20)
        assert Decimal(row["stop_price"]) == 90
        check_fill("live", row, "buy", 20)
        for ch in aliases:
            qty = paper_qty if ch == "paper" else 20
            assert orders(ch) == [f"BUY {qty} IOC LMT"]
            assert coord.risk_engine.load_entity_ledger(aliases[ch]).sub_accounts[
                "alpha"
            ].fees_paid == Decimal("0.15")

        if declaration:
            clock(DAY.closes - SECOND)
            fixture.publish()
            receipt("live", held=0, target=0, reason="holding_period")
            receipt("paper", held=19, target=19, reason="holding", at_ns=str(fixture.now))
            assert orders("live") == ["BUY 20 IOC LMT", "SELL 20 IOC LMT"]
            rules.revoke(fixture.lab, candidate)
            receipt("paper", reason="approval_required")
            assert orders("paper") == ["BUY 19 IOC LMT"]
            print(
                "PASS independent inputs, approval changes, different holding periods and recovery without resubmission"
            )
            return

        receipt("live", "late", held=0, target=20, status="signal_only")
        coord.set_subaccount_execution_mode(aliases["live"], "late", "execution_enabled")
        receipt("live", "late", held=0, target=20, status="blocked", reason="expired")
        assert orders("live") == ["BUY 20 IOC LMT"]
        late = coord.risk_engine.load_entity_ledger(aliases["live"]).sub_accounts["late"]
        assert not late.positions and not late.fees_paid

        # Switch just the Paper child to observation. Its stop is still
        # evaluated while the Live child of the same name closes independently.
        coord.set_subaccount_execution_mode(aliases["paper"], "alpha", "signal_only")
        clock(fixture.now + SECOND)
        fixture.publish(price=89)
        row = receipt("live", held=0, target=0, reason="stop_loss", stop_price=None)
        check_fill("live", row, "sell", 20)
        row = receipt("paper", held=20, target=0, status="signal_only")
        check_fill("paper", row, "buy", 20)
        assert orders("paper") == ["BUY 20 IOC LMT"]
        coord.set_subaccount_execution_mode(aliases["paper"], "alpha", "execution_enabled")
        receipt("paper", held=20, target=0, reason="expired")
        assert orders("paper") == ["BUY 20 IOC LMT"]
        clock(fixture.now + SECOND)
        fixture.publish(price=89)
        row = receipt("paper", held=0, target=0, reason="stop_loss", stop_price=None)
        check_fill("paper", row, "sell", 20)
        for ch in aliases:
            assert orders(ch) == ["BUY 20 IOC LMT", "SELL 20 IOC LMT"]

        new = fixture.choose("ALT.XNAS")
        coord.begin_strategy_switch(
            aliases["paper"],
            "alpha",
            new_strategy_id="pair",
            new_strategy_version="1",
            new_strategy_digest=new,
            operator="host_test",
        )
        coord.complete_strategy_switch(
            aliases["paper"], "alpha", handoff_mode="retain_legacy", operator="host_test"
        )
        channels = call("status")
        assert not channels["paper"]["armed"] and channels["live"]["armed"]
        child = channels["paper"]["entities"][0]["children"][0]
        assert (child["digest"], child["bindingRevision"]) == (new, 2)
        row = receipt(
            "paper",
            inputs=["ALT.XNAS"],
            strategy_digest=new,
            binding_revision=2,
            reason="local_quote_unavailable",
        )
        assert row.get("last_order") is None
        fixture.publish("ALT", price=50)
        # The opening decision predates this switch. The loss and fees also
        # reduce the new budget, so the fresh quote yields 39, not 40 shares.
        receipt(
            "paper",
            inputs=["ALT.XNAS"],
            status="blocked",
            target=39,
            reason="pre_switch_or_replayed_signal_timestamp",
        )
        call("stop-channel-orders", channel="live")
        app.strategy.resume()
        clock(fixture.now + SECOND)
        fixture.publish("ALT", price=50)
        receipt(
            "paper",
            inputs=["ALT.XNAS"],
            status="blocked",
            target=39,
            reason="pre_switch_or_replayed_signal_timestamp",
            at_ns=str(fixture.now),
        )
        for ch, state in call("status").items():
            assert not state["armed"] and state["worker"]["mode"] == "watch"
            assert not state["entities"][0]["enabled"] and len(orders(ch)) == 2
        print(
            "PASS host account workers: both original commands, isolated IO, switches, fills, stops and restart"
        )


if __name__ == "__main__":
    sys.addaudithook(offline)
    for declaration in (False, True):
        main(Path(sys.argv[1]).resolve(), Path(sys.argv[2]).absolute(), declaration=declaration)
