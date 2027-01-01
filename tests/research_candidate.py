#!/usr/bin/env python3
"""Offline integration for a reviewed Finance candidate. Never load a remote checkout."""

import argparse
from contextlib import closing
from dataclasses import replace
from decimal import Decimal
from hashlib import sha256
import json
from pathlib import Path
import sqlite3
import subprocess
import sys
import tempfile
import unittest

REPO = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO / "scripts"))
import research_validation as check  # noqa: E402
import research_admission as admission  # noqa: E402

REQUIRED = {
    "decision_clock": "tests/test_sdk_decision_clock.py",
    "option_identity": "tests/test_option_snapshot_identity.py",
    "quote_evidence": "tests/test_option_quote_evidence.py",
    "independent_quotes": "tests/test_nbbo_history.py",
    "validity": "tests/test_research_validity.py",
    "option_replay": "tests/test_option_replay.py",
    "shard_output": "tests/test_shard_computation.py",
}


class Candidate(unittest.TestCase):
    finance: Path

    def setUp(self):
        self.home = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()

    def test_isolated_node_reads_evidence_without_the_production_controller(self):
        # Use the same selection code as source installation, but with no release
        # directory, symlink change, network, production ledger or credentials.
        import node_runtime as runtime

        checkout = self.home / "checkout"
        checkout.mkdir()
        (checkout / "finance").symlink_to(self.finance, target_is_directory=True)
        (checkout / "scripts").symlink_to(REPO / "scripts", target_is_directory=True)
        stage = self.home / "node"
        runtime.source_files(stage, checkout)
        for relative in (
            "finance/python/fertile_finance/data_layer/option_history/terminal.py",
            "finance/python/fertile_finance/data_layer/option_history/collect.py",
            "finance/python/fertile_finance/data_layer/option_history/nbbo.py",
            "finance/python/fertile_finance/data_layer/download_yahoo_daily.py",
            "finance/python/fertile_finance/data_layer/historical_pull.py",
            "finance/python/fertile_finance/data_layer/fred_collector.py",
            "finance/python/fertile_finance/data_layer/official_sources.py",
            "finance/python/fertile_finance/data_layer/databento.py",
            "finance/python/fertile_finance/data_layer/databento_feed.py",
            "finance/python/fertile_finance/data_layer/databento_history.py",
            "finance/python/fertile_finance/runtime/research/drive_colab.py",
            "fertile/scripts/research_admission.py",
            "fertile/scripts/research_control.py",
            "fertile/scripts/research_routing.py",
            "fertile/scripts/research_managed.py",
            "fertile/scripts/research_index.py",
            "finance/python/fertile_finance/runtime/research/market_inputs.py",
            "finance/python/fertile_finance/runtime/research/market_requests.py",
        ):
            self.assertFalse((stage / "release" / relative).exists(), relative)
        # Import from a fresh isolated interpreter. Loaded candidate modules in
        # this parent must not conceal missing dependencies in a reduced node.
        subprocess.run(
            [
                sys.executable,
                "-I",
                "-B",
                "-c",
                """
from importlib import import_module
from pathlib import Path
import sys
lib = Path(sys.argv[1])
sys.path.insert(0, str(lib))
for name in (
    "domain.research_coverage", "domain.option_replay",
    "data_layer.ingest_continuity",
    "data_layer.source_plan", "data_layer.equity_products",
    "data_layer.research_validity", "data_layer.research_drive_snapshot",
    "runtime.strategy_backtest", "runtime.portfolio_backtest",
    "runtime.research.agent_sdk", "runtime.research.worker",
    "runtime.research.shard_compute",
):
    module = import_module("fertile_finance." + name)
    if not Path(module.__file__).is_relative_to(lib):
        raise ImportError("import outside approved staging directory")
# Exercise lazy macro projection as well as importing the containing module.
snapshot = import_module("fertile_finance.data_layer.research_drive_snapshot")
if snapshot.extract_macro_archive_records([]) != []:
    raise ValueError("unexpected macro projection")
""",
                str(stage / "release/finance/python"),
            ],
            check=True,
        )

    def test_decision_is_invariant_before_the_single_source_revision(self):
        import test_sdk_decision_clock as clock

        decisions = []
        for i, close in enumerate(("99.20", "101.20")):
            sdk, bars = clock.seed(self.home / str(i) / "ws", close)
            factors = clock.mine(sdk)
            early = sdk.sample(
                bars,
                as_of_ns=clock.EARLY,
                start_ns=clock.EVENT,
                end_ns=clock.EVENT,
                symbols=["AAA"],
            )
            self.assertEqual(early["data"]["rows"], [])
            view = clock.observed(sdk, factors)
            self.assertTrue(view and all(view.values()))
            self.assertFalse(
                any(
                    row["instrument_id"] == "AAA"
                    and row["exchange_ts_ns"] == clock.EVENT
                    for rows in view.values()
                    for row in rows
                )
            )
            decisions.append(view)
        self.assertEqual(decisions[0], decisions[1])

    def test_tape_is_preserved_but_never_upgraded_to_an_independent_book(self):
        import test_option_snapshot_identity as tape
        from fertile_finance.data_layer import research_drive_snapshot as snap

        db_path = self.home / "tape.sqlite"
        with closing(sqlite3.connect(db_path)) as db, db:
            db.executescript(tape.SCHEMA.read_text())
            stamp = tape.put(db, "2026-06-10", 17, "SYN", "SYN", 100125, "P")
        (raw,) = snap.extract_options_ledger_rows(db_path)
        q = snap.option_quote_from_row(raw)
        self.assertEqual(
            (q.contract_id, q.quote_ts_ns, q.bid_size),
            ("SYN:2026-06-10:100125:P", stamp - 100_000_000, Decimal(18)),
        )
        self.assertEqual(q.quote_kind, "trade_quote")
        self.assertIsNotNone(q.execution_issue())

    def test_no_trade_quotes_through_quality_dev_readback_replay_and_computation(self):
        import test_nbbo_history as quotes
        import test_option_replay as account
        from fertile_finance.core.research_plan import digest, encode
        from fertile_finance.core.object_ref import LicensePolicy
        from fertile_finance.core.option_timeline import QuoteTimeline
        from fertile_finance.data_layer import research_drive_snapshot as snap
        from fertile_finance.data_layer.research_validity import (
            Partition,
            Receipt,
            ValidityLedger,
        )
        from fertile_finance.runtime.research import shard_compute as compute

        f = quotes.HistoryTest()
        self.addCleanup(f.doCleanups)
        f.setUp()
        f.rows = [quotes.row(10), quotes.row(240, "18", bid="2.50")]
        db = self.enterContext(closing(sqlite3.connect(":memory:")))
        quality = ValidityLedger(
            db,
            lambda actor, action, _: (
                (actor, action)
                in {("audit", "write"), ("node", "read"), ("audit", "revoke")}
            ),
        )
        reviewed = []

        def accept(partition):
            obj = Partition(**partition)
            if not reviewed:
                receipt = Receipt(
                    obj, "fixture", "1", "audit", "valid", 1, None, obj.raw_sha256
                )
                reviewed.append((receipt, quality.record("audit", receipt.canonical())))
            return quality.flags("node", obj, "fixture", "1")

        f.service.quality = accept
        source = f.service.read(quotes.W)
        self.assertEqual(source.status, "ready")
        self.assertTrue(f.service.read(quotes.W).reused)
        self.assertEqual(len(f.calls), 1)
        span = source.span
        self.assertEqual(span.receipt_sha256, reviewed[0][1])
        dev = snap.LocalDirectoryTransport(self.home / "dev", create=True)
        publisher = snap.DriveResearchSnapshotPublisher(
            dev_transport=dev,
            holdout_transport=snap.LocalDirectoryTransport(
                self.home / "holdout", create=True
            ),
            state_dir=self.home / "state",
        )
        # A late read may reconstruct public quotes. It cannot change the recorded clock.
        now = quotes.T + 11_000 * quotes.MS
        publication = publisher.publish_dataset(
            kind="dataset_options",
            object_id="synthetic/review",
            version=1,
            source="synthetic",
            license_policy=LicensePolicy(
                license_id="synthetic",
                derive_allowed=True,
                display_allowed=True,
                cross_device=False,
                hosted_colab=False,
            ),
            export_target="local_worker",
            dev_cutoff_ns=now,
            created_at_ns=now,
            rows=[snap.option_record_to_row(q) for q in reversed(span.quotes)],
        )
        ref = publication.dev_manifest.envelope.ref
        pulled = snap.pull_research_partitions(
            dev, ref, execution_venue="local_worker", at_ns=now
        )
        rows = tuple(snap.option_quote_from_row(r) for r in pulled.rows)
        self.assertCountEqual(rows, span.quotes)
        spec = replace(account.SPEC, contract=quotes.C)

        def run(clock):
            book = QuoteTimeline(
                quotes.C.contract_id, [replace(span, quotes=rows)], clock=clock
            )
            return account.replay(spec, book, (account.A,), (account.SELL,))

        public = run("public")
        self.assertEqual(
            (public.outcomes()[0].simulated, public.final.quantity), (18, 6)
        )
        self.assertIsNone(public.final.liquidation_equity)
        self.assertTrue(all(item.broker_confirmed is None for item in public.journal))
        self.assertEqual(run("recorded").outcomes()[0].simulated, 0)
        plan = digest(
            encode(["synthetic", ref.id, str(ref.version), pulled.manifest_digest])
        )
        program = compute.ColumnProgram(
            plan, ref, "bid_px", digest(compute.worker_bytes())
        )
        work = compute.bind(program, pulled, experiment=plan, index=0, shards=1)
        with self.assertRaisesRegex(ValueError, "empty_input"):
            compute.bind(
                program, replace(pulled, rows=()), experiment=plan, index=0, shards=1
            )

        # Controller-side local node exercise. No key material or login, no allocation.
        auth = self.home / "owner"
        auth.mkdir(mode=0o700)
        owner = admission.Authority(auth)
        owner.initialize("1", now=1)
        req = admission.Request(admission.V4, admission.name_hash("synthetic"), plan)
        owner.publish(req, "1", 50, now=1)
        lease = owner.claim(req, "node", "worker", now=2, ttl=2)
        owner.start(lease, now=2)
        attempt = digest(encode([req.digest, lease.generation, lease.worker]))
        result = compute.local(work, attempt=attempt)
        self.assertEqual((result.observations, result.total_units), (2, 5_010_000))
        raw = encode(
            dict(
                schema="column-sum.v1",
                status="completed",
                job=result.job_sha256,
                engine="local_cpu",
                count=2,
                total=5_010_000,
                peak_cuda_bytes=0,
            )
        )
        owner.released(req, lease.generation, result.output_sha256, now=3)
        owner.settle(
            req,
            lease.generation,
            receipt_sha=result.output_sha256,
            meter_sha=sha256(b"local/no-session").hexdigest(),
            charged="0",
            now=4,
        )
        self.assertEqual(owner.balance(now=4), admission.Balance(1_000_000, 0, 0))
        report = check.Review(
            ("ok",),
            "eligible",
            public.final.quantity,
            (result.observations,),
            result.engine,
            digest(raw),
            result.output_sha256,
            len(public.journal),
            authorized=True,
            released=True,
            synthetic=True,
        )
        self.assertEqual(report.blockers(), ("synthetic", "unresolved"))
        old, prior = reviewed[0]
        revoke = replace(
            old,
            state="unevaluated",
            revision=2,
            prior_sha256=prior,
            artifact_sha256=None,
            revoked=True,
        )
        quality.record("audit", revoke.canonical())
        self.assertEqual(f.service.read(quotes.W).status, "revoked")


def main():
    parser = argparse.ArgumentParser(description=__doc__, allow_abbrev=False)
    parser.add_argument("--finance", type=Path, default=REPO / "finance")
    args = parser.parse_args()
    finance = args.finance.resolve(strict=True)
    missing = [
        key for key, source in REQUIRED.items() if not (finance / source).is_file()
    ]
    if missing:
        print(
            json.dumps({"scope": "synthetic", "unavailable": missing, "ranking": False})
        )
        return 2
    Candidate.finance = finance
    sys.path[:0] = [str(finance / "python"), str(finance / "tests")]
    result = unittest.TextTestRunner(verbosity=2).run(
        unittest.defaultTestLoader.loadTestsFromTestCase(Candidate)
    )
    print(
        json.dumps(
            {"scope": "synthetic", "passed": result.wasSuccessful(), "ranking": False}
        )
    )
    return int(not result.wasSuccessful())


if __name__ == "__main__":
    raise SystemExit(main())
