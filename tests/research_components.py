"""Replay pinned synthetic Finance cases through the extracted, isolated CLI."""

from dataclasses import asdict
from hashlib import sha256
import json
import os
from pathlib import Path
import subprocess
import sys
import time
import unittest

ROOT = Path(__file__).resolve().parents[1]


def run(release):
    # Fixtures come from the gitlink checked by the caller. All Python
    # implementations, including the costed event evaluator, come from the bundle.
    python = release / "runtime/venv/bin/python"
    assert Path(sys.prefix).resolve() == python.parents[1].resolve()
    sys.path[:0] = [str(release / "finance/python"), str(ROOT / "finance/tests")]
    import test_factor_read
    import test_factor_research_catalog
    from test_event_projection import JoinedInput
    from test_factor_store import FactorStoreTests, EMPTY, State
    from test_macro_archive import MacroHistory
    from test_macro_events import event, forecast, T

    env = {"PATH": os.defpath, "LANG": "C.UTF-8", "FINANCE_PYTHON": str(python)}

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
        # Only Finance's explicit input rejection maps to the producer tests'
        # ValueError. Missing launcher options, crashes and tracebacks must fail.
        if result.returncode == 2 and not result.stdout and result.stderr.strip().startswith(b"{"):
            if json.loads(result.stderr) == {
                "status": "blocked",
                "reason": "check_local_permissions_inputs_or_transport",
            }:
                raise ValueError("Finance rejected the input")
        assert result.returncode == 0, f"packaged {operation} failed"
        return json.loads(result.stdout)

    class Projection(JoinedInput):
        def invoke(self, operation, **options):
            return study(operation, **options)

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

    suite = unittest.TestSuite(
        [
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
