"""Offline checks for host reference settings and private weekly evidence."""

from datetime import date
from pathlib import Path
import sqlite3
import sys
import tempfile
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))
import production_policy as policy
import production_references as refs
import production_status as status
from host_config import Refused


class ReferenceTest(unittest.TestCase):
    def cfg(self, **settings):
        return {**policy.DEFAULT, "key": "", "password": "", "ib": True, **settings}

    def test_status_preserves_dated_euro_contract_gaps_only_on_the_ib_ledger(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "minutes-v1.sqlite"
            db = sqlite3.connect(path)
            try:
                db.execute(
                    "CREATE TABLE jobs(day, symbol, source, state, actual, archive)"
                )
                db.executemany(
                    "INSERT INTO jobs VALUES ('2026-12-15', ?, 'ibkr', 'retry', 0, NULL)",
                    [
                        (s,)
                        for s in (
                            "6E-20270315",
                            "6E-20270229",
                            "6E-202703",
                            "6E-20270315.",
                            "6A-20270315",
                            "DU123456",
                            "U765432",
                            "TICK-NASD",
                        )
                    ],
                )
                db.execute("CREATE TABLE work(day, root, state)")
                db.execute(
                    "INSERT INTO work VALUES ('2026-12-15', '6E-20270315', 'retry')"
                )
                db.commit()
            finally:
                db.close()
            ib = status.coverage("ibkr", path, status.IB)
            self.assertEqual(ib["sample_gap_symbols"], ["6E-20270315", "TICK-NASD"])
            self.assertEqual(ib["gaps"], 8)
            self.assertNotIn(
                "sample_gap_symbols", status.coverage("theta", path, status.OPTIONS)
            )

    def test_old_host_cannot_start_an_unsupported_reference_gateway(self):
        sys.path.insert(0, str(Path(__file__).resolve().parent))
        from production_test import Production

        fixture = Production()
        self.addCleanup(fixture.doCleanups)
        fixture.setUp()
        fixture.accounts()
        fixture.policy(ib=True, indexes=["INDU"])
        fixture.owner.gateway_installed = True
        with (
            patch.object(fixture.owner, "supports_references", return_value=False),
            patch.object(fixture.app.gateway, "login") as login,
        ):
            fixture.owner.monitor()
            login.assert_not_called()
            self.assertEqual(fixture.owner.gateway_status, "unconfigured")

    def test_all_venues_and_expiry_boundary(self):
        symbols = [
            f"{root}-20300315"
            for root in "VX VXM ES NQ RTY SOFR 6E YM ZN ZB GC CL".split()
        ]
        cfg = self.cfg(indexes=list(refs.REFERENCES), vx=True, ib_futures=symbols)
        auto = {
            "VX-20300315": "2029-09-01",
            "VX-20291220": "2029-04-01",
            "VX-20300117": "2029-06-07",
        }
        with patch.object(refs, "market_day", return_value=date(2030, 1, 17)):
            policy.validate(cfg)
            settings = policy.radar(cfg, True, False, auto)
        self.assertEqual(len(refs.REFERENCES), 15)
        self.assertEqual(len(settings["core"]), 27)
        self.assertEqual(set(settings["core"]), set(symbols + list(refs.REFERENCES)))
        history = settings["ib"]["full_market"]["references"]
        self.assertEqual(set(history), set(settings["core"]) | set(auto))
        self.assertEqual(history["VX-20300315"], "2029-09-01")

    def test_capacity_counts_unique_live_only_and_rechecks_generated_dates(self):
        cfg = self.cfg(
            indexes=["INDU"],
            ib_lines=3,
            ib_reserve=1,
            ib_futures=["ES-20300315"],
            vx=True,
        )
        with patch.object(refs, "market_day", return_value=date(2030, 1, 17)):
            policy.validate(cfg)
            ok = policy.radar(cfg, True, False, {"VX-20300117": "2029-06-07"})
            self.assertEqual(ok["budget"], dict(lines=3, reserve=1))
            with self.assertRaisesRegex(Refused, "ib_capacity"):
                policy.radar(cfg, True, False, {"VX-20300220": "2029-06-07"})
            with self.assertRaisesRegex(Refused, "ib_capacity"):
                policy.validate({**cfg, "ib_lines": 2})

    def test_reject_unapproved_and_bad_dates_and_accept_legacy(self):
        for raw in [
            "MES-20301215",
            "6J-20290117",
            "ES-20290229",
            "CL",
            "VX-20300101Z",
            1,
        ]:
            with self.subTest(raw=raw), self.assertRaisesRegex(Refused, "ib_contract"):
                policy.validate(self.cfg(ib_futures=[raw]))
        for values in (
            dict(indexes=["IBM"]),
            dict(ib_lines=101),
            dict(ib_reserve=-1),
            dict(ib=False, ib_futures=["ES-20300315"]),
            dict(ib_lines=True),
        ):
            with self.assertRaises(Refused):
                policy.validate(self.cfg(**values))
        old = self.cfg()
        for k in refs.DEFAULTS:
            del old[k]
        policy.validate(old)

    def test_report_never_infers_no_trades_from_zero_or_exposes_unselected(self):
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder) / "ledger.sqlite"
            db = sqlite3.connect(path)
            db.execute("CREATE TABLE jobs(day,symbol,state,cause,source)")
            db.executemany(
                "INSERT INTO jobs VALUES(?,?,?,?, 'ibkr')",
                [
                    ("2030-01-01", "INDU", "blocked", "not_entitled"),
                    ("2030-01-02", "INDU", "sparse", "no_trade_confirmed"),
                    ("2030-01-03", "INDU", "sparse", "private-unknown"),
                    ("2030-01-02", "UNSELECTED", "complete", None),
                    ("2029-12-31", "INDU", "complete", None),
                ],
            )
            db.commit()
            db.close()
            data = refs.report(path, ["INDU", "AD-NASD"], date(2030, 1, 7))
            self.assertEqual(
                data["days"],
                {
                    "INDU": {
                        "2030-01-01": "not_entitled",
                        "2030-01-02": "no_trade",
                        "2030-01-03": "gap",
                    },
                    "AD-NASD": {},
                },
            )


if __name__ == "__main__":
    unittest.main()
