"""Narrow hosted approval and evidence contracts, including an older Finance pin."""

from dataclasses import dataclass, replace
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, patch
import sys
import unittest

ROOT = Path(__file__).resolve().parents[1]
sys.path[:0] = [str(ROOT / "scripts"), str(ROOT / "finance/python"), str(ROOT / "tests")]
from fertile_finance.core.study_v4 import build_synthetic_v4_pair
import research_managed as managed
import research_managed_test as base
import research_index_test as idx
from research_index import update


@dataclass
class Bound:
    plan: object
    worker: str
    manifest: str
    probe: str
    purpose = "neural_training"
    key = "c" * 64


class Binding(unittest.TestCase):
    def test_exact_operator_binding_and_older_pin(self):
        plan, _, _ = build_synthetic_v4_pair("deep_learning_factor")
        route = "f" * 64
        body = dict(
            schema="approved-neural.v1",
            plan=plan.key,
            input=plan.dataset_refs[0].canonical_uri,
            metadata=[],
            worker_sha256="2" * 64,
            manifest_sha256="3" * 64,
            probe_sha256="4" * 64,
            route_sha256=route,
        )
        with (
            patch.object(managed, "import_module", side_effect=ImportError),
            self.assertRaisesRegex(ValueError, "program_required"),
        ):
            managed.bind(plan, body, route)
        with patch.object(
            managed, "import_module", return_value=SimpleNamespace(NeuralProgram=Bound)
        ):
            accepted = managed.bind(plan, body, route)
            self.assertEqual(accepted, Bound(plan, "2" * 64, "3" * 64, "4" * 64))
            for fields in (
                dict(metadata=[{}]),
                dict(input="different"),
                dict(worker_sha256="bad"),
                dict(manifest_sha256="bad"),
                dict(probe_sha256="bad"),
                dict(route_sha256="e" * 64),
                dict(script="anything"),
                dict(schema="approved-neural-local-simulation.v1"),
                dict(plan="0" * 64),
            ):
                with self.subTest(fields=fields), self.assertRaises(ValueError):
                    managed.bind(plan, {**body, **fields}, route)
            local = replace(plan, execution_venue="local_worker")
            with self.assertRaisesRegex(ValueError, "program_mismatch"):
                managed.bind(local, dict(body, plan=local.key), route)


class ManagedNeural(unittest.TestCase):
    def setUp(self):
        f = self.f = base.Managed()
        self.addCleanup(f.doCleanups)
        f.setUp()
        program = Bound(f.plan, "a" * 64, "b" * 64, "c" * 64)
        f.runtime.program = program
        f.report.purpose = "neural_training"
        f.report.total_units = None
        real = managed.import_module
        self.api = SimpleNamespace(NeuralProgram=Bound, read_model=Mock())
        self.enterContext(patch.object(managed, "bind", return_value=program))
        self.enterContext(
            patch.object(
                managed,
                "import_module",
                side_effect=lambda name: (
                    self.api
                    if name == "fertile_finance.runtime.research.neural_shard"
                    else real(name)
                ),
            )
        )

    def test_accept_only_after_model_verification(self):
        self.assertEqual(self.f.dispatch().status, "computation_verified")
        self.api.read_model.assert_called_once()
        self.assertEqual(self.f.dispatch().status, "released")
        self.f.cli.create_session.assert_called_once()

    def test_bad_model_not_accepted_and_charges_stay_reserved(self):
        self.api.read_model.side_effect = ValueError("model mismatch")
        self.assertEqual(self.f.dispatch().status, "verification_or_recovery_required")
        self.assertEqual(self.f.status()["state"], "released")
        self.assertEqual(self.f.owner.balance(now=self.f.now).held_micro_cu, 2_000_000)
        self.assertEqual(self.f.dispatch().status, "released")
        self.f.cli.create_session.assert_called_once()

    def test_failed_verification_with_live_session_stays_started(self):
        self.api.read_model.side_effect = ValueError("model mismatch")
        self.f.cli.checked_sessions.return_value = (
            {"local": SimpleNamespace(session_name="local")},
            None,
        )
        self.assertEqual(self.f.dispatch().status, "release_unconfirmed")
        self.assertEqual(self.f.status()["state"], "started")

    def test_wrong_purpose_not_accepted(self):
        self.f.report.purpose = "column_sum"
        self.assertEqual(self.f.dispatch().status, "unverified_result")
        self.api.read_model.assert_not_called()


class NeuralIndex(unittest.TestCase):
    def test_local_and_hosted_are_disjoint(self):
        f = idx.IndexTests()
        self.addCleanup(f.doCleanups)
        f.setUp()
        local = dict(
            idx.receipt(idx.A, "0", "sim"),
            compute_type="neural_training",
            program_sha256="1" * 64,
            input_sha256="2" * 64,
            engine="local_cpu",
            simulated=True,
            computation_verified=False,
        )
        for invalid in (
            dict(local, simulated=False),
            dict(local, computation_verified=True),
            dict(local, compute_type="column_sum"),
        ):
            with self.assertRaises(ValueError):
                update(f.root, ident=idx.ID, receipts=[invalid])
        actual = {
            **local,
            **idx.receipt(idx.A, "1", "host"),
            "compute_type": "neural_training",
            "engine": "remote_gpu",
            "simulated": False,
            "computation_verified": True,
        }
        result = update(f.root, ident=idx.ID, receipts=[local, actual, local])
        shards = result["plans"][idx.A.key]["shards"]
        for row in (local, actual):
            proof = shards[row["task_id"]][row["attempt_id"]]
            self.assertEqual(proof["program_sha256"], row["program_sha256"])
            self.assertEqual(proof["computation_verified"], row["computation_verified"])
            self.assertEqual(proof["simulated"], row["simulated"])


if __name__ == "__main__":
    unittest.main()
