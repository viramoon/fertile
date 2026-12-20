"""Exercise the released minute planner and isolated, offline Paper SDK together."""

from contextlib import closing, redirect_stdout
from decimal import Decimal
from io import StringIO
import json
import os
from pathlib import Path
import socket
import sqlite3
import subprocess
import sys
from tempfile import TemporaryDirectory
import time
from types import SimpleNamespace
from unittest.mock import Mock, patch

SCRIPT = Path(__file__).resolve()


def disabled(*args, **kwargs):
    raise AssertionError("network disabled")


def check(release):
    for version in ("v1", "v2"):
        check_version(release, version)


def check_version(release, version):
    # The exchange calendar belongs to the release. The Paper SDK has its
    # own interpreter and must not depend on the planner's site-packages.
    subprocess.run(
        [release / "runtime/venv/bin/python", "-B", SCRIPT, release, sys.executable, version],
        check=True,
        timeout=180,
        env={
            "PATH": os.defpath,
            "OPENBLAS_NUM_THREADS": "1",
            "OMP_NUM_THREADS": "1",
        },
    )


def preflight(release, data):
    from test_target_execution import PaperAdapterTests, SYMBOL
    from fertile_finance.runtime import execution, strategy_library as library
    from fertile_finance.runtime.execution_checks import Halt

    fixture = PaperAdapterTests()
    policy = data.parent / "policy.json"
    path = data.parent / "plan.json"
    state = data / "finance-state/decisions"
    try:
        fixture.setUp()
        with patch.dict(
            os.environ,
            FERTILE_DATA_ROOT=str(data),
            FINANCE_STRATEGY_BIN=str(release / "bin/finance-strategy"),
        ):
            plan = library.checked_file(path)
            assert not state.exists()
            offline = execution.preflight(data, policy, None, minute_plan=path)
            assert offline["minute_plan"] == "verified" and offline["orders"] == 0
            fixture.trade.connect.assert_not_called()
            probe = execution.preflight(data, policy, SYMBOL, minute_plan=path)
            assert probe["minute_plan"] == "verified" and probe["approved"] == 1
            assert probe["orders"] == 0 and probe["order_permission"] == "unverified"
            assert fixture.trade.connect.called
            fixture.trade.reset_mock()
            if plan.instruments is not None:
                pin = data / "private-strategies/.bindings" / (plan.content_sha256 + ".json")
                offline_pin = pin.with_suffix(".offline")
                pin.rename(offline_pin)
                try:
                    for symbol in (None, SYMBOL):
                        try:
                            execution.preflight(data, policy, symbol, minute_plan=path)
                        except Halt as error:
                            assert str(error) == "strategy_not_verified"
                        else:
                            raise AssertionError("missing private binding accepted")
                finally:
                    offline_pin.rename(pin)
                fixture.trade.connect.assert_not_called()
            assert not fixture.messages and not state.exists()
    finally:
        fixture.doCleanups()
    print("PASS minute preflight before the first decision, no ledger or submitted order")


def execute(release, data, stamp, previous):
    from test_target_execution import ACCOUNT, PaperAdapterTests
    from fertile_finance.runtime import execution, paper_gateway

    fixture = PaperAdapterTests()
    try:
        fixture.setUp()
        wrapper, client, contract, order = paper_gateway._native()

        class Offline(client):
            def reqPositions(self):
                self.wrapper.position(ACCOUNT, SimpleNamespace(conId=37), Decimal(previous), 0)
                self.wrapper.positionEnd()

        clock = Mock(wraps=time)
        clock.sleep.side_effect = KeyboardInterrupt
        with (
            patch.dict(
                os.environ,
                FERTILE_DATA_ROOT=str(data),
                FINANCE_STRATEGY_BIN=str(release / "bin/finance-strategy"),
                FERTILE_RUN_MODE="observation",
            ),
            patch.object(
                paper_gateway,
                "_native",
                return_value=(wrapper, Offline, contract, order),
            ),
            patch.object(time, "time_ns", return_value=stamp),
            patch.object(time, "monotonic_ns", return_value=stamp),
            patch.object(execution, "time", clock),
            redirect_stdout(StringIO()),
        ):
            try:
                execution.run(data, data.parent / "policy.json", True, intraday=True, strict=True)
            except KeyboardInterrupt:
                pass
        print(json.dumps([msg.order.action for msg in fixture.messages]))
    finally:
        fixture.doCleanups()


def template_for_sdk(symbol):
    from test_minute_roles import digest, template

    draft = template()
    spec = draft["spec"]
    spec["inputs"]["target"] = "stock"
    spec["sleeves"][0]["shares"] = 3
    trial = draft["evidence"]["backtests"][0]
    trial["spec_sha256"] = digest(spec)
    trial["instruments"]["target"] = symbol
    draft["evidence"]["development"] = list(trial["instruments"].values())
    return draft


def bind_template(base, library, draft, item, output):
    trial = draft["evidence"]["backtests"][0]
    request = dict(
        apiVersion="fertile.finance/paper-binding/v1",
        kind="PaperBinding",
        id=item["id"],
        version=item["version"],
        strategy_sha256=item["content_sha256"],
        instruments=trial["instruments"],
        backtest_id=trial["id"],
    )
    source = base / "request.json"
    source.write_text(json.dumps(request))
    source.chmod(0o600)
    try:
        library.bind(source, output)
    except library.LibraryError as error:
        assert str(error) == "experimental_binding_requires_opt_in"
    else:
        raise AssertionError("synthetic backtest promoted without explicit approval")
    assert not output.exists()
    bound = library.bind(source, output, allow_untested=True)
    assert bound["reference_count"] == 2 and bound["evidence"] == "synthetic"
    assert bound["strategy_sha256"] == item["content_sha256"] != bound["plan_sha256"]
    return bound["plan_sha256"]


def publish(base, data, roles):
    from test_minute_strategy import document
    from test_target_execution import SYMBOL
    from fertile_finance.runtime import execution, strategy_library as library

    if roles:
        draft = template_for_sdk(SYMBOL)
    else:
        draft = document()
        draft["spec"].update(instrument_id=SYMBOL, asset="stock")
        draft["spec"]["sleeves"][0]["shares"] = 3
    publisher, remote = base / "publisher", base / "mounted"
    for directory in (publisher, remote, data):
        directory.mkdir(mode=0o700)
    with patch.dict(os.environ, FERTILE_DATA_ROOT=str(publisher)):
        item = library.compiler(
            "register-paper", "--format", "json", "-", raw=json.dumps(draft).encode()
        )
        assert library.sync(library.Mounted(remote))["uploaded"] == 1
    assert library.sync(library.Mounted(remote), pull_only=True)["downloaded"] == 1
    pinned = base / "plan.json"
    obj = remote / (item["content_sha256"] + ".json")
    if roles:
        digest = bind_template(base, library, draft, item, pinned)
        assert library.checked_file(pinned).strategy_sha256 == item["content_sha256"]
        assert library.sync(library.Mounted(remote))["uploaded"] == 0
        assert list(remote.iterdir()) == [obj]
    else:
        digest = item["content_sha256"]
        library.pin(item["id"], item["version"], digest, pinned)
        assert pinned.read_bytes() == obj.read_bytes()
    check_offline_recovery(data, pinned, obj, digest)
    limits = execution.Limits(
        digest,
        {SYMBOL: 37},
        3,
        "100",
        100,
        60,
        max_session_buys=1,
        max_session_buy_usd="100.00",
    )
    policy = base / "policy.json"
    policy.write_text(json.dumps(vars(limits)))
    policy.chmod(0o600)
    return library.checked_file(pinned)


def check_offline_recovery(data, pinned, obj, digest):
    from fertile_finance.runtime import strategy_library as library

    replica = library.Mounted(obj.parent)
    receipt = data / "private-strategies/.verified"
    previous = receipt.read_bytes()
    canonical = obj.read_bytes()
    approved = pinned.read_bytes()
    detached = obj.parent.with_name("offline")
    obj.parent.rename(detached)
    try:
        library.sync(replica, pull_only=True)
    except FileNotFoundError:
        pass
    else:
        raise AssertionError("disconnected storage was accepted")
    assert receipt.read_bytes() == previous
    assert library.checked_file(pinned).content_sha256 == digest
    detached.rename(obj.parent)
    obj.write_bytes(b"{}")
    try:
        library.sync(replica, pull_only=True)
    except library.LibraryError as error:
        assert str(error) == "strategy_digest_mismatch"
    else:
        raise AssertionError("damaged remote object was accepted")
    assert receipt.read_bytes() == previous
    assert library.checked_file(pinned).content_sha256 == digest
    obj.write_bytes(canonical)
    recovered = library.sync(replica, pull_only=True)
    assert recovered["verified"] == 1 and not recovered["uploaded"]
    assert json.loads(receipt.read_bytes())["verified_at_ms"] == recovered["verified_at_ms"]
    assert pinned.read_bytes() == approved and obj.read_bytes() == canonical
    assert library.checked_file(pinned).content_sha256 == digest
    print("PASS offline restart, unchanged receipt on failure and verified recovery", flush=True)


def joined(raw, plan, price, end, catalog):
    from fertile_finance.runtime.minute_inputs import MinuteInputs, collector_digest

    rows = {}
    for role, instrument in plan.references.items():
        index = role == "regime"
        mark = "10" if index else str(price)
        rows[role] = dict(
            instrument_id=instrument,
            license="synthetic",
            end_ns=str(end),
            seen_ns=str(end + (250_000_000 if index else 0)),
            config_sha256="a" * 64 if index else collector_digest(catalog),
            open=mark,
            high=mark,
            low=mark,
            close=mark,
            volume="0" if index else "90",
        )
    return MinuteInputs(plan).pack(raw, rows)


def observe(release, sdk, base, roles):
    from fertile_finance.runtime import decision, minute_report, paper_feed as feed
    from test_target_execution import ACCOUNT
    import diagnostic_events
    import diagnostics
    import paper_analysis

    data = base / "consumer"
    os.environ.update(
        FINANCE_STRATEGY_BIN=str(release / "bin/finance-strategy"),
        FERTILE_DATA_ROOT=str(data),
        FERTILE_RUN_MODE="observation",
    )
    plan = publish(base, data, roles)
    subprocess.run([sdk, "-B", SCRIPT, release, "--preflight", data], check=True, timeout=30)
    replay = base / "stream.ndjson"
    folder = data / "finance-state/decisions"
    opened = feed.timestamp("2025-11-28T14:30:00Z")
    # After warmup, enter and exit three shares, cool down, then hit the
    # executor's persistent buy-count limit on a second entry signal.
    prices = (1000, 1000, 1001, 1002, 999, 999, 999, 1002)
    index, held, sent = 0, 0, []

    def now():
        return opened + index * feed.MINUTE + feed.NS

    def append():
        nonlocal index
        price = Decimal(prices[index]) / 100
        index += 1
        bar_close = now() - feed.NS
        # In the role run the target stays flat. Only its peer can generate
        # the entry and exit signals, while the index gates entry.
        number = SimpleNamespace(as_decimal=lambda: Decimal("10") if roles else price)
        bar = SimpleNamespace(
            ts_event=bar_close,
            ts_init=bar_close,
            bar_type=plan.instrument_id + "-" + feed.SPEC + "-EXTERNAL",
            open=number,
            high=number,
            low=number,
            close=number,
            volume=number,
        )
        catalog = "00000000-0000-4000-a000-000000000001"
        raw = feed.encode(bar, plan, "stock", "synthetic", catalog, index, now())
        with replay.open("ab") as stream:
            stream.write(joined(raw, plan, price, bar_close, catalog) if roles else raw)
        feed.diagnostics.published(plan.content_sha256, bar_close)

    def step():
        nonlocal held
        # A new SDK process each time forces recovery from the same ledger.
        output = subprocess.check_output(
            [sdk, "-B", SCRIPT, release, "--execute", data, str(now()), str(held)],
            timeout=30,
        )
        actions = json.loads(output)
        for action in actions:
            held += {"BUY": 3, "SELL": -3}[action]
        sent.extend(actions)
        return actions

    done = False

    def idle(_):
        nonlocal done
        if step() or index == len(prices):
            assert not step(), "restart must not send twice"
        if index == len(prices):
            done = True
        else:
            append()

    clock = Mock(wraps=time)
    clock.sleep.side_effect = idle
    with (
        patch.object(time, "time_ns", side_effect=now),
        patch.object(time, "monotonic_ns", side_effect=now),
        patch.object(decision, "time", clock),
        redirect_stdout(StringIO()),
    ):
        append()
        decision._consume(
            plan,
            replay,
            folder / "decisions.sqlite3",
            follow=True,
            stopped=lambda: done,
        )
    assert sent == ["BUY", "SELL"] and held == 0
    result = minute_report.report(data, len(prices), None)
    assert result["count"] == len(prices) and result["orders"]["full"] == 2
    if roles:
        for row in result["frames"]:
            assert row["match"] == "synthetic" and row["reference_count"] == 2
            assert row["reference_lag_ms"] == 250
        for private in (*plan.references.values(), plan.strategy_sha256):
            assert private not in json.dumps(result)
    last = result["frames"][-1]
    assert last["target"] == "long" and last["order"] == "session_buy_count"
    assert minute_report.report(data, 1, last["trace"])["frames"] == [last]
    settings = diagnostic_events.load(base)
    at = now() // 1_000_000
    evidence = diagnostic_events.finance_evidence(
        settings, at, decision_start=at - 30_000, minute=True
    )
    assert evidence["complete"] and evidence["paper_recorded"]
    trace = diagnostics.report(settings, 1, last["trace"], at)
    assert not trace["invalid_segments"] and not trace["truncated"]
    assert {event["trace"] for event in trace["events"]} == {last["trace"]}
    assert {event["phase"] for event in trace["events"]} >= {
        "feed",
        "indicator",
        "decision",
        "risk",
        "execution",
    }
    assert {"risk:session_buy_count", "execution:filter_blocked"} <= trace["counts"].keys()
    encoded = json.dumps(trace)
    for private in (ACCOUNT, plan.instrument_id, plan.content_sha256, str(data), "ft-"):
        assert private not in encoded
    (ledger,) = folder.glob("paper-*.sqlite3")
    with closing(sqlite3.connect(ledger.as_uri() + "?mode=ro", uri=True)) as db:
        db.row_factory = sqlite3.Row
        rows = db.execute("SELECT * FROM executions ORDER BY replay_offset").fetchall()
        assert [paper_analysis.outcome(row) for row in rows if row["delta"]] == [
            "full",
            "full",
            "risk_blocked",
        ]
        assert rows[-1]["previous"] == rows[-1]["filled"] == 0
    print(
        "PASS private strategy sync, pinned plan, SDK restarts, buy limit and trace readback",
        "with reference roles" if roles else "legacy",
    )


if __name__ == "__main__":
    release = Path(sys.argv[1])
    sys.path[:0] = [
        str(release / "finance/python"),
        str(release / "fertile/scripts"),
        str(SCRIPT.parents[1] / "finance/tests"),
    ]
    with (
        patch.object(socket.socket, "connect", disabled),
        patch.object(socket, "create_connection", disabled),
    ):
        if sys.argv[2] == "--preflight":
            preflight(release, Path(sys.argv[3]))
        elif sys.argv[2] == "--execute":
            execute(release, Path(sys.argv[3]), int(sys.argv[4]), int(sys.argv[5]))
        else:
            with TemporaryDirectory() as directory:
                observe(release, sys.argv[2], Path(directory), sys.argv[3] == "v2")
