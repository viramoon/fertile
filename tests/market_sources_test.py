"""Offline holder actions and supplier independence. No external processes."""

from contextlib import closing
from datetime import date, timedelta
from hashlib import sha256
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
import production_status as status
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

    def equity_ledger(self, **extra):
        self.remote()
        self.invoke("databento", value="fixture-api-key")
        self.policy(**GRANT, eq_start="2025-01-01", eq_unmetered=True, **extra)
        cfg = policy.current(self.cfg)
        db = self.enterContext(
            closing(sqlite3.connect(self.owner.ledger / "databento-v1.sqlite"))
        )
        db.execute("""CREATE TABLE received (
            feed TEXT, day TEXT, symbol TEXT, venue TEXT, asset TEXT, definition TEXT,
            instrument INTEGER, expected INTEGER, bound_ns INTEGER, actual INTEGER DEFAULT 0,
            archive TEXT, PRIMARY KEY(feed,day,symbol)) WITHOUT ROWID""")
        self.owner.source_states = {"databento": "running"}
        return db, market.feed_id(cfg, "mini")

    def test_legacy_l1_only_migrates_when_mbp1_choice_is_absent(self):
        self.remote()
        self.invoke("databento", value="fixture-api-key")
        legacy = dict(policy.DEFAULT, **GRANT, eq_l1=True)
        for key in ("eq_mini_mode", "eq_tick_trades_mode", "eq_tick_mbp1_mode"):
            del legacy[key]
        self.assertEqual(policy.upgrade(legacy)["eq_tick_mbp1_mode"], "live")
        for choice, expected in ((None, ["ohlcv-1m", "mbp-1"]), ("off", ["ohlcv-1m"])):
            with self.subTest(choice=choice):
                raw = legacy if choice is None else dict(legacy, eq_tick_mbp1_mode=choice)
                self.invoke("production", value=raw)
                self.assertEqual(policy.current(self.cfg)["eq_l1"], choice is None)
                private = policy.materialize(self.cfg, policy.current(self.cfg))
                self.assertEqual(
                    json.loads(read(private / "equities.json"))["live"]["schemas"], expected
                )

    def test_mini_first_setup_suggestion_is_not_a_grant_or_upgrade_override(self):
        self.invoke("databento", value="fixture-api-key")
        view = policy.summary(self.cfg)
        self.assertEqual(view["mini_default_start"], "2023-03-28")
        self.assertFalse(view["databento"] or view["eq_mini"] or view["eq_live"])
        self.assertFalse(view["eq_start"] or view["eq_archive"] or view["eq_unmetered"])
        self.remote()
        self.assertEqual(policy.summary(self.cfg)["mini_default_start"], "2023-03-28")
        self.policy(**GRANT, eq_start=view["mini_default_start"], eq_unmetered=True)
        legacy = policy.current(self.cfg)
        legacy.pop("eq_mini_live_only")
        for start in ("2023-03-28", "2025-01-01", ""):
            with self.subTest(start=start):
                legacy.update(eq_start=start, eq_unmetered=bool(start))
                raw = policy.encode(legacy)
                write(self.cfg.production, raw)
                self.assertEqual(policy.summary(self.cfg)["mini_default_start"], "")
                cfg = policy.current(self.cfg, collection_only=True)
                settings = json.loads(
                    read(policy.materialize(self.cfg, cfg) / "equities.json")
                )
                self.assertEqual(settings["live"]["series"], "mini")
                self.assertEqual(
                    settings.get("history_start", {}), {"mini": start} if start else {}
                )
                self.assertEqual(read(self.cfg.production), raw)
        self.update(databento=False)
        self.assertEqual(policy.summary(self.cfg)["mini_default_start"], "")

    def test_only_approved_native_products_reach_the_writer(self):
        self.remote()
        self.invoke("databento", value="fixture-api-key")
        both = dict(**GRANT, eq_daily=True, eq_start="2018-01-01", eq_unmetered=True)
        for invalid in (
            dict(eq_summary=True),
            dict(eq_live=False, eq_mini_live_only=True),
            dict(eq_daily=False, eq_start="2023-03-27"),
        ):
            with self.subTest(invalid=invalid), self.assertRaises(Refused):
                self.policy(**{**both, **invalid})
        self.policy(**both)
        cfg = policy.current(self.cfg)
        private = policy.materialize(self.cfg, cfg)
        settings = json.loads(read(private / "equities.json"))
        self.assertEqual(
            settings["history_start"], {"mini": "2023-03-28", "daily": "2018-01-01"}
        )
        self.assertEqual(settings["series"], ["mini", "daily"])
        self.update(eq_mini_live_only=True)
        cfg = policy.current(self.cfg)
        policy.materialize(self.cfg, cfg)
        settings = json.loads(read(private / "equities.json"))
        self.assertEqual(settings["live"]["series"], "mini")
        self.assertEqual(settings["history_start"], {"daily": "2018-01-01"})
        self.assertEqual(
            set(json.loads(read(private / "history.json"))["series"]), {"mini", "daily"}
        )
        self.assertEqual(self.query()[0]["reason"], "outside_scope")
        self.assertEqual(self.query()[1]["kind"], "综合量日线")
        self.assertNotIn("综合量分钟线", str(self.query()))

        # A standalone reader must not require IB or a Theta subscription.
        marker = (
            self.root
            / "compatible/finance/python/fertile_finance/data_layer/equity_products.py"
        )
        marker.parent.mkdir(parents=True)
        marker.touch()
        with (
            patch.object(self.owner, "release", self.root / "compatible"),
            patch.object(self.owner, "job", return_value="running"),
            patch.object(self.owner, "radar", return_value="running") as radar,
            patch("production_market.schedule", return_value="running"),
        ):
            states = self.owner.schedule(
                cfg, private, policy.cache_directory(self.cfg, cfg)
            )
        self.assertEqual(set(radar.call_args.args[0]), {"mini"})
        self.assertEqual(states["radar"], "running")

    def test_old_summary_minute_only_does_not_grant_another_product(self):
        self.remote()
        self.policy(**GRANT, eq_start="2025-01-01", eq_unmetered=True)
        legacy = policy.current(self.cfg)
        legacy.pop("eq_mini_live_only")
        legacy["eq_summary"] = True
        legacy["eq_start"] = "2018-01-01"
        write(self.cfg.production, policy.encode(legacy))
        migrated = policy.current(self.cfg)
        self.assertEqual(market.history_starts(migrated), {"mini": "2023-03-28"})
        legacy.update(eq_mini=False, eq_live=False)
        write(self.cfg.production, policy.encode(legacy))
        retired = policy.current(self.cfg)
        self.assertFalse(retired["databento"])
        self.assertEqual(market.selected(retired), [])
        self.assertFalse(
            (policy.materialize(self.cfg, retired) / "equities.json").exists()
        )

    def test_legacy_products_allow_key_rotation_and_backup_without_rewriting_policy(
        self,
    ):
        self.remote()
        self.policy(**GRANT, eq_start="2025-01-01", eq_unmetered=True)
        legacy = policy.current(self.cfg)
        legacy.pop("eq_mini_live_only")
        for summary, start in ((True, "2018-01-01"), (False, "2023-03-01")):
            with self.subTest(summary=summary):
                legacy.update(eq_summary=summary, eq_start=start)
                raw = policy.encode(legacy)
                write(self.cfg.production, raw)
                key = "fixture-old-key" if summary else "fixture-new-key"
                self.invoke("databento", value=key)
                snapshot = self.cfg.export()
                self.assertEqual(snapshot["databento"], key)
                exported = snapshot["production"]
                self.assertFalse(exported["eq_summary"])
                self.assertEqual(exported["eq_start"], "2023-03-28")
                self.assertEqual(market.selected(exported), ["mini"])
                with self.assertRaises(Refused):
                    self.cfg.save({"production": legacy})
                self.assertEqual(read(self.cfg.production), raw)

    def test_retired_legacy_exchange_preserves_only_eligible_sources_and_bindings(self):
        setup = base.Production.setup_exchange(self)
        self.update(**setup)
        legacy = {
            k.replace("market_requests_", "data_only_"): v
            for k, v in json.loads(read(self.cfg.production)).items()
            if k
            not in (
                "eq_mini_live_only",
                "market_requests_priority",
                "market_requests_ttl_days",
            )
        }
        legacy.update(
            eq_summary=True,
            eq_mini=False,
            ib_cross_device=True,
            theta="off",
            archive_theta=False,
        )
        for archive in (False, True):
            with self.subTest(archive_ib=archive):
                legacy["archive_ib"] = archive
                write(self.cfg.production, policy.encode(legacy))
                current = policy.current(self.cfg)
                self.assertFalse(current["databento"] or current["eq_cross_device"])
                self.assertEqual(current["market_requests_enabled"], archive)
                self.assertEqual(current["market_requests_new_history"], archive)
                self.assertTrue(current["market_requests_feedback"])
                collector = policy.current(self.cfg, collection_only=True)
                self.assertFalse(collector["market_requests_enabled"])
                self.assertEqual(
                    self.cfg.export()["production"]["market_requests_enabled"], archive
                )

        name = "fertile-v1-20000101T010000Z-" + "c" * 24 + ".bin"
        password = "synthetic restore only"
        blob = base.seal(name, {"production": dict(legacy, archive_ib=True)}, password)
        with (
            patch.object(self.app.drive, "listing", return_value=[name]),
            patch.object(self.app.drive, "get", return_value=blob),
        ):
            values, _ = self.app.drive.preview(name, password)
        restored = values["production"]
        self.assertFalse(restored["databento"] or restored["eq_summary"])
        self.assertFalse(
            policy.data_exchange(restored) or restored["market_requests_new_history"]
        )
        for key in policy.DATA_FOLDERS:
            self.assertEqual(restored[key], setup[key])
        policy.validate(restored)
        with self.assertRaises(Refused):
            policy.persisted(dict(legacy, market_requests_enabled=False))

    def test_missing_and_failed_products_persist_beside_complete_receipts(self):
        db, mini = self.equity_ledger(eq_daily=True)
        cfg = policy.current(self.cfg)
        daily = market.feed_id(cfg, "daily")
        with db:
            db.executescript("""
                CREATE TABLE definitions(symbol,since,until_day,available);
                CREATE TABLE reconciliation(feed,day,symbol,reason,retry_after);
            """)
            db.executemany(
                """INSERT INTO received VALUES (
                ?, '2025-07-03', ?, 'XNYS', 'etf', 'd1', ?, ?, 1, ?, ?)""",
                [
                    (daily, "EXAMPLE", 1, 1, 1, "archived"),
                    (mini, "EXAMPLE", None, 210, 0, None),
                    (mini, "SECOND", 2, 210, 209, None),
                    ("retired", "OLD", None, 210, 0, None),
                ],
            )
            db.executemany(
                "INSERT INTO reconciliation VALUES (?, '2025-07-03', ?, ?, 1751580000000000000)",
                [
                    (mini, "EXAMPLE", "unavailable"),
                    (mini, "SECOND", "incomplete"),
                    ("retired", "OLD", "not_found"),
                ],
            )
        self.assertEqual(
            [r["reason"] for r in self.query()[:2]], ["missing", "observed"]
        )

        def coverage():
            data, errors = status.observe(
                self.owner.ledger, self.root / "cache", 16, cfg=cfg
            )
            self.assertFalse(errors)
            return data["coverage"][0]

        row = coverage()
        self.assertEqual((row["completed"], row["pending"], row["gaps"]), (1, 2, 2))
        self.assertEqual(
            row["backlog_by_cause"], {"mini_unavailable": 1, "mini_incomplete": 1}
        )
        self.assertEqual(row["next_retry_at"], "2025-07-03T22:00:00Z")
        with db:
            db.execute(
                "UPDATE reconciliation SET reason='private-value' WHERE symbol='EXAMPLE'"
            )
        self.assertEqual(
            coverage()["backlog_by_cause"], {"mini_unknown": 1, "mini_incomplete": 1}
        )
        cfg["eq_mini_live_only"] = True
        self.assertEqual(coverage()["gaps"], 0)
        self.assertNotIn("backlog_by_cause", coverage())
        self.assertNotIn("next_retry_at", coverage())

    def test_current_listing_and_revision_must_match_every_receipt(self):
        db, feed = self.equity_ledger()
        with db:
            db.execute(
                """INSERT INTO received VALUES (
                ?, '2025-07-03', 'EXAMPLE', 'XNYS', 'etf', 'd1', 1, 210, 1751580000000000000, 210, NULL)""",
                (feed,),
            )
        self.assertEqual(self.query()[0]["reason"], "observed")
        for revision in (
            "EXAMPLE,XNAS,etf,2025-01-01,,1751585000000000000,d1",
            "EXAMPLE,XNYS,stock,2025-01-01,,1751585000000000000,d1",
            "EXAMPLE,XNYS,etf,2025-01-01,,1751585000000000000,d2",
            "EXAMPLE,XNYS,etf,2025-07-03,,1751585000000000000,d1",
        ):
            with self.subTest(revision=revision):
                self.update(eq_definitions=revision + "\n" + ROSTER)
                item = self.query(start="2025-07-02")[0]
                self.assertEqual((item["reason"], item["latest"]), ("unknown", None))
        self.update(eq_definitions=ROSTER)
        with db:
            db.execute(
                """INSERT INTO received VALUES (
                ?, '2025-07-02', 'EXAMPLE', 'XNAS', 'etf', 'd1', 1, 390, 1751580000000000000, 390, NULL)""",
                (feed,),
            )
        self.assertEqual(self.query(start="2025-07-02")[0]["reason"], "unknown")
        self.assertEqual(self.query()[0]["reason"], "observed")
        with db:
            db.execute("ALTER TABLE received DROP COLUMN venue")
        self.assertEqual(self.query()[0]["reason"], "unknown")
        for state, expected in (("running", "missing"), ("offline", "offline")):
            self.owner.source_states = {"databento": state}
            item = self.query(start="2025-07-01", end="2025-07-01")[0]
            self.assertEqual((item["reason"], item["latest"]), (expected, None))

    def test_count_only_receipts_require_an_unambiguous_listing(self):
        db, feed = self.equity_ledger()
        with db:
            db.execute("DROP TABLE received")
            db.execute("CREATE TABLE received(feed,day,symbol,actual,expected,archive)")
            db.execute(
                "INSERT INTO received VALUES(?, '2025-07-03','EXAMPLE',210,210,NULL)",
                (feed,),
            )
        self.assertEqual(self.query()[0]["reason"], "observed")
        old = "EXAMPLE,XNAS,stock,2024-01-01,2024-12-31,1705000000000000000,d0"
        self.update(eq_definitions=old + "\n" + ROSTER)
        self.assertEqual(self.query()[0]["reason"], "observed")
        revised = "EXAMPLE,XNAS,stock,2025-01-01,,1751585000000000000,d2"
        self.update(eq_definitions=ROSTER + "\n" + revised)
        self.assertEqual(self.query()[0]["reason"], "unknown")

    def test_snapshot_reuses_the_verified_partition_and_current_binding(self):
        db, feed = self.equity_ledger(
            eq_cross_device=True,
            research_snapshot=True,
            research_dev="synthetic-dev",
            research_holdout="synthetic-holdout",
        )
        private = policy.materialize(self.cfg, policy.current(self.cfg))
        plan = private / "research-snapshot.json"
        boundary = private / "research-cutoff.json"
        spec = json.loads(read(plan))
        state = Path(spec["state_dir"])
        cutoff = 1751585000000000000
        write(boundary, policy.encode({"dev_cutoff_ns": cutoff}))
        binding = sha256(
            policy.encode(
                [
                    spec["sources"]["databento"],
                    cutoff,
                    "rclone:research-dev:synthetic-dev",
                    "rclone:research-holdout:synthetic-holdout",
                ]
            )
        ).hexdigest()

        def mark(instrument, key):
            identity = sha256(
                policy.encode([feed, instrument, WINDOW["start"]])
            ).hexdigest()
            marker = identity + ":" + "a" * 64
            stamp = market.publication_stamp(state, marker)
            write(
                stamp,
                policy.encode(
                    dict(
                        input="b" * 64, binding=key, published_at="2025-07-04T00:00:00Z"
                    )
                ),
            )
            with db:
                db.execute(
                    """INSERT OR REPLACE INTO received VALUES (
                    ?, '2025-07-03', 'EXAMPLE', 'XNYS', 'etf', 'd1', 1, 210, ?, 210, ?)""",
                    (feed, cutoff, marker),
                )
            return stamp

        stamp = mark("EXAMPLE.XNYS", binding)
        with patch.object(
            status, "_connect_readonly", wraps=status._connect_readonly
        ) as connect:
            self.assertEqual(self.query(use="snapshot")[0]["reason"], "published")
        self.assertEqual(
            sum(
                c.args[0].name == "databento-v1.sqlite" for c in connect.call_args_list
            ),
            1,
        )
        for path, invalid in (
            (stamp, []),
            (plan, None),
            (plan, dict(spec, schema="production-research-snapshot.v2")),
            (plan, dict(spec, dev_cutoff_ns=cutoff + 1)),
            (boundary, []),
            (boundary, {"dev_cutoff_ns": False}),
            (boundary, {"dev_cutoff_ns": 0}),
            (boundary, {"dev_cutoff_ns": 2**63 - 1}),
        ):
            with self.subTest(path=path.name, value=invalid):
                prior = read(path)
                try:
                    write(path, policy.encode(invalid))
                    self.assertEqual(self.query(use="snapshot")[0]["reason"], "unknown")
                finally:
                    write(path, prior)
        write(plan, policy.encode(dict(spec, dev_cutoff_ns=cutoff)))
        self.assertEqual(self.query(use="snapshot")[0]["reason"], "published")
        write(plan, policy.encode(spec))
        mark("EXAMPLE.XNAS", binding)
        self.assertEqual(self.query(use="snapshot")[0]["reason"], "unknown")
        mark("EXAMPLE.XNYS", "c" * 64)
        self.assertEqual(self.query(use="snapshot")[0]["reason"], "unpublished")
        mark("EXAMPLE.XNYS", binding)
        write(boundary, policy.encode({"dev_cutoff_ns": cutoff + 1}))
        self.assertEqual(self.query(use="snapshot")[0]["reason"], "unpublished")
        write(boundary, policy.encode({"dev_cutoff_ns": cutoff}))
        with db:
            db.execute("UPDATE received SET venue='XNAS'")
        self.assertEqual(self.query(use="snapshot")[0]["reason"], "unknown")
        with db:
            db.execute("UPDATE received SET venue='XNYS', archive=NULL")
        self.assertEqual(self.query(use="snapshot")[0]["reason"], "unpublished")

    def test_reference_contract_and_counts_share_a_sqlite_snapshot(self):
        path = self.owner.ledger / "minutes-v1.sqlite"
        db = self.enterContext(closing(sqlite3.connect(path)))
        db.executescript("""PRAGMA journal_mode=WAL;
            CREATE TABLE jobs(day,symbol,source,con_id,actual,expected,cause,
                              PRIMARY KEY(day,symbol)) WITHOUT ROWID;""")
        original = status._connect_readonly
        reads = []

        def concurrent_write(sql):
            if "from jobs" in sql.lower():
                reads.append(sql)
                if "actual" in sql.lower():
                    with db:
                        db.execute(
                            "INSERT INTO jobs VALUES('2025-07-03','SPX','ibkr',43,210,210,NULL)"
                        )

        def reader(path):
            conn = original(path)
            conn.set_trace_callback(concurrent_write)
            return conn

        def lookup(contract=42):
            return market.evidence(
                self.owner.ledger,
                {},
                "reference",
                "SPX",
                "2025-07-03",
                "2025-07-03",
                contract_id=contract,
            )

        with patch.object(status, "_connect_readonly", reader):
            self.assertIn(lookup(), (("unknown", None), ("missing", None)))
        self.assertEqual(len(reads), 1)
        self.assertEqual(lookup(), ("unknown", None))
        self.assertEqual(lookup(43), ("observed", "2025-07-03"))
        for invalid in (None, 42.0, "42", -1, 0, 2**31):
            with self.subTest(invalid=invalid):
                with db:
                    db.execute("UPDATE jobs SET con_id=?", (invalid,))
                self.assertEqual(lookup(), ("unknown", None))
                if invalid is not None:
                    self.assertEqual(lookup(invalid), ("unknown", None))
        with db:
            db.execute("ALTER TABLE jobs DROP COLUMN con_id")
        self.assertEqual(lookup(), ("unknown", None))
        self.assertEqual(lookup(None), ("observed", "2025-07-03"))

    def test_symbol_lookup_bounds_work_and_includes_both_date_limits(self):
        db, feed = self.equity_ledger()
        days = [(date(2025, 1, 1) + timedelta(days=n)).isoformat() for n in range(40)]
        symbols = ["EXAMPLE", *(f"X{i}" for i in range(500))]
        with db:
            db.executemany(
                """INSERT INTO received VALUES (
                ?, ?, ?, 'XNYS', 'etf', 'd1', 1, 390, 1751580000000000000, 390, NULL)""",
                product((feed,), days, symbols),
            )
            db.execute(
                "UPDATE received SET actual=1 WHERE day=? AND symbol='EXAMPLE'",
                (days[0],),
            )
        original = status._connect_readonly
        steps = []

        def reader(path):
            conn = original(path)
            conn.set_progress_handler(lambda: steps.append(1), 1000)
            return conn

        # Compare the former range lookup with the holder query, including metadata checks.
        with closing(reader(self.owner.ledger / "databento-v1.sqlite")) as before:
            rows = before.execute(
                """SELECT day,actual,expected,archive FROM received WHERE feed=? AND symbol=?
                   AND day BETWEEN ? AND ? ORDER BY day DESC""",
                (feed, "EXAMPLE", days[0], days[-1]),
            ).fetchall()
        self.assertEqual([r[0] for r in rows], list(reversed(days)))
        baseline = len(steps)
        steps.clear()
        with patch.object(status, "_connect_readonly", reader):
            row = self.query(start=days[0], end=days[-1])[0]
        self.assertEqual((row["reason"], row["latest"]), ("missing", days[-1]))
        self.assertLess(
            10 * len(steps), baseline, "single-symbol query scanned unrelated receipts"
        )
        with db:
            db.execute(
                "UPDATE received SET day='9999-12-31' WHERE day=? AND symbol='EXAMPLE'",
                (days[-1],),
            )
        self.assertEqual(
            self.query(start="9998-12-30", end="9999-12-31")[0]["latest"], "9999-12-31"
        )
        with self.assertRaises(Refused):
            self.query(start="9998-12-29", end="9999-12-31")

    @patch("production_market.market_day", return_value=market.date(2025, 7, 3))
    def test_delisting_precedes_membership_check(self, _):
        self.remote()
        revision = "EXAMPLE,XNYS,etf,2025-01-01,2025-06-30,1751328000000000000,d2"
        relist = "EXAMPLE,XNAS,stock,2025-07-03,,1751414400000000000,d3"
        rows = market.definitions("\n".join([revision, ROSTER, relist]))
        self.assertEqual(
            market.visible_definitions(rows, 1751327999999999999), [ROSTER.split(",")]
        )
        self.assertEqual(
            market.visible_definitions(rows, 1751328000000000000), [revision.split(",")]
        )
        self.assertEqual(market.live_symbols(rows), ["EXAMPLE"])
        self.invoke("databento", value="fixture-api-key")
        cfg = dict(GRANT, eq_definitions=ROSTER + "\n" + revision)
        with self.assertRaises(Refused):
            self.policy(**cfg)
        cfg["eq_definitions"] += "\n" + ROSTER.replace("EXAMPLE", "VALID")
        self.policy(**cfg)
        self.assertEqual(self.query(use="live")[0]["reason"], "outside_scope")
        self.assertEqual(
            market.live_symbols(market.definitions(cfg["eq_definitions"])), ["VALID"]
        )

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
        self.policy(**GRANT, eq_start="2025-01-01", eq_unmetered=True, eq_daily=True)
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
            patch.object(
                health, "option_pressure", return_value=(True, False)
            ) as pressure,
            patch.object(owner.backfill, "sample") as sample,
            patch.object(owner, "research", return_value="disabled"),
        ):
            for enabled in (False, True):
                cfg = dict(policy.current(self.cfg), drive_colab_enabled=enabled)
                owner.schedule(cfg, private, cache)
                calls = {call.args[0]: call for call in job.call_args_list}
                for name in ("radar", "options", "snapshots"):
                    self.assertEqual(
                        calls[name].kwargs["env"]["FINANCE_BACKFILL_HEALTH"],
                        str(owner.backfill.path),
                    )
                self.assertEqual(
                    sample.call_args.kwargs,
                    dict(ibkr=True, theta=True, databento=False, realtime=True),
                )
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
        metrics = dict(
            cpu_bps=2000,
            load_bps=1000,
            memory=2**32,
            swap=0,
            disk=2**32,
            cache_disk=2**32,
            io_ms=1,
            clock_error=0,
        )
        with (
            patch("production_market.supported", return_value=True),
            patch.object(owner, "job", return_value="running") as job,
            patch.object(owner, "done", return_value=True),
            patch.object(health, "cpu_ticks", side_effect=[(0,) * 8, (1,) * 8]),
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
        write(
            receipt,
            policy.encode(
                dict(
                    completed=7,
                    last_success=stamp,
                    observed=stamp,
                    retry_at=0,
                    reason="payment_required",
                    provider_error="must-not-be-displayed",
                )
            ),
        )
        details = self.app.status()["production"]["history"]
        self.assertEqual(
            details["databento"],
            dict(
                reason="payment_required", completed=7, last_success=stamp, pending=None
            ),
        )
        self.assertNotIn("must-not-be-displayed", str(details))
        self.assertNotIn("synthetic-private", str(details))
        write(
            receipt,
            policy.encode(
                dict(
                    completed=8,
                    last_success=stamp,
                    observed=stamp,
                    retry_at=0,
                    reason="success",
                )
            ),
        )
        progress = dict(
            product="databento",
            completed=1,
            pending=1,
            backlog_by_cause={"mini_unavailable": 1},
        )
        report = health.status(owner.run, {"coverage": [progress]}, owner.source_states)
        self.assertEqual(report["databento"]["reason"], "unavailable")
        wait = receipt.with_name("fred.waiting")
        write(wait, policy.encode({"observed": stamp}))
        self.assertEqual(
            self.app.status()["production"]["history"]["fred"]["reason"], "busy"
        )
        write(wait, policy.encode({"observed": stamp - 11}))
        self.assertNotIn("fred", self.app.status()["production"]["history"])
        write(owner.backfill.path, policy.encode(dict(sample, realtime_ready=1)))
        self.assertEqual(
            self.app.status()["production"]["history"]["databento"]["reason"], "missing"
        )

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
            db.execute(
                "INSERT INTO terminal_pause VALUES(1,?)",
                (time.time_ns() + 60_000_000_000,),
            )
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
            dict(eq_mini=False),
            dict(eq_definitions=ROSTER.replace("EXAMPLE", "SPX")),
            dict(eq_live=False, eq_tick_mbp1_mode="live"),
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
            db.execute(
                "INSERT INTO jobs VALUES('2025-07-03','SPX','ibkr',0,210,'no_trade_confirmed')"
            )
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
