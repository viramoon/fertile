"""Isolated paired-release tests. Add both the candidate Finance python and tests to PYTHONPATH."""

from contextlib import closing
from dataclasses import asdict
from datetime import date
from pathlib import Path
import json
import sqlite3
from tempfile import TemporaryDirectory
from types import SimpleNamespace
import unittest
from unittest.mock import patch

import market_sources_test as fixture
from host_config import Config, write, read, Refused, private_dir
import production_contracts as contracts
import production_listings as listings
import production_market as market
import production_policy as policy
from market_examples import NOW, DAY
import test_market_listings as examples
import test_contract_history as history_cases
from fertile_finance.data_layer import listing_directory, databento_store
from fertile_finance.core.contract_spec import Unverified


class Official(unittest.TestCase):
    setUp = fixture.Sources.setUp
    invoke = fixture.Sources.invoke
    remote = fixture.Sources.remote
    policy = fixture.Sources.policy

    def test_approved_directory_is_visible_to_the_existing_reader(self):
        self.remote()
        self.invoke("databento", value="synthetic-only")
        self.policy(**{**fixture.GRANT, "eq_official": True, "eq_definitions": ""})
        settings = policy.current(self.cfg)
        license_id = settings["databento_license"]
        grant = dict(
            schema="listing-grant.v1",
            license=license_id,
            official_pair=True,
            definitions=True,
            extend_scope=True,
            evidence="offline",
            expires_ns=NOW + DAY,
            cloud=False,
        )
        write(self.cfg.directory / "universe-policy.json", policy.encode(grant))
        events = [asdict(examples.fact())] + [
            asdict(
                examples.fact(
                    identity=f"security-{i}",
                    symbol=f"TEST{i}",
                    issuer="Example Common Stock",
                    evidence=f"new-{i}",
                )
            )
            for i in range(1001)
        ]
        write(
            self.cfg.directory / "universe-definitions.json",
            policy.encode(
                dict(
                    schema="listing-facts.v1",
                    license=license_id,
                    expires_ns=NOW + DAY,
                    events=events,
                )
            ),
        )
        samples = examples.sample(count=1001)
        fetch = listing_directory.fetch
        with (
            patch.object(
                listings, "_candidate", side_effect=AssertionError("no AI")
            ) as ai,
            patch("time.time_ns", return_value=NOW),
            patch.object(
                listing_directory,
                "fetch",
                side_effect=lambda get: fetch(get, clock=lambda: NOW),
            ),
            patch(
                "fertile_finance.data_layer.research_drive_snapshot.RcloneScopedDriveTransport",
                side_effect=AssertionError("no cloud"),
            ) as remote,
            patch("production_market.market_day", return_value=date(2026, 12, 29)),
            patch.object(databento_store, "time_ns", return_value=NOW),
        ):

            def run():
                return listings.refresh(
                    self.cfg, self.root, fetch_file=samples.__getitem__
                )

            first = run()
            self.assertEqual(
                (first["cloud"], first["conflicts"], first["unresolved"]),
                ("not_authorized", 0, 1),
            )
            self.assertEqual(run(), first)
            path, text, head = listings.published(self.root, settings)
            self.assertEqual(first, head)
            self.assertGreater(len(text), 32768)
            self.assertEqual(
                len(market.live_symbols(market.definitions(text, verified=True))), 1002
            )
            private = policy.materialize(self.cfg, settings)
            config = json.loads(read(private / "equities.json", 1024 * 1024))
            self.assertIn(str(path), json.dumps(config))
            with closing(sqlite3.connect(":memory:")) as db, db:
                db.row_factory = sqlite3.Row
                db.executescript(databento_store.SCHEMA)
                databento_store.references(db, path, "definitions", b"test")
                self.assertEqual(
                    db.execute("SELECT COUNT(*) FROM definitions").fetchone()[0], 1002
                )
                self.assertEqual(
                    len(
                        list(
                            databento_store.members(
                                db, b"test", date(2026, 12, 29), NOW
                            )
                        )
                    ),
                    1002,
                )
            samples[examples.FILES[1]] = b""
            with self.assertRaises(Unverified):
                run()
            self.assertEqual(listings.published(self.root, settings)[2], head)
            write(
                self.cfg.directory / "universe-policy.json",
                policy.encode({**grant, "expires_ns": NOW}),
            )
            with self.assertRaises(Refused):
                listings.published(self.root, settings)
            ai.assert_not_called()
            remote.assert_not_called()


class ContractArchive(unittest.TestCase):
    def test_snapshot_uses_matching_cutoff_and_independent_rights(self):
        case = history_cases.ContractHistory()
        case.setUp()
        self.addCleanup(case.doCleanups)
        history, _ = case.dual()
        host = Path(self.enterContext(TemporaryDirectory())).resolve()
        cfg = Config(host)
        data = private_dir(private_dir(host / "data") / "market-radar")
        # Use the candidate catalog while the input archives remain in their own fixture directories.
        write(data / "contracts.sqlite", case.catalog.path.read_bytes())
        private = private_dir(cfg.directory / "production")
        write(private / "history.json", (case.root / "history.json").read_bytes())
        write(private / "research-snapshot.json", b'{"sources":{}}')
        write(
            private / "research-cutoff.json", policy.encode(dict(dev_cutoff_ns=NOW - 1))
        )
        base = asdict(case.scope)
        base.pop("dataset")
        manifest = dict(
            schema="contract-archive.v1",
            datasets={"futures_1m": dict(**base, references_only=True)},
        )
        write(cfg.directory / "contract-archive.json", policy.encode(manifest))
        selected = dict(
            ib=True,
            ib_license="demo",
            archive_ib=True,
            ib_cross_device=False,
            ib_hosted_colab=False,
            references_only=True,
            research_snapshot=True,
        )

        selected["cache"] = ""
        private_dir(host / "cache")
        owner = SimpleNamespace(config=cfg, run=private_dir(host / "run"))
        state = private_dir(policy.cache_directory(cfg, selected) / "research-snapshot")

        def projection(cutoff=NOW - 1):
            result = contracts.project(
                cfg, case.dev, case.test, cutoff, state, clock=lambda: NOW
            )
            write(owner.run / "contract-status.json", policy.encode(result))
            return result["datasets"]["futures_1m"]

        def status(symbol="ES-20270319"):
            return contracts.receipt(
                owner,
                selected,
                "futures_1m",
                symbol,
                "2026-12-22",
                "2026-12-29",
                clock=lambda: NOW,
            )

        with patch.object(contracts, "current", return_value=selected):
            self.assertEqual(projection()["blocked"], 1)
            selected["ib_cross_device"] = True
            self.assertEqual(projection(NOW - 2)["blocked"], 1)
            self.assertFalse(case.dev.list_files())
            valid = projection()
            self.assertEqual((valid["blocked"], valid["committed"]), (0, 1), valid)
            self.assertEqual(projection()["checked"], 0)
            self.assertTrue(case.dev.list_files())
            self.assertFalse(case.test.list_files())
            self.assertEqual(history.series["ib-index"].source, "ibkr")
            self.assertEqual(status(), ("archived", "2026-12-23"))
            self.assertEqual(status("ES-20270617"), ("unpublished", None))
            selected["ib_cross_device"] = False
            self.assertEqual(status(), ("not_entitled", None))
            selected["ib_cross_device"] = True
            write(
                private / "research-cutoff.json",
                policy.encode(dict(dev_cutoff_ns=NOW - 2)),
            )
            self.assertEqual(status(), ("unknown", None))


class Receipts(unittest.TestCase):
    def test_reference_totals_must_match_current_mode_feed_generation_and_proof(self):
        from production_intent import current_report
        from test_reference_owner import bootstrap
        from fertile_finance.runtime.reference_owner import (
            ContractCatalog,
            refresh,
            SECOND,
        )
        from fertile_finance.runtime.reference_controller import Controller

        ledger = Path(self.enterContext(TemporaryDirectory())).resolve()
        path = ledger / "contracts.sqlite"
        intent, grants, _ = bootstrap(path)
        active = dict(**intent, disabled=False)
        owner = SimpleNamespace(
            ledger=ledger,
            intent=SimpleNamespace(effective=lambda: active),
            managed_references=True,
            source_states={"ib": "running"},
        )
        cfg = dict(ib=True, references_only=True)
        line = Controller(ContractCatalog(path)).current()["lines"][0]
        now = NOW + SECOND
        tick = dict(
            identity=line["identity"],
            version=line["version"],
            con_id=str(line["con_id"]),
            session="one",
            state="realtime",
            at=now,
        )

        def totals(at=now, **changes):
            with patch("production_intent.time.time_ns", return_value=at):
                return current_report(owner, {**cfg, **changes})

        with closing(sqlite3.connect(path)) as db:
            with db:
                db.execute(
                    "UPDATE ib_line_snapshot SET observed_ns=?,body=?",
                    (now, json.dumps([tick])),
                )
            refresh(path, intent, grants, now)
            self.assertEqual(totals()["counts"]["realtime"], 1)
            self.assertIsNone(totals(ib=False))
            self.assertIsNone(totals(now - 1))
            self.assertIsNone(totals(now + 16 * SECOND))
            for field, value in (
                ("disabled", True),
                ("generation", "other"),
                ("policy", "retired"),
            ):
                with patch.dict(active, {field: value}):
                    self.assertIsNone(totals())
            with patch.dict(owner.source_states, {"ib": "attention"}):
                self.assertIsNone(totals())
            for change in (
                dict(state="delayed"),
                dict(con_id="43"),
                dict(session="two"),
            ):
                with db:
                    db.execute(
                        "UPDATE ib_line_snapshot SET body=?",
                        (json.dumps([{**tick, **change}]),),
                    )
                self.assertIsNone(totals())
            with db:
                db.execute(
                    "UPDATE market_outbox SET body=? WHERE generation IN (SELECT generation FROM market_head)",
                    (b"{}",),
                )
            with self.assertRaisesRegex(Refused, "intent_digest"):
                totals()

    def test_holder_does_not_treat_old_history_as_live(self):
        from test_reference_owner import bootstrap
        from fertile_finance.runtime.reference_controller import Controller
        from fertile_finance.runtime.reference_owner import (
            ContractCatalog,
            refresh,
            SECOND,
        )
        from production_references import managed_evidence

        ledger = Path(self.enterContext(TemporaryDirectory())).resolve()
        path = ledger / "contracts.sqlite"
        intent, grants, _ = bootstrap(path)
        owner = SimpleNamespace(
            ledger=ledger,
            intent=SimpleNamespace(effective=lambda: dict(**intent, disabled=False)),
        )
        query_day = "2026-12-28"
        current = NOW + SECOND
        line = Controller(ContractCatalog(path)).current()["lines"][0]
        tick = dict(
            identity=line["identity"],
            version=line["version"],
            con_id=str(line["con_id"]),
            session="one",
            state="realtime",
            at=current,
        )

        def evidence(kind="live", name=line["name"], now=current):
            return managed_evidence(owner, name, kind, query_day, query_day, now)

        self.assertEqual(evidence(), "pending")
        self.assertEqual(evidence("history"), 42)
        self.assertEqual(evidence(name="ES-20270617"), "outside_scope")
        with closing(sqlite3.connect(path)) as db:

            def publish(**kwargs):
                with db:
                    db.execute(
                        "UPDATE ib_line_snapshot SET observed_ns=?,body=?",
                        (current, json.dumps([{**tick, **kwargs}])),
                    )

            publish()
            refresh(path, intent, grants, current)
            self.assertEqual(evidence(), "confirmed_live")
            self.assertEqual(evidence(now=current + 16 * SECOND), "pending")
            publish(con_id="43")
            self.assertEqual(evidence(), "pending")
            publish(version="other")
            self.assertEqual(evidence(), "pending")
            publish(state="delayed")
            self.assertEqual(evidence(), "delayed")
            publish(state="denied")
            self.assertEqual(evidence(), "not_entitled")
            publish(session="new")
            self.assertEqual(evidence(), "pending")
            with db:
                db.execute(
                    "INSERT INTO history_receipts SELECT key,start,'complete','verified' FROM history_ranges"
                )
        current += SECOND
        report = refresh(path, intent, grants, current)
        self.assertEqual(report["history"]["window"], 0)
        self.assertEqual(evidence("history", now=current), 42)
        with closing(sqlite3.connect(ledger / "minutes-v1.sqlite")) as db:
            with db:
                db.execute(
                    "CREATE TABLE jobs(day,actual,expected,source,symbol,cause,con_id)"
                )
                db.execute(
                    "INSERT INTO jobs VALUES(?,1,1,'ibkr',?,NULL,43)",
                    (query_day, line["name"]),
                )

            def status():
                return market.evidence(
                    ledger,
                    {},
                    "reference",
                    line["name"],
                    query_day,
                    query_day,
                    contract_id=42,
                )

            self.assertEqual(status(), ("unknown", None))
            with db:
                db.execute("UPDATE jobs SET con_id=42")
            self.assertEqual(status(), ("observed", query_day))
        current += SECOND
        refresh(path, intent, {**grants, "grants": []}, current)
        self.assertEqual(evidence("history", now=current), "outside_scope")


class PairedRuntime(unittest.TestCase):
    def test_released_commands_do_not_need_a_shell_environment_or_broker(self):
        import shutil
        import subprocess
        import sys
        import time
        from decimal import Decimal
        from market_intent_test import MockDrive
        from market_examples import option
        from fertile_finance.core import market_policy
        from fertile_finance.core.contract_spec import canonical
        from fertile_finance.data_layer.contract_catalog import ContractCatalog
        from fertile_finance.data_layer.option_history.store import Settings
        import production_intent as intents

        root = Path(self.enterContext(TemporaryDirectory())).resolve()
        base = root / "candidate"
        (base / "finance").mkdir(parents=True)
        lib = Path(market_policy.__file__).resolve().parents[2]
        (base / "finance/python").symlink_to(lib, target_is_directory=True)
        scripts = base / "fertile/scripts"
        scripts.mkdir(parents=True)
        for file in ("production_intent", "host_config", "host_drive", "ibkr_config"):
            shutil.copyfile(
                Path(intents.__file__).with_name(file + ".py"), scripts / (file + ".py")
            )
        for name in ("data", "cache", "run"):
            private_dir(root / name)
        cfg = Config(root)
        manager = intents.Intent(cfg, base, MockDrive(cfg))
        self.assertEqual(manager.synchronize(), "intent_preview")
        manager.command("activate", manager.status()["preview"])
        self.assertEqual(manager.synchronize(), "ok")
        calls = {}
        stopped = []
        owner = SimpleNamespace(
            intent=manager,
            app=SimpleNamespace(drive=manager.drive),
            jobs={},
            env={"FINANCE_PYTHON": sys.executable},
            scripts=scripts,
            root=root,
            ledger=manager.ledger,
            job=lambda k, cmd, t: calls.update({k: cmd}),
            stop=stopped.append,
        )
        selected = dict(policy.current(cfg), ib=True, references_only=True, theta="pro")
        private = policy.materialize(cfg, selected)
        conn = SimpleNamespace(mode="paper", allowed_account="offline")
        now = time.time_ns()
        spec = option(
            "QQQ1",
            multiplier=Decimal(50),
            series="adjusted",
            known_ns=now - 3,
            received_ns=now - 2,
            revision_ns=now - 1,
        )
        write(
            cfg.directory / "option-definitions.json",
            canonical(
                dict(
                    schema="option-definitions.v1",
                    license=selected["theta_license"],
                    record_local=True,
                    derive_non_display=True,
                    available_ns=now,
                    expires_ns=now + 90 * 10**9,
                    records=[
                        dict(
                            authorization=selected["theta_license"],
                            source="OCC",
                            notice=spec.evidence,
                            osi=spec.original,
                            spec=spec.as_record(),
                        )
                    ],
                )
            ),
        )
        intents.schedule(owner, selected, conn, private)
        self.assertEqual(stopped, ["options"])
        self.assertEqual(
            set(calls), {"market-intent", "reference-owner", "option-terms"}
        )
        payload = json.loads(read(private / "intent.json"))
        self.assertNotIn(conn.allowed_account, json.dumps(payload))
        self.assertEqual(payload["policy"], market_policy.POLICY_ID)
        self.assertEqual(payload["roots"], ["ES", "6E", "SPX", "VIX"])
        settings = Settings.load(private / "options.json")
        self.assertTrue(settings.all_roots and settings.all_details)
        self.assertEqual(settings.ohlc, "all")
        self.assertEqual(settings.focus, ("SPY", "SPXW", "VIX", "VIXW"))
        self.assertEqual(settings.focus, settings.intraday_ohlc)
        write(
            cfg.directory / "reference-evidence.json",
            policy.encode(
                dict(
                    schema="reference-evidence.v1",
                    account=payload["account"],
                    api=payload["api"],
                    observed_ns=now,
                    expires_ns=now + 90 * 10**9,
                    total=100,
                    other_peak=2,
                    grants=[],
                )
            ),
        )
        for name in ("reference-owner", "option-terms"):
            subprocess.run(
                calls[name],
                check=True,
                stdin=subprocess.DEVNULL,
                env={"LANG": "C.UTF-8", "PATH": "/usr/bin:/bin"},
                timeout=25,
            )
        path = manager.ledger / "contracts.sqlite"
        status = intents.report(path)
        self.assertEqual(status["generation"], manager.status()["active"])
        self.assertEqual(status["resolved"], 0)
        self.assertEqual(status["counts"]["realtime"], 0)
        self.assertFalse(status["trade_enabled"])
        self.assertEqual(ContractCatalog(path).version(spec.version), spec)
        intents.schedule(owner, selected, conn, private)
        self.assertEqual(stopped, ["options"])
        manager.command("disable", manager.status()["active"])
        intents.schedule(owner, selected, conn, private)
        self.assertTrue(json.loads(read(private / "intent.json"))["disabled"])
        disabled = Settings.load(private / "options.json")
        self.assertTrue(disabled.all_roots and disabled.all_details)
        self.assertFalse(disabled.focus)
        self.assertEqual(stopped, ["options", "options"])
