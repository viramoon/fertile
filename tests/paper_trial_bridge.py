"""Exercise F1 -> producer ledgers -> monthly reader with the locked SDK and no network."""

from pathlib import Path
from decimal import Decimal
import os
import argparse, json, sys, time, socket
from types import SimpleNamespace
from datetime import datetime, timezone, timedelta
from unittest.mock import patch, Mock
from tempfile import TemporaryDirectory
from contextlib import redirect_stdout
from io import StringIO
from t3b_integration import verify_release


def disabled(*args, **kwargs):
    raise AssertionError("network disabled")


def run(release, fixtures):
    # Read the actual packaged producer and reader. Only the offline SDK
    # fixture comes from the same pinned checkout's unpublished tests.
    sys.path[:0] = [
        str(release / "finance/python"),
        str(release / "fertile/scripts"),
        str(fixtures),
    ]
    from test_target_execution import PaperAdapterTests, SYMBOL, ACCOUNT
    from fertile_finance.runtime import paper_feed as feed, execution, decision, paper_gateway
    from fertile_finance.domain.strategy_evaluation import SmaCrossoverPlan
    import paper_analysis as pa
    import paper_trial as pt

    fixture = PaperAdapterTests()
    try:
        fixture.setUp()
        wrapper, client, contract, order = paper_gateway._native()
        pos = [0]
        sides = []
        receipts = []

        class TradingFixture(client):
            def reqPositions(self):
                self.wrapper.position(ACCOUNT, SimpleNamespace(conId=37), Decimal(pos[0]), 0)
                self.wrapper.positionEnd()

            def placeOrderProtoBuf(self, msg):
                action = msg.order.action
                assert action in ("BUY", "SELL")
                sides.append(action)
                receipts.append((time.time_ns(), msg.order))
                pos[0] += 3 if action == "BUY" else -3
                super().placeOrderProtoBuf(msg)

        base = feed.timestamp("2025-11-28T14:30:00Z")
        moment = [base + feed.MINUTE + feed.NS]

        def stamp():
            return moment[0]

        with (
            TemporaryDirectory() as tmp,
            # The single-channel reader validates its own endpoint even when
            # the executions are supplied by the offline SDK fixture.
            patch.dict(
                os.environ,
                FERTILE_DATA_ROOT=tmp,
                FERTILE_RUN_MODE="debug",
                IB_GATEWAY_ADDRESS="127.0.0.1:4002",
            ),
            patch.object(
                paper_gateway, "_native", return_value=(wrapper, TradingFixture, contract, order)
            ),
            patch.object(time, "time_ns", side_effect=stamp),
            patch.object(time, "monotonic_ns", side_effect=stamp),
        ):
            folder = Path(tmp)
            db = folder / "finance-state/decisions/decisions.sqlite3"
            replay = folder / "source"
            plan = SmaCrossoverPlan(SYMBOL, 2, 3, 3)
            policy = fixture._policy_file(folder)
            doc = json.loads(policy.read_text())
            doc["plan_sha256"] = plan.content_sha256
            policy.write_text(json.dumps(doc))
            index = [0]

            def publish():
                index[0] += 1
                idx = index[0]
                end = base + idx * feed.MINUTE
                moment[0] = end + feed.NS
                val = [998, 999, 1000, 1001, 999, 998][min(5, idx - 1)]
                num = SimpleNamespace(as_decimal=lambda: Decimal(val) / 100)
                bar = SimpleNamespace(
                    ts_event=end,
                    ts_init=end,
                    bar_type=SYMBOL + "-" + feed.SPEC + "-EXTERNAL",
                    open=num,
                    high=num,
                    low=num,
                    close=num,
                    volume=num,
                )
                with replay.open("ab") as out:
                    out.write(
                        feed.encode(
                            bar,
                            plan,
                            "stock",
                            "synthetic",
                            "00000000-0000-4000-a000-000000000001",
                            idx,
                            moment[0],
                        )
                    )
                # Match the publication callback of the live minute bridge.
                feed.diagnostics.published(plan.content_sha256, end)

            publish()
            stopped = [False]
            clock = Mock(wraps=time)

            # Advance both clocks at each poll without sleeping a real half day.
            # Stopping and resuming the executor tests durable deduplication.
            def idle(_):
                broker_clock = Mock(wraps=time)
                broker_clock.sleep.side_effect = KeyboardInterrupt
                with patch.object(execution, "time", broker_clock):
                    try:
                        execution.run(
                            folder, policy, True, intraday=True, verify_every=300, strict=True
                        )
                    except KeyboardInterrupt:
                        pass
                if index[0] == 210:
                    stopped[0] = True
                else:
                    publish()

            clock.sleep.side_effect = idle
            with patch.object(decision, "time", clock), redirect_stdout(StringIO()):
                decision._consume(plan, replay, db, follow=True, stopped=lambda: stopped[0])
            end = datetime.fromtimestamp(moment[0] // feed.NS, timezone.utc) + timedelta(seconds=1)
            days = [{"day": "2025-11-28", "expected": 210, "orders": 0}]
            errors = set()
            unknown = set()
            data, _ = pa.ledger_summary(
                folder,
                end - timedelta(days=1),
                end,
                dict(pt.DEFAULTS, paper_trial=True),
                days,
                {"2025-11-28": 780},
                errors,
                unknown,
            )
            result = data["orders"]
            assert data["frames"]["committed"] == 210 and result["unchanged"] == 206
            assert (
                not errors
                and not unknown
                and result["verified_buy"] >= 1
                and result["verified_sell"] >= 1
            )
            assert len(sides) == result["full"] and days[0]["input"] == 210
            from paper_observation import verify
            verify(folder, receipts, moment[0] // 1_000_000, SYMBOL, ACCOUNT, pos[0])
            checks, _ = pt.ledger_checks(folder, pt.DEFAULTS, moment[0] + pt.NS)
            assert checks["executor"]["state"] == checks["decision"]["state"] == "failed"
            assert checks["binding"]["state"] == checks["pending"]["state"] == "ok"
            print(
                "PASS 210 closed minutes through Paper SDK, bilateral receipts, monthly reader and stop detection"
            )
    finally:
        fixture.doCleanups()


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--release", required=True, type=Path)
    release = parser.parse_args().release.resolve(strict=True)
    verify_release(release)
    with (
        patch.object(socket.socket, "connect", disabled),
        patch.object(socket, "create_connection", disabled),
    ):
        run(release, Path(__file__).resolve().parents[1] / "finance/tests")
        from paper_strategy_bridge import check

        check(release)
