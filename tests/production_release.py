"""Check the installed Finance readers against real generated setup inputs, offline."""

from datetime import date
from io import StringIO
import json
import os
from pathlib import Path
import subprocess
import sys
from tempfile import TemporaryDirectory
import threading
from unittest.mock import patch


def browser(app, key):
    from host_setup import Server
    from host_holder import holder_service

    with (
        Server(app, 0) as server,
        holder_service(app),
        patch("host_smtp.send_test", return_value="accepted") as relay,
    ):
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
            subprocess.run(
                ["node", Path(__file__).with_name("production-role-browser.mjs")],
                input=json.dumps(dict(port=server.server_port, key=key,
                                      holder=str(app.root / "run/production/holder.sock"))),
                text=True,
                timeout=60,
                check=True,
            )
            relay.assert_called_once()
            assert not app.config.smtp.exists() and not app.mail.env.exists()
        finally:
            server.shutdown()
            thread.join(timeout=5)


def exercise(release, root):
    sys.path[:0] = [str(release / "fertile/scripts"), str(release / "finance/python")]
    from host_config import initialize, write, admin_token
    from host_setup import Console
    import production_policy as policy
    from production_jobs import contracts
    from fertile_finance.data_layer.option_history.store import Settings
    from fertile_finance.data_layer.history_archive import History
    from fertile_finance.data_layer.macro_archive import MacroArchive
    from fertile_finance.data_layer.ingest_minutes import initialize as init_ledger
    from fertile_finance.data_layer.ingest_universe import listing

    for name in ("run", "config", "cache", "data/replay"):
        (root / name).mkdir(parents=True)
    (root / "config/runtime.env").write_text(
        "FERTILE_MARKET_SOURCE=replay\nFERTILE_ENABLE_STRATEGY_SYNC=0\n"
    )
    (root / "run/control.lock").touch(mode=0o600)
    (root / "secrets").mkdir(mode=0o700)
    initialize(root / "secrets", "production", StringIO())
    app = Console(root, release)
    cfg = app.config
    key = admin_token(cfg.directory)
    browser(app, key)
    session = app.authenticate("login", key)

    def save(name, value):
        app.dispatch(name, {"value": value}, cfg.revision(), session)

    write(
        app.drive.path,
        b'[setup]\ntype = drive\nroot_folder_id = test-folder-only\ntoken = {"access_token":"example","refresh_token":"synthetic"}\n',
    )
    account = "DU" + str(1324)
    save("ibkr", dict(mode="paper", account=account, username="synthetic", password="synthetic"))
    save("theta", "synthetic-only")
    members = {"TEST": listing("TEST", "NYSE", "stock")}
    init_ledger(
        root / "data/market-radar",
        members,
        "a" * 64,
        date(2007, 1, 1),
        "private-underlying",
        files=[],
        seed_license=None,
        price_format=None,
        no_seed=True,
    )
    contracts(root)
    vx = json.loads((root / "run/production/vx.json").read_bytes())
    assert vx
    for tier, start in policy.START.items():
        values = dict(
            policy.DEFAULT,
            ib=True,
            theta=tier,
            indexes=list(policy.INDEXES),
            vx=True,
            archive_ib=True,
            archive_theta=True,
            primary="folder-synthetic-test",
            backup="backup-synthetic-test",
            macro_source="synthetic",
            macro_license="approved",
            macro_until="2099-12-31",
        )
        # This rehearsal does not depend on a system rclone or any network access.
        with (
            patch("production_restore.empty_folders"),
            patch("production_policy.subprocess.run") as fake,
        ):
            fake.return_value.stdout = b"a" * 45
            save("production", values)
        record = policy.current(cfg)
        private = policy.materialize(cfg, record)
        opts = Settings.load(private / "options.json")
        assert str(opts.history_start) == start
        assert opts.trade_quotes == opts.daily_greeks == (tier != "value")
        assert opts.minutes == (tier == "pro")
        assert len(History(private / "history.json").series) == 7
        assert MacroArchive(private / "macro.json").source("events") == "synthetic"
        for ib, theta in ((True, False), (False, True), (True, True)):
            write(private / "radar.json", policy.encode(policy.radar(record, ib, theta, vx)))
            env = dict(
                app.production.env,
                IB_ALLOWED_ACCOUNT=account,
                IB_ACCOUNT_MODE="paper",
                IB_GATEWAY_ADDRESS="127.0.0.1:4002",
                FINANCE_MARKET_RADAR_FILE=str(private / "radar.json"),
            )
            subprocess.run(
                [release / "bin/finance-api", "check-market-radar"], env=env, check=True, timeout=20
            )
    assert not app.strategy.children and not app.gateway.processes
    print(
        "PASS release policy, no seed ledger, CFE contracts, three options tiers and dual archive inputs"
    )


if __name__ == "__main__":
    os.umask(0o077)
    release = Path(sys.argv[1]).resolve(strict=True)
    with TemporaryDirectory(prefix="production-drill.") as temp:
        root = Path(temp).resolve()
        with patch.dict(
            os.environ,
            FERTILE_ROOT=str(root),
            FERTILE_DATA_ROOT=str(root / "data"),
            FERTILE_RESEARCH_ROOT=str(root / "data/research"),
        ):
            exercise(release, root)
