"""Exercise the Web binding path, native planner and both isolated execution CLIs offline."""

from contextlib import ExitStack
import json
import os
from pathlib import Path
import subprocess
import secrets
import threading
import sys
from tempfile import TemporaryDirectory
from unittest.mock import patch


def browser(base, release, summary):
    from host_setup import Console, Server
    from host_config import write

    (base / "run").mkdir()
    (base / "run/control.lock").touch(mode=0o600)
    key = secrets.token_urlsafe(36)
    write(base / "secrets/web.env", ("WEB_ADMIN_TOKEN=" + key + "\n").encode())
    write(base / "secrets/host-setup.enabled", b"primary-v1\n")
    app = Console(base, release)
    with Server(app, 0) as server:
        worker = threading.Thread(target=server.serve_forever, daemon=True)
        worker.start()
        try:
            subprocess.run(
                ["node", Path(__file__).with_name("host-setup-browser.mjs")],
                input=json.dumps(
                    dict(
                        key=key,
                        port=server.server_port,
                        digest=summary["plan"],
                        target=summary["target"],
                    )
                ),
                text=True,
                timeout=75,
                check=True,
            )
        finally:
            server.shutdown()
            worker.join(timeout=5)


def main(release, sdk):
    repo = Path(__file__).resolve().parents[1]
    sys.path[:0] = [
        str(release / "fertile/scripts"),
        str(release / "finance/python"),
        str(repo / "finance/tests"),
        str(repo / "tests"),
    ]
    from host_config import Config, Refused
    from host_strategy import Strategy
    from legacy_binding import select
    from test_minute_roles import RoleTests, encoded, template, library

    with ExitStack() as stack:
        base = Path(stack.enter_context(TemporaryDirectory())).resolve()
        (base / "config").mkdir()
        (base / "config/runtime.env").write_text("FERTILE_MARKET_SOURCE=replay\n")
        (base / "data/replay").mkdir(parents=True)
        config = Config(base)
        strategy = Strategy(config, release)
        fixture = RoleTests()
        fixture.setUp()
        stack.callback(fixture.doCleanups)
        stack.enter_context(
            patch.dict(
                os.environ,
                FINANCE_STRATEGY_BIN=str(release / "bin/finance-strategy"),
                FERTILE_DATA_ROOT=str(base / "data"),
            )
        )
        number = str(94500 + 32)
        config.save(
            {
                "ibkr": dict(
                    mode="paper",
                    account="DU" + number,
                    username="synthetic",
                    password="example",
                )
            }
        )
        strategy.configure_source(True)
        assert strategy.data == base / "data" and strategy.source == "ib"
        doc = template()
        doc["evidence"]["backtests"][0]["kind"] = "historical"
        binding = fixture.register(doc)
        library.sync(fixture.drive)
        inputs = dict(
            binding=encoded(binding).decode(),
            asset="etf",
            grant=json.dumps(
                dict(
                    source="ibkr",
                    product="underlying",
                    license="synthetic",
                    display_live=True,
                    derive_non_display=True,
                    record_local=True,
                    backup_personal_drive=False,
                )
            ),
            policy="",
        )
        try:
            select(
                strategy, dict(inputs, binding=encoded(dict(binding, backtest_id=None)).decode())
            )
        except Refused as exc:
            assert str(exc) == "plan"
        else:
            raise AssertionError("experimental binding accepted")
        try:
            select(strategy, dict(inputs, grant="{}"))
        except Refused as exc:
            assert str(exc) == "grant"
        else:
            raise AssertionError("empty data permission accepted")
        select(strategy, inputs)
        summary = strategy.summary()
        assert (
            summary["target"] == binding["instruments"]["target"]
            and not summary["limits"]
        )
        policy = dict(
            plan_sha256=summary["plan"],
            contracts={summary["target"]: 37},
            max_shares=3,
            max_signal_age_seconds=90,
            max_order_usd="50.01",
            max_session_buys=1,
            max_session_buy_usd="50.03",
            max_deviation_bps=30,
        )
        select(strategy, dict(inputs, policy=json.dumps(policy)))
        assert strategy.summary()["limits"]["max_order_usd"] == "50.01"
        _, directory = strategy.selection()
        for live in (False, True):
            if live:
                name = "finance-execute-live"
                extras = []
                env = dict(
                    IB_LIVE_GATEWAY_ADDRESS="127.0.0.1:4004",
                    IB_ACCOUNT_MODE="live",
                    IB_ALLOWED_ACCOUNT="U" + number,
                )
            else:
                name = "finance-execute"
                extras = ["--mode", "paper"]
                env = dict(
                    IB_PAPER_GATEWAY_ADDRESS="127.0.0.1:4003",
                    IB_ACCOUNT_MODE="paper",
                    IB_ALLOWED_ACCOUNT="DU" + number,
                )
            result = subprocess.run(
                [
                    strategy.bin / name,
                    *extras,
                    "--minute-plan",
                    directory / "plan.json",
                    "--policy",
                    directory / "policy.json",
                    "--check",
                ],
                env=dict(strategy.env, **env, FINANCE_EXECUTION_PYTHON=str(sdk)),
                stdin=subprocess.DEVNULL,
                stdout=subprocess.PIPE,
                check=True,
                timeout=30,
            )
            report = json.loads(result.stdout)
            assert report["minute_plan"] == "verified" and report["orders"] == 0
        browser(base, release, summary)
        assert not (strategy.data / "finance-state/decisions").exists()
        print(
            "PASS verified Web binding and offline Paper/Live checks without an account connection or ledger"
        )


if __name__ == "__main__":
    main(Path(sys.argv[1]).resolve(), Path(sys.argv[2]).absolute())
