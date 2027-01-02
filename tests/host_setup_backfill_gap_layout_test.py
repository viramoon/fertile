"""Regression suite for #309: backfill progress layout, unified 3-source status,
smart last completed US trading day default, three-state read-only gap classification,
storage reclaimable cache budget & per-source main-disk sync/backup status.
"""

from contextlib import closing
from datetime import datetime
from pathlib import Path
import sqlite3
import subprocess
import sys
import unittest
from unittest.mock import patch
from zoneinfo import ZoneInfo

REPO = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO / "scripts"))
sys.path.insert(0, str(REPO / "tests"))

import production_market as market  # noqa: E402
import production_policy as policy  # noqa: E402
import production_test as base  # noqa: E402

NY = ZoneInfo("America/New_York")
ROSTER = "EXAMPLE,XNYS,etf,2025-01-01,,1751500000000000000,d1"
GRANT = dict(
    databento=True,
    eq_archive=True,
    eq_mini=True,
    eq_live=True,
    eq_cross_device=True,
    eq_definitions=ROSTER,
)


class BackfillGapLayoutTests(unittest.TestCase):
    setUp = base.Production.setUp
    invoke = base.Production.invoke
    policy = base.Production.policy
    remote = base.Production.remote
    update = base.Production.update

    def query(self, **kw):
        window = dict(
            symbol="EXAMPLE",
            start="2025-07-03",
            end="2025-07-03",
            asset="equity",
            use="history",
        )
        return self.app.dispatch(
            "market-availability", {**window, **kw}, self.cfg.revision(), self.session
        )["availability"]

    def test_last_completed_trading_day_handles_weekend_holiday_premarket_intraday_and_close(self):
        # Saturday -> rolls back to Friday
        sat = market.last_completed_trading_day(datetime(2026, 7, 11, 11, 0, tzinfo=NY))
        self.assertEqual(sat["day"], "2026-07-10")
        self.assertEqual(sat["timezone"], "America/New_York")
        self.assertTrue(sat["market_closed"])
        self.assertEqual(sat["reason_code"], "weekend")
        self.assertIn("周末休市", sat["reason"])

        # Sunday -> rolls back to Friday
        sun = market.last_completed_trading_day(datetime(2026, 7, 12, 18, 0, tzinfo=NY))
        self.assertEqual(sun["day"], "2026-07-10")
        self.assertTrue(sun["market_closed"])
        self.assertEqual(sun["reason_code"], "weekend")

        # Monday pre-market (08:45 NY) -> rolls back to Friday
        pre = market.last_completed_trading_day(datetime(2026, 7, 13, 8, 45, tzinfo=NY))
        self.assertEqual(pre["day"], "2026-07-10")
        self.assertTrue(pre["market_closed"])
        self.assertEqual(pre["reason_code"], "pre_market")
        self.assertIn("盘前", pre["reason"])

        # Monday intraday (11:30 NY, before 16:00 close) -> rolls back to Friday
        intra = market.last_completed_trading_day(datetime(2026, 7, 13, 11, 30, tzinfo=NY))
        self.assertEqual(intra["day"], "2026-07-10")
        self.assertTrue(intra["market_closed"])
        self.assertEqual(intra["reason_code"], "intraday")
        self.assertIn("盘中尚未收盘", intra["reason"])

        # Monday after close (16:05 NY) -> stays Monday
        after = market.last_completed_trading_day(datetime(2026, 7, 13, 16, 5, tzinfo=NY))
        self.assertEqual(after["day"], "2026-07-13")
        self.assertFalse(after["market_closed"])
        self.assertEqual(after["reason_code"], "completed_today")

        # NYSE Holiday: Independence Day observed Friday 2026-07-03 -> rolls back to Thursday 2026-07-02
        hol = market.last_completed_trading_day(datetime(2026, 7, 3, 17, 0, tzinfo=NY))
        self.assertEqual(hol["day"], "2026-07-02")
        self.assertTrue(hol["market_closed"])
        self.assertEqual(hol["reason_code"], "holiday")
        self.assertIn("休市日", hol["reason"])

        # Good Friday 2026-04-03 -> rolls back to Thursday 2026-04-02
        gf = market.last_completed_trading_day(datetime(2026, 4, 3, 17, 0, tzinfo=NY))
        self.assertEqual(gf["day"], "2026-04-02")
        self.assertEqual(gf["reason_code"], "holiday")

    def test_availability_three_state_gap_classification_and_read_only_guarantee(self):
        before_rev = self.cfg.revision()
        with patch("production_service.subprocess.Popen") as spawn:
            # 1) No credentials -> 本机无记录 (never claims no-gap)
            unconf = self.query(symbol="AAPL")
            self.assertEqual({item["gap_state"] for item in unconf}, {"no_local_record"})
            self.assertEqual({item["gap_label"] for item in unconf}, {"本机无记录"})

            # 2) Credentials saved, collection OFF -> not_entitled -> 本机无记录
            self.invoke("databento", value="fixture-api-key")
            self.invoke("theta", value="fixture-theta-key")
            saved_off = self.query(symbol="EXAMPLE")
            self.assertEqual(saved_off[0]["reason"], "not_entitled")
            self.assertEqual(saved_off[0]["gap_state"], "no_local_record")
            self.assertEqual(saved_off[0]["gap_label"], "本机无记录")

            # 3) Enabled + running, ledger exists with 0 rows for symbol/day -> 本机无记录
            self.remote()
            self.policy(**GRANT, eq_start="2025-01-01", eq_unmetered=True)
            cfg = policy.current(self.cfg)
            self.owner.source_states = {"databento": "running"}
            path = self.owner.ledger / "databento-v1.sqlite"
            with closing(sqlite3.connect(path)) as db:
                db.execute("""CREATE TABLE received (
                    feed TEXT, day TEXT, symbol TEXT, venue TEXT, asset TEXT, definition TEXT,
                    instrument INTEGER, expected INTEGER, bound_ns INTEGER, actual INTEGER DEFAULT 0,
                    archive TEXT, PRIMARY KEY(feed,day,symbol)) WITHOUT ROWID""")
                db.commit()
                empty_rows = self.query(symbol="EXAMPLE")
                self.assertEqual(empty_rows[0]["reason"], "missing")
                self.assertEqual(empty_rows[0]["gap_state"], "no_local_record")
                self.assertEqual(empty_rows[0]["gap_label"], "本机无记录")

                # 4) Ledger has partial row (actual < expected) -> 确认缺口
                db.execute(
                    """INSERT INTO received VALUES(
                        ?, '2025-07-03', 'EXAMPLE', 'XNYS', 'etf', 'd1', 1, 210, 1751580000000000000, 100, NULL
                    )""",
                    (market.feed_id(cfg, "mini"),),
                )
                db.commit()
                partial = self.query(symbol="EXAMPLE")
                self.assertEqual(partial[0]["reason"], "missing")
                self.assertEqual(partial[0]["gap_state"], "confirmed_gap")
                self.assertEqual(partial[0]["gap_label"], "确认缺口")

                # 5) Ledger has complete local receipt -> 远端尚未核验 (read-only lookup never connects to Drive)
                db.execute("UPDATE received SET actual=210")
                db.commit()
                observed = self.query(symbol="EXAMPLE")
                self.assertEqual(observed[0]["reason"], "observed")
                self.assertEqual(observed[0]["gap_state"], "remote_unverified")
                self.assertEqual(observed[0]["gap_label"], "远端尚未核验")
                self.assertEqual(observed[0]["latest"], "2025-07-03")
            spawn.assert_not_called()
        # Lookup queries themselves did not mutate config beyond our explicit setup calls
        self.assertNotEqual(before_rev, self.cfg.revision())
        after_rev = self.cfg.revision()
        self.query(symbol="EXAMPLE")
        self.assertEqual(after_rev, self.cfg.revision())

    def test_summary_exposes_default_query_window_and_storage_per_source_sync_status(self):
        # Default 32 GiB reclaimable disk cache budget and all sources disabled
        summary = self.owner.summary()
        win = summary["default_query_window"]
        self.assertEqual(win["timezone"], "America/New_York")
        self.assertRegex(win["day"], r"^\d{4}-\d{2}-\d{2}$")
        self.assertTrue(win["reason"])

        st = summary["storage_status"]
        self.assertEqual(st["cache_budget_gib"], 32)
        self.assertEqual(st["cache_budget_scope"], "reclaimable_disk_cache")
        self.assertEqual(
            [row["source"] for row in st["sources"]], ["databento", "ibkr", "thetadata"]
        )
        self.assertTrue(all(row["sync_state"] == "collection_disabled" for row in st["sources"]))
        self.assertTrue(all(row["backup_state"] == "collection_disabled" for row in st["sources"]))

        # Enable Databento with 64 GiB budget + IBKR without archive + ThetaData disabled
        self.remote()
        self.invoke("databento", value="fixture-api-key")
        self.policy(
            **GRANT,
            eq_start="2025-01-01",
            eq_unmetered=True,
            ib=True,
            archive_ib=False,
            indexes=["SPX"],
            budget_gib=64,
        )
        self.owner.source_states = {"databento": "running", "ib": "running", "archive": "running"}
        self.owner.detail = {
            "coverage": [
                {"product": "databento", "completed": 10, "pending": 0, "archived": 10},
            ]
        }
        updated = self.owner.summary()
        st2 = updated["storage_status"]
        self.assertEqual(st2["cache_budget_gib"], 64)
        self.assertEqual(
            [row["source"] for row in st2["sources"]], ["databento", "ibkr", "thetadata"]
        )
        by_src = {row["source"]: row for row in st2["sources"]}
        self.assertEqual(by_src["databento"]["sync_state"], "verified")
        self.assertEqual(by_src["databento"]["backup_state"], "recoverable")
        self.assertEqual(by_src["databento"]["archived"], 10)
        self.assertEqual(by_src["ibkr"]["sync_state"], "archive_disabled")
        self.assertEqual(by_src["ibkr"]["backup_state"], "archive_disabled")
        self.assertEqual(by_src["thetadata"]["sync_state"], "collection_disabled")
        self.assertEqual(by_src["thetadata"]["backup_state"], "collection_disabled")

    def test_js_backfill_gap_layout_regression_suite(self):
        result = subprocess.run(
            ["node", str(REPO / "tests/host_setup_backfill_gap_layout_js_test.mjs")],
            capture_output=True,
            text=True,
            check=False,
        )
        self.assertEqual(
            result.returncode,
            0,
            msg=f"JS test failed:\nSTDOUT:\n{result.stdout}\nSTDERR:\n{result.stderr}",
        )
        self.assertIn("PASS #309", result.stdout)


if __name__ == "__main__":
    unittest.main()
