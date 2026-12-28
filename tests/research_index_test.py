"""Exercise the actual pinned plan encoder and both generations of result paths."""

from hashlib import sha256
import json
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest

ROOT = Path(__file__).resolve().parents[1]
sys.path[:0] = [str(ROOT / "scripts"), str(ROOT / "finance/python")]
from fertile_finance.core.study_v4 import build_synthetic_v4_pair
from fertile_finance.core.research_plan import encode, digest
from research_index import update

A, report, _ = build_synthetic_v4_pair("factor_correlation")
B, _, _ = build_synthetic_v4_pair("factor_mining")
ID = "R-" + "a" * 32


def receipt(p, shard, session, status="succeeded"):
    return dict(
        schema="research-execution.v1",
        kind="synthetic",
        compute_type="matrix_shard",
        node="colab_dispatcher",
        manifest_sha256=p.key,
        task_id=digest(encode([p.key, shard])),
        attempt_id=digest(encode([p.key, shard, session])),
        status=status,
        updated_at="2026-01-01T00:05:00Z",
        release_confirmed=True,
        output_sha256=sha256(session.encode()).hexdigest()
        if status == "succeeded"
        else None,
    )


class IndexTests(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        self.study = dict(
            schema="research-record.v1",
            research_id=ID,
            revision=1,
            parent=None,
            tasks=[],
            hypothesis="NEVER COPY PRIVATE STUDY",
        )
        empty = update(self.root, record=self.study)
        self.assertEqual(empty["calculations"], 0)
        self.study.update(
            revision=2,
            parent=empty["digest"],
            tasks=[dict(task_id="alias", manifest_sha256=p.key) for p in (A, B)],
        )
        update(
            self.root,
            record=self.study,
            events=[("published", p.canonical_bytes()) for p in (A, B)],
        )

    def resume(self):
        raw = subprocess.check_output(
            [
                sys.executable,
                "-I",
                "-B",
                ROOT / "scripts/research_index.py",
                "--root",
                self.root,
                "--resume",
                ID,
            ]
        )
        self.assertNotIn(b"NEVER COPY", raw)
        return json.loads(raw)

    def test_two_plans_three_shards_four_attempts(self):
        events = [
            ("delivered", A.canonical_bytes()),
            ("report", encode(report.to_dict())),
            ("report", encode(dict(schema="dispatch-report.v1", plan_digest=B.key))),
        ]
        rows = [
            receipt(A, "0", "a", "failed"),
            receipt(B, "0", "b"),
            receipt(A, "0", "retry"),
        ]
        first = update(self.root, ident=ID, receipts=rows)
        self.assertEqual(
            (first["calculations"], first["observed_shards"], first["attempts"]),
            (2, 2, 3),
        )
        rows.append(receipt(A, "1", "extra"))
        rows.append(
            dict(
                rows[2],
                updated_at="2026-01-01T00:00:00Z",
                status="running",
                release_confirmed=False,
                output_sha256=None,
            )
        )
        update(self.root, ident=ID, receipts=rows * 2, events=events * 2)
        second = self.resume()
        self.assertEqual(
            (second["calculations"], second["observed_shards"], second["attempts"]),
            (2, 3, 4),
        )
        self.assertNotIn("outcome", second)
        self.assertEqual(second, update(self.root, ident=ID, receipts=rows[::-1]))
        a, b = (second["plans"][p.key] for p in (A, B))
        self.assertNotEqual(a["evidence"]["report"], b["evidence"]["report"])
        self.assertTrue(
            a["shards"][rows[2]["task_id"]][rows[2]["attempt_id"]]["release_confirmed"]
        )
        changed = update(self.root, ident=ID, events=[("cancelled", B.key.encode())])
        self.assertEqual(a, changed["plans"][A.key])
        self.assertIn("cancelled", changed["plans"][B.key]["evidence"])

    def test_conflict_rolls_back_and_forks_refused(self):
        before = self.resume()
        row = receipt(A, "0", "same")
        for altered in (
            dict(row, manifest_sha256=B.key),
            dict(row, status="failed"),
            dict(row, output_sha256=A.key),
            dict(row, manifest_sha256="d" * 64),
        ):
            with self.assertRaises(ValueError):
                update(self.root, ident=ID, receipts=[row, altered])
        for rev in (2, 4):
            with self.assertRaises(ValueError):
                update(self.root, record=dict(self.study, revision=rev, tasks=[]))
        self.assertEqual(self.resume(), before)

    def test_compatible_receipts_do_not_confuse_simulation_and_release(self):
        row = receipt(A, "0", "one")
        measured = dict(
            row,
            compute_type="column_sum",
            program_sha256=B.key,
            input_sha256=A.key,
            engine="remote_cpu",
            simulated=False,
            computation_verified=True,
        )
        detached = dict(measured, release_confirmed=None, computation_verified=False)
        running = dict(
            row, status="running", output_sha256=None, release_confirmed=False
        )
        other = dict(receipt(B, "0", "two"), compute_type="validation", simulated=True)
        records = [measured, detached, running, other]
        result = update(self.root, ident=ID, receipts=records)
        evidence = result["plans"][A.key]["shards"][row["task_id"]][row["attempt_id"]]
        self.assertTrue(evidence["computation_verified"])
        self.assertEqual(evidence["program_sha256"], B.key)
        self.assertEqual(result, update(self.root, ident=ID, receipts=records[::-1]))
        self.assertFalse(
            result["plans"][B.key]["shards"][other["task_id"]][other["attempt_id"]][
                "computation_verified"
            ]
        )
        for bad in (
            dict(measured, simulated=True),
            dict(detached, engine="remote_gpu"),
            dict(other, computation_verified=True),
            dict(measured, release_confirmed=False),
        ):
            with self.assertRaises(ValueError):
                update(self.root, ident=ID, receipts=[bad])
        self.assertEqual(result, self.resume())

    def test_only_private_directory(self):
        self.root.chmod(0o755)
        with self.assertRaises(ValueError):
            update(self.root, ident=ID)


if __name__ == "__main__":
    unittest.main()
