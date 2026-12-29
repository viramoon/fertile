"""Offline holder actions and supplier independence. No external processes."""

from contextlib import closing
from itertools import product
import json
from pathlib import Path
import sys
import sqlite3
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parent))
import production_test as base
import production_market as market
import production_policy as policy
from host_config import Refused, read, write

ROSTER = "EXAMPLE,XNYS,etf,2025-01-01,,1735690000000000000,d1"
GRANT = dict(
    databento=True,
    eq_mini=True,
    eq_archive=True,
    eq_live=True,
    eq_definitions=ROSTER,
    references_only=True,
)
WINDOW = dict(
    start="2025-07-03",
    end="2025-07-03",
    asset="equity",
    use="history",
    symbol="EXAMPLE",
)


class Sources(unittest.TestCase):
    setUp = base.Production.setUp
    invoke = base.Production.invoke
    policy = base.Production.policy
    remote = base.Production.remote
    accounts = base.Production.accounts
    update = base.Production.update

    def query(self, **kw):
        return self.app.dispatch(
            "market-availability", {**WINDOW, **kw}, self.cfg.revision(), self.session
        )["availability"]

    @patch("production_market.market_day", return_value=market.date(2025, 7, 3))
    def test_delisting_precedes_membership_check(self, _):
        self.remote()
        revision = "EXAMPLE,XNYS,etf,2025-01-01,2025-06-30,1751328000000000000,d2"
        relist = "EXAMPLE,XNAS,stock,2025-07-03,,1751414400000000000,d3"
        rows = market.definitions("\n".join([revision, ROSTER, relist]))
        self.assertEqual(market.visible_definitions(rows, 1751327999999999999), [ROSTER.split(",")])
        self.assertEqual(market.visible_definitions(rows, 1751328000000000000), [revision.split(",")])
        self.assertEqual(market.live_symbols(rows), ["EXAMPLE"])
        self.invoke("databento", value="fixture-api-key")
        cfg = dict(GRANT, eq_definitions=ROSTER + "\n" + revision)
        with self.assertRaises(Refused):
            self.policy(**cfg)
        cfg["eq_definitions"] += "\n" + ROSTER.replace("EXAMPLE", "VALID")
        self.policy(**cfg)
        self.assertEqual(self.query(use="live")[0]["reason"], "outside_scope")
        self.assertEqual(market.live_symbols(market.definitions(cfg["eq_definitions"])), ["VALID"])

    def test_without_connections_read_only_and_holder_only(self):
        before = self.cfg.revision()
        with patch("production_service.subprocess.Popen") as spawn:
            items = self.query(symbol="AAPL")
            self.assertEqual(items[0]["source"], "Databento EQUS.MINI")
            self.assertEqual(items[-1]["source"], "ThetaData Options Pro")
            self.assertEqual({x["reason"] for x in items}, {"unconfigured"})
            self.assertEqual(self.query(use="live")[1]["reason"], "unsupported")
            self.assertEqual(self.query(use="snapshot")[-1]["reason"], "unsupported")
            spawn.assert_not_called()
        self.assertEqual(before, self.cfg.revision())
        with self.assertRaises(Refused):
            self.app.dispatch("market-availability", WINDOW, before, "outsider")
        for values in (
            dict(symbol="../"),
            dict(start="2023-01-01"),
            dict(use="orders"),
        ):
            with self.assertRaises(Refused):
                self.query(**values)

    def test_credential_rotation_expiry_and_ledger_evidence(self):
        self.assertRaises(Refused, self.invoke, "databento", value="two\nlines")
        for key in ("example-api-key", "new-example-key"):
            state = self.invoke("databento", value=key)
            self.assertNotIn(key, json.dumps(state))
            self.assertTrue(state["databento"])
            self.assertEqual(self.cfg.export()["databento"], key)
            self.assertEqual(self.cfg.databento.stat().st_mode & 0o777, 0o600)
        self.assertEqual(self.query()[0]["reason"], "not_entitled")
        self.remote()
        self.policy(**GRANT, eq_start="2025-01-01", eq_unmetered=True, eq_summary=True)
        self.assertEqual(self.query(symbol="OTHER")[0]["reason"], "outside_scope")
        self.assertEqual(self.query()[0]["reason"], "offline")
        self.assertEqual(self.query(use="live")[0]["reason"], "unknown")
        self.owner.source_states = {"databento": "running"}
        today = str(market.market_day())
        self.assertEqual(self.query(start=today, end=today)[1]["reason"], "unpublished")
        self.assertEqual(self.query(use="snapshot")[0]["reason"], "not_entitled")
        path = self.owner.ledger / "databento-v1.sqlite"
        with closing(sqlite3.connect(path)) as db:
            db.execute("CREATE TABLE received(feed,day,symbol,actual,expected,archive)")
            db.execute(
                "INSERT INTO received VALUES(?, '2025-07-03','EXAMPLE',1,210,NULL)",
                (market.feed_id(policy.current(self.cfg), "mini"),),
            )
            db.commit()
            self.assertEqual(self.query()[0]["reason"], "missing")
            db.execute("UPDATE received SET actual=210")
            db.commit()
            self.assertEqual(self.query()[0]["reason"], "observed")
            self.assertEqual(self.query(use="live")[0]["reason"], "observed_only")
            self.assertEqual(self.query()[1]["reason"], "missing")
        with patch(
            "production_market.market_day", return_value=market.day("2024-12-31")
        ):
            cfg = policy.current(self.cfg)
            private = policy.materialize(self.cfg, cfg)
            self.assertNotIn("live", json.loads(read(private / "equities.json")))

    def test_all_eight_source_combinations(self):
        self.remote()
        self.accounts()
        self.invoke("databento", value="example-private")
        self.owner.gateway_status = "running"
        with closing(sqlite3.connect(self.owner.ledger / "minutes-v1.sqlite")) as db:
            db.execute("CREATE TABLE handoff (id INTEGER, ib_license TEXT)")
            db.execute("INSERT INTO handoff VALUES(1, 'private-underlying')")
            db.commit()
        for ib, theta, eq in product([False, True], repeat=3):
            with self.subTest(ib=ib, theta=theta, eq=eq):
                self.policy(
                    **{**GRANT, "databento": eq},
                    ib=ib,
                    indexes=["SPX"] if ib else [],
                    theta="pro" if theta else "off",
                )
                cfg = policy.current(self.cfg)
                private = policy.materialize(self.cfg, cfg)
                self.assertEqual((private / "equities.json").exists(), eq)
                with (
                    patch("production_market.supported", return_value=True),
                    patch.object(self.owner, "job", return_value="running") as job,
                    patch.object(self.owner, "done", return_value=True),
                    patch.object(self.owner, "radar", return_value="running") as radar,
                    patch("production_service.listening", return_value=True),
                ):
                    self.owner.schedule(
                        cfg, private, policy.cache_directory(self.cfg, cfg)
                    )
                jobs = {call.args[0]: call for call in job.call_args_list}
                self.assertEqual("equities" in jobs, eq)
                self.assertEqual("universe" in jobs, ib)
                self.assertEqual("ib" in radar.call_args.args[0], ib)
                self.assertEqual((private / "options.json").exists(), theta)
                self.assertEqual("theta" in radar.call_args.args[0], theta)
                if eq:
                    self.assertNotIn("example-private", str(jobs["equities"]))
                    self.assertNotIn(
                        "IB_GATEWAY_ADDRESS", jobs["equities"].kwargs["env"]
                    )
                    self.assertEqual(
                        json.loads(read(private / "equities.json"))["live"]["symbols"],
                        ["EXAMPLE"],
                    )

    def test_history_signal_is_inherited_without_research_or_archiving(self):
        import production_backfill as health
        from production_service import Production

        self.accounts()
        self.policy(ib=True, indexes=["SPX"], theta="pro")
        release = self.root / "candidate"
        module = release / "finance/python/fertile_finance/data_layer/backfill.py"
        module.parent.mkdir(parents=True)
        module.touch()
        self.app.strategy.release = release
        owner = Production(self.app)
        self.addCleanup(owner.close)
        self.assertTrue(owner.unified)
        private = policy.materialize(self.cfg, policy.current(self.cfg))
        cache = policy.cache_directory(self.cfg, policy.current(self.cfg))
        owner.jobs["terminal"] = base.service.Job("terminal")
        owner.gateway_status = "running"
        owner.gateway_observed = base.service.time.monotonic()
        (owner.ledger / "minutes-v1.sqlite").touch()
        (owner.ledger / "tape-v1.sqlite").touch()
        with (
            patch.object(owner, "job", return_value="running") as job,
            patch.object(owner, "done", return_value=True),
            patch("production_service.listening", return_value=True),
            patch.object(Path, "is_socket", return_value=True),
            patch.object(health, "option_pressure", return_value=(True, False)) as pressure,
            patch.object(owner.backfill, "sample") as sample,
            patch.object(owner, "research", return_value="disabled"),
        ):
            for enabled in (False, True):
                cfg = dict(policy.current(self.cfg), drive_colab_enabled=enabled)
                owner.schedule(cfg, private, cache)
                calls = {call.args[0]: call for call in job.call_args_list}
                for name in ("radar", "options", "snapshots"):
                    self.assertEqual(
                        calls[name].kwargs["env"]["FINANCE_BACKFILL_HEALTH"], str(owner.backfill.path)
                    )
                self.assertEqual(sample.call_args.kwargs, dict(
                    ibkr=True, theta=True, databento=False, realtime=True
                ))
            pressure.return_value = (True, True)
            owner.schedule(cfg, private, cache)
            self.assertFalse(sample.call_args.kwargs["realtime"])
            pressure.return_value = (False, False)
            owner.schedule(cfg, private, cache)
            self.assertFalse(sample.call_args.kwargs["theta"])
            self.assertTrue(sample.call_args.kwargs["ibkr"])
            self.assertTrue(sample.call_args.kwargs["realtime"])

    def test_equity_only_worker_receives_shared_path_and_closed_status(self):
        import production_backfill as health

        self.remote()
        self.invoke("databento", value="synthetic-private")
        self.policy(**GRANT, eq_start="2025-01-01", eq_unmetered=True)
        cfg = policy.current(self.cfg)
        owner = self.owner
        owner.unified = True
        private = policy.materialize(self.cfg, cfg)
        cache = policy.cache_directory(self.cfg, cfg)
        metrics = dict(cpu_bps=2000, load_bps=1000, memory=2**32, swap=0, disk=2**32,
                       cache_disk=2**32, io_ms=1, clock_error=0)
        with (
            patch("production_market.supported", return_value=True),
            patch.object(owner, "job", return_value="running") as job,
            patch.object(owner, "done", return_value=True),
            patch.object(health, "cpu_ticks", side_effect=[(0,)*8, (1,)*8]),
            patch.object(health, "measure", return_value=metrics),
        ):
            owner.schedule(cfg, private, cache)
            self.assertFalse(owner.backfill.path.exists())
            owner.backfill.next = 0
            owner.schedule(cfg, private, cache)
        calls = {call.args[0]: call for call in job.call_args_list}
        env = calls["equities"].kwargs["env"]
        self.assertEqual(env["FINANCE_BACKFILL_HEALTH"], str(owner.backfill.path))
        self.assertNotIn("IB_ALLOWED_ACCOUNT", env)
        self.assertNotIn("drive-colab", calls)
        sample = json.loads(read(owner.backfill.path))
        self.assertEqual(sample["schema"], "production-backfill.v2")
        self.assertTrue(sample["databento_ready"] and sample["realtime_ready"])
        self.assertFalse(sample["theta_ready"] or sample["ibkr_ready"])
        stamp = sample["observed"]
        receipt = owner.run / "history-slot/databento.json"
        write(receipt, policy.encode(dict(
            completed=7, last_success=stamp, observed=stamp, retry_at=0,
            reason="payment_required", provider_error="must-not-be-displayed",
        )))
        details = self.app.status()["production"]["history"]
        self.assertEqual(details["databento"], dict(
            reason="payment_required", completed=7, last_success=stamp, pending=None
        ))
        self.assertNotIn("must-not-be-displayed", str(details))
        self.assertNotIn("synthetic-private", str(details))
        wait = receipt.with_name("fred.waiting")
        write(wait, policy.encode({"observed": stamp}))
        self.assertEqual(self.app.status()["production"]["history"]["fred"]["reason"], "busy")
        write(wait, policy.encode({"observed": stamp - 11}))
        self.assertNotIn("fred", self.app.status()["production"]["history"])
        write(owner.backfill.path, policy.encode(dict(sample, realtime_ready=1)))
        self.assertEqual(self.app.status()["production"]["history"]["databento"]["reason"], "missing")

    def test_only_live_work_and_fresh_writer_signal_count_towards_pressure(self):
        import production_backfill as health
        import time

        path = self.owner.ledger / "options-v1.sqlite"
        with closing(sqlite3.connect(path)) as db:
            db.executescript("""
                CREATE TABLE option_health(id, updated_ns, pending);
                CREATE TABLE work(kind,state,next_ns);
                CREATE TABLE terminal_pause(id,until_ns);
            """)
            db.execute("INSERT INTO option_health VALUES(1,?,0)", (time.time_ns(),))
            db.executemany("INSERT INTO work VALUES(?, 'waiting', 0)", [("oi",)] * 51)
            db.commit()
            self.assertEqual(health.option_pressure(self.owner.ledger), (True, False))
            db.execute("UPDATE work SET kind='ohlc_live'")
            db.commit()
            self.assertEqual(health.option_pressure(self.owner.ledger), (True, True))
            db.execute("INSERT INTO terminal_pause VALUES(1,?)", (time.time_ns() + 60_000_000_000,))
            db.commit()
            self.assertEqual(health.option_pressure(self.owner.ledger), (False, False))
            db.execute("DELETE FROM terminal_pause")
            db.execute("UPDATE option_health SET updated_ns=0")
            db.commit()
            self.assertEqual(health.option_pressure(self.owner.ledger), (False, False))

    def test_unsupported_reference_version_cannot_trigger_gateway_login(self):
        self.accounts()
        self.policy(ib=True, indexes=["SPX"], references_only=True)
        self.owner.gateway_installed = True
        with (
            patch.object(self.app.gateway, "login") as login,
            patch("production_market.supported", return_value=False),
        ):
            self.assertFalse(self.owner.collect_ib())
            self.owner.monitor()
            login.assert_not_called()
            self.assertEqual(self.owner.gateway_status, "unconfigured")
        with patch("production_market.supported", return_value=True):
            self.assertTrue(self.owner.collect_ib())

    def test_snapshot_targets_match_existing_v4_consumer(self):
        self.remote()
        write(
            self.secrets / "research-dispatcher-rclone.conf",
            b"[research-dev]\nroot_folder_id = synthetic-dev\n"
            b"[research-in]\nroot_folder_id = synthetic-input\n"
            b"[research-out]\nroot_folder_id = synthetic-output\n",
        )
        before = self.cfg.revision()
        settings = dict(
            **GRANT, eq_cross_device=True, research_holdout="synthetic-holdout"
        )
        for enabled in (True, False):
            with self.assertRaisesRegex(Refused, "drive_folder"):
                self.policy(
                    **settings,
                    research_snapshot=enabled,
                    research_dev="unrelated-bucket",
                )
            self.assertEqual(self.cfg.revision(), before)
        self.policy(**settings, research_snapshot=True, research_dev="synthetic-dev")
        private = policy.materialize(self.cfg, policy.current(self.cfg))
        spec = json.loads(read(private / "research-snapshot.json"))
        self.assertEqual(spec["dev_folder_id"], "synthetic-dev")
        self.assertEqual(list(spec["sources"]), ["databento"])

    def test_locked_version_scope_and_approval(self):
        self.remote()
        self.invoke("databento", value="example-private")
        for bad in (
            dict(eq_archive=False),
            dict(eq_mini=False),
            dict(eq_start="2025-01-01"),
            dict(eq_definitions=ROSTER.replace("EXAMPLE", "SPX")),
            dict(eq_definitions=""),
            dict(eq_hosted_colab=True),
        ):
            with self.assertRaises(Refused):
                self.policy(**{**GRANT, **bad})
        self.policy(**GRANT, eq_start="2025-01-01", eq_unmetered=True)
        cfg = policy.current(self.cfg)
        private = policy.materialize(self.cfg, cfg)
        with patch("production_market.supported", return_value=False):
            self.assertEqual(market.schedule(self.owner, cfg, private), "version")
        with closing(sqlite3.connect(self.owner.ledger / "databento-v1.sqlite")) as db:
            db.execute(
                "CREATE TABLE definitions(symbol,venue,asset,since,until_day,available,version)"
            )
            db.execute(
                "INSERT INTO definitions VALUES('OTHER','XNYS','etf','2025-01-01','9999-12-31',1,'d1')"
            )
            db.commit()
        with patch("production_market.supported", return_value=True):
            self.assertEqual(market.schedule(self.owner, cfg, private), "scope_changed")

    def test_quiet_reference_day_does_not_hide_receipts_or_other_gaps(self):
        self.accounts()
        self.policy(ib=True, indexes=["SPX"])
        self.owner.source_states = {"ib": "running"}
        def check_range(reason, start="2025-07-02", latest=None):
            item = self.query(asset="reference", symbol="SPX", start=start)[0]
            self.assertEqual((item["reason"], item["latest"]), (reason, latest))

        with closing(sqlite3.connect(self.owner.ledger / "minutes-v1.sqlite")) as db:
            db.execute("CREATE TABLE jobs(day,symbol,source,actual,expected,cause)")
            db.execute("INSERT INTO jobs VALUES('2025-07-03','SPX','ibkr',0,210,'no_trade_confirmed')")
            db.commit()
            check_range("no_trade", start="2025-07-03")
            check_range("quiet_days")
            db.execute("INSERT INTO jobs VALUES('2025-07-02','SPX','ibkr',0,390,'gap')")
            db.commit()
            check_range("missing")
            db.execute("UPDATE jobs SET actual=390, cause=NULL WHERE day='2025-07-02'")
            db.commit()
            check_range("observed", latest="2025-07-02")
            db.execute("UPDATE jobs SET actual=1 WHERE day='2025-07-03'")
            db.commit()
            check_range("unknown", latest="2025-07-03")

    def test_separate_reference_and_chain_evidence(self):
        self.accounts()
        self.policy(ib=True, indexes=["SPX"], theta="pro")
        self.owner.source_states = {"theta": "running", "ib": "running"}
        with closing(
            sqlite3.connect(self.owner.ledger / "option-days-v1.sqlite")
        ) as db:
            db.execute("CREATE TABLE snapshots(day,root,chain_count,chain_ns)")
            db.execute("INSERT INTO snapshots VALUES('2025-07-03','EXAMPLE',2,100)")
            db.commit()
        self.assertEqual(self.query()[-1]["reason"], "observed")
        self.assertEqual(self.query(symbol="OTHER")[-1]["reason"], "missing")
        self.assertEqual(self.query(asset="reference")[0]["reason"], "outside_scope")
        with closing(sqlite3.connect(self.owner.ledger / "minutes-v1.sqlite")) as db:
            db.execute("CREATE TABLE jobs(day,symbol,source,actual,expected,cause)")
            db.execute(
                "INSERT INTO jobs VALUES('2025-07-03','SPX','ibkr',0,210,'not_entitled')"
            )
            db.commit()
        self.assertEqual(
            self.query(asset="reference", symbol="SPX")[0]["reason"], "not_entitled"
        )


if __name__ == "__main__":
    unittest.main()
