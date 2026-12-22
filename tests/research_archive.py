"""Compare the packaged replay with both synthetic Finance evidence formats."""

import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]


def exercise(release, roles):
    from fertile_finance.core.research_plan import encode
    from test_paper_replay import ArchiveReplayTests

    # The Finance fixture creates a synthetic source ledger and authorized
    # local inputs. Only the verified strategy cache goes into the mirror.
    fixture = ArchiveReplayTests()
    try:
        fixture.setUp()
        _, triage, details = fixture.collect(roles=roles)
        mirror = Path(fixture.enterContext(tempfile.TemporaryDirectory(dir="/tmp")))
        shutil.copytree(
            fixture.root / "private-strategies", mirror / "private-strategies"
        )
        options = []
        for name, path in fixture.files.items():
            options.extend(["--" + name, path])

        def run(root):
            return subprocess.run(
                [
                    sys.executable,
                    "-I",
                    "-B",
                    ROOT / "scripts/research.py",
                    "--release",
                    release,
                    "--mirror",
                    root,
                    "paper",
                    "compare",
                    *options,
                ],
                cwd=mirror,
                env={
                    "LANG": "C.UTF-8",
                    "PATH": os.defpath,
                    "FERTILE_DATA_ROOT": str(mirror / "wrong-root"),
                    "FINANCE_STRATEGY_BIN": str(mirror / "wrong-compiler"),
                },
                capture_output=True,
                timeout=90,
            )

        refused = run(fixture.root)
        fixture.assertNotEqual(refused.returncode, 0)
        fixture.assertFalse(refused.stdout)
        fixture.assertNotIn(str(fixture.root).encode(), refused.stderr)

        def compare(code):
            expected = fixture.run_cli(code)
            result = run(mirror)
            fixture.assertEqual(result.returncode, code)
            fixture.assertFalse(result.stderr)
            actual = json.loads(result.stdout)
            fixture.assertEqual(actual, expected)
            return actual

        report = compare(0)
        fixture.assertEqual(report["status"], "insufficient_evidence")
        fixture.assertIsNone(report["first_difference"])
        fixture.assertEqual(
            [item["trace"] for item in report["frames"]],
            [item["trace"] for item in triage["frames"]],
        )
        # A changed file is rejected until the synthetic source explicitly
        # reissues the permit. Once approved, identify the first divergence.
        trace = triage["frames"][1]["trace"]
        details[trace]["factors_sha256"] = "a" * 64
        fixture.files["details"].write_bytes(encode(details))
        invalidated = run(mirror)
        fixture.assertEqual(invalidated.returncode, 1)
        fixture.assertFalse(invalidated.stdout)
        fixture.sign()
        fixture.assertEqual(
            compare(2)["first_difference"],
            {"trace": trace, "stage": "factors", "code": "decision_mismatch"},
        )
    finally:
        fixture.doCleanups()


if __name__ == "__main__":
    os.umask(0o077)
    release = Path(sys.argv[1]).resolve(strict=True)
    sys.path[:0] = [str(release / "finance/python"), str(ROOT / "finance/tests")]
    with patch.dict(
        os.environ, FINANCE_STRATEGY_BIN=str(release / "bin/finance-strategy")
    ):
        exercise(release, False)
        exercise(release, True)
    print(
        "PASS synthetic v1 and v2 archived Paper, invalidated grant and first difference"
    )
