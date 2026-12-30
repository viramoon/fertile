"""Replay pinned synthetic Finance cases through the extracted, isolated CLI."""

from dataclasses import asdict, replace
from hashlib import sha256
import json
import os
from pathlib import Path
import subprocess
import sys
import time
import unittest
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]


def run(release):
    # Fixtures come from the gitlink checked by the caller. All Python
    # implementations, including the costed event evaluator, come from the bundle.
    python = release / "runtime/venv/bin/python"
    assert Path(sys.prefix).resolve() == python.parents[1].resolve()
    sys.path[:0] = [str(release / "finance/python"), str(ROOT / "finance/tests")]
    import test_factor_read
    import test_factor_research_catalog
    from test_distributed_evidence import EvidenceTest, EXPIRY
    from fertile_finance.core.study_evidence import sample_request
    from fertile_finance.runtime.research import event_inputs, reporting
    from fertile_finance.runtime.research.events import View
    from fertile_finance.runtime.research.exchange import Exchange
    from fertile_finance.runtime.research.storage import Local
    from test_event_projection import JoinedInput
    from test_factor_store import FactorStoreTests, EMPTY, State
    from test_macro_archive import MacroHistory
    from test_macro_events import event, forecast, T

    env = {"PATH": os.defpath, "LANG": "C.UTF-8", "FINANCE_PYTHON": str(python)}

    class PackagedRejection(Exception):
        """Only the exact public rejection can trigger the local producer check."""

    def study(operation, **options):
        command = [
            python,
            "-I",
            "-B",
            release / "fertile/scripts/research.py",
            "--release",
            release,
            operation,
        ]
        for name, value in options.items():
            command.extend(["--" + name.replace("_", "-"), str(value)])
        result = subprocess.run(command, env=env, timeout=120, capture_output=True)
        blocked = b'{"status":"blocked","reason":"check_local_permissions_inputs_or_transport"}\n'
        if result.returncode == 2 and not result.stdout and result.stderr == blocked:
            raise PackagedRejection
        assert result.returncode == 0, f"packaged {operation} failed"
        try:
            return json.loads(result.stdout)
        except (json.JSONDecodeError, UnicodeDecodeError):
            raise AssertionError(f"invalid packaged {operation} response") from None

    class Projection(JoinedInput):
        def invoke(self, operation, **options):
            try:
                return study(operation, **options)
            except PackagedRejection:
                # The CLI intentionally hides the cause. Check the same synthetic
                # input with the installed SDK so the producer can assert it.
                self.assertEqual(operation, "macro-input")
                self.assertFalse(os.path.lexists(options["output"]))
                super().invoke(operation, **options)
                self.fail("packaged projection rejected an input accepted by the SDK")

    class History(MacroHistory):
        def runTest(self):
            checkpoint = self.publish([forecast(), event()])
            output = self.root / "events.jsonl"
            subprocess.run(
                [
                    release / "finance/scripts/finance-macro",
                    "--config",
                    self.config,
                    "--series",
                    "example",
                    "read",
                    "--cutoff-ns",
                    str(T + 4),
                    "--visibility",
                    "public",
                    "--checkpoint",
                    checkpoint,
                    "--output",
                    output,
                ],
                env=env,
                check=True,
                capture_output=True,
                timeout=60,
            )
            self.assertEqual(output.stat().st_mode & 0o777, 0o600)
            self.assertEqual(len(output.read_bytes().splitlines()), 2)

    class Factors(FactorStoreTests):
        def runTest(self):
            self.advance(State.OUT_OF_SAMPLE_VALIDATION, evidence_ref="synthetic-review")
            self.advance(State.OBSERVE_ONLY, evidence_ref="synthetic-report", report=self.report)
            self.assertEqual(
                study("factors", root=self.root, head=self.head),
                self.store.read(expected=self.head).brief(),
            )
            permission = self.area / "approval"
            permission.write_text(
                json.dumps(
                    {
                        "schema": "factor-publication.v1",
                        "head": self.head,
                        "prior_digest": EMPTY,
                        "as_of": test_factor_read.AS_OF.isoformat(),
                        "expires_at": int(time.time()) + 600,
                        "items": [
                            {
                                "factor_id": self.factor.factor_id,
                                "version": self.factor.version,
                                **asdict(self.access),
                            }
                        ],
                    },
                    sort_keys=True,
                    separators=(",", ":"),
                )
            )
            published = study("factors", root=self.root, data_root=self.data, approval=permission)
            self.assertEqual(sha256(self.path.read_bytes()).hexdigest(), published["snapshot"])
            (item,) = json.loads(self.path.read_bytes())["factors"]
            self.assertFalse(item["tradable"] or item["selectable_for_backtest"])
            self.assertEqual(item["details"]["parameters"]["d"]["value"], "1.000000000000000000001")

    class Coverage(EvidenceTest):
        def check_window(self, count):
            request = replace(
                sample_request("prediction-audit-v1", EXPIRY),
                lookbacks=(2,), trials=1, batch_size=1,
            )
            source = event_inputs._synthetic_rows

            def rows(spec):
                for i, row in enumerate(source(spec)):
                    if i >= spec.train + spec.validation + count:
                        row["observation"] = {"gap": "missing_partition"}
                    yield row

            with patch.object(event_inputs, "_synthetic_rows", rows):
                ex = Exchange.connect(Local(self.root / "pub"), None, self.root / "share")
                manifest = ex.publish(request)
                self.assertEqual(self.peer("candidate", request).once(), "accepted")
                evaluator = self.peer("evaluator", request, final=True)
                pending = View.read(ex, manifest, int(time.time()))
                self.assertEqual(pending.status, "running")
                self.assertFalse(pending.final_key)
                self.assertEqual(evaluator.once(), "accepted")
                view = View.read(evaluator.ex, manifest, int(time.time()))
                progress = reporting.snapshot(
                    evaluator.ex, view, None, monitor=evaluator.monitor, source=self.vault
                )
                self.assertEqual(progress["status"], "complete")
                self.assertTrue(progress["report"])
                self.assertNotIn("event_gaps", progress)
                finding = progress["event_finding"]
                self.assertEqual(finding["evaluated"], count)
                self.assertIsNotNone(finding["hit_rate"])
                self.assertEqual(finding["score"] is None, count < 2)

        def test_one_observation(self):
            self.check_window(1)

        def test_one_complete_window(self):
            self.check_window(2)

    suite = unittest.TestSuite(
        [
            EvidenceTest("test_unscored_phases_keep_verified_exclusion_counts_without_a_verdict"),
            Coverage("test_one_observation"),
            Coverage("test_one_complete_window"),
            History(),
            Factors(),
            unittest.defaultTestLoader.loadTestsFromTestCase(Projection),
            unittest.defaultTestLoader.loadTestsFromModule(test_factor_research_catalog),
            unittest.defaultTestLoader.loadTestsFromModule(test_factor_read),
        ]
    )
    result = unittest.TextTestRunner().run(suite)
    if not result.wasSuccessful() or result.skipped:
        raise SystemExit("incomplete packaged research checks")
    print("PASS installed macro checkpoint, projection, receipt inputs and factor publication")


if __name__ == "__main__":
    os.umask(0o077)
    run(Path(sys.argv[1]).resolve(strict=True))
