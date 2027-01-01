"""End-to-end local admission with a fake host. Does not contact Drive or Colab."""

from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace as Obj
from unittest.mock import Mock, patch
import sys
import tempfile
import unittest

ROOT = Path(__file__).resolve().parents[1]
sys.path[:0] = [str(ROOT / "scripts"), str(ROOT / "finance/python"), str(ROOT / "tests")]
from fertile_finance.core.study_v4 import build_synthetic_v4_pair
from fertile_finance.core.research_plan import encode
import production_research_dispatcher as dispatcher
import research_managed as m
from research_admission import enroll, hosted_route
from research_index import update
import research_index_test as idx
from research_routing import managed


class Summary(unittest.TestCase):
    def test_verified_purposes_define_scope_and_held_plans_do_not(self):
        def verified(purpose):
            return Obj(route="hosted_colab", result_manifest=Obj(purpose=purpose))

        held = m.HeldPlan("a" * 64, "program_required")
        column = verified("column_sum")
        neural = verified("neural_training")
        matrix = verified("matrix_compute")
        for outcomes, expected in (
            ([], "recovery_only"),
            ([held], "recovery_only"),
            ([held, column], "managed_column"),
            ([neural, held, neural], "managed_neural"),
            ([neural, column], "managed_mixed"),
            ([held, matrix, matrix], "managed_matrix"),
            ([matrix, column, neural], "managed_mixed"),
            ([matrix, verified("private")], "managed_unknown"),
            ([verified("private")], "managed_unknown"),
        ):
            with self.subTest(scope=expected):
                self.assertEqual(
                    dispatcher._dispatch_scope(outcomes, offline=False), expected
                )
                self.assertEqual(
                    dispatcher._dispatch_scope(outcomes, offline=True), "validation_only"
                )


class Managed(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        # Dispatch and the admission ledger must use the same fixture clock,
        # even when a release and the next balance read cross a wall second.
        self.now = 1_800_000_000
        self.enterContext(patch.object(m, "time", Obj(time=lambda: self.now)))
        (self.root / "data").mkdir(mode=0o700)
        self.owner = enroll(self.root, "8", now=self.now)
        self.plan = Obj(
            key="a" * 64,
            request_id="experiment",
            execution_venue="hosted_colab",
            expires_at=self.now + 300,
            budget=Obj(max_compute_units="2"),
            is_synthetic=False,
            all_input_refs=lambda: [],
        )
        self.request = managed(self.plan)
        self.owner.publish(self.request, "2", self.plan.expires_at, now=self.now)
        self.cli = Mock()
        self.cli.checked_sessions.return_value = ({}, None)
        self.fake = Mock(
            account_digest="b" * 64, dispatcher_id="host1", colab_cli=self.cli
        )
        self.fake.health_signal.check_health.return_value.should_pause_new_allocations = False
        self.fake.folders = {
            "research-in": "input",
            "research-dev": "dev",
            "research-out": "output",
        }
        self.fake.read_approval.return_value = {"metadata": []}
        program = Obj(key="c" * 64)
        self.enterContext(patch.object(m, "bind", return_value=program))
        rt = self.runtime = Mock(
            program=program,
            simulation=False,
            validation_only=False,
            account_digest=self.fake.account_digest,
        )
        rt._check_licenses_and_route.return_value = (True, None)

        def factory(program, cli):
            self.guard = cli
            return rt

        self.fake.bind_approved.side_effect = factory
        self.report = Obj(
            plan_digest=self.plan.key,
            program=program.key,
            purpose="column_sum",
            observations=3,
            total_units=5,
            completed_shards=1,
            to_dict=lambda: {"observations": 3},
        )
        rt.research_out.get_bytes.return_value = encode(
            {"observations": 3, "simulated": False}
        )
        rt.session_ledger.list_sessions.return_value = [
            Obj(
                plan_digest=self.plan.key,
                stopped_at=self.now,
                lifecycle_state="stopped",
                session_name="local",
                account_digest=self.fake.account_digest,
                endpoint="local",
            )
        ]
        calc = Obj(
            program=program.key,
            attempt="f" * 64,
            input_sha256="1" * 64,
            output_sha256="2" * 64,
            engine="remote_cpu",
        )
        receipt = Obj(plan_digest=self.plan.key, shard_id="one", computation=calc)

        def dispatch(*args, **kwargs):
            self.guard.create_session("local")
            self.guard.upload_file("local")
            self.guard.exec_script("local")
            return Obj(
                status="computation_verified",
                route="hosted_colab",
                plan_digest=self.plan.key,
                result_manifest=self.report,
                total_shards=1,
                completed_shards=1,
                shard_receipts={"one": receipt},
            )

        rt.dispatch_plan.side_effect = dispatch

    def dispatch(self):
        return m.route(self.fake, self.root, self.plan, self.now)

    def status(self):
        return self.owner.status(self.request, now=self.now)

    def test_release_before_independent_meter_and_no_double_charge(self):
        self.assertEqual(self.dispatch().status, "computation_verified")
        self.assertEqual(self.dispatch().status, "released")
        self.cli.create_session.assert_called_once()
        row = self.status()
        self.assertEqual(
            self.owner.balance(now=self.now).held_micro_cu, 2_000_000
        )
        for result in (True, False):
            self.assertIs(
                self.owner.settle(
                    self.request,
                    row["generation"],
                    receipt_sha=row["release_sha"],
                    meter_sha="a" * 64,
                    charged="1.25",
                    now=self.now,
                ),
                result,
            )
        self.assertEqual(
            self.owner.balance(now=self.now).spent_micro_cu, 1_250_000
        )

    def test_changed_console_revision_stops_new_work_but_allows_release(self):
        from host_config import write

        marker = self.root / "data/research-dispatcher/console-enabled"
        write(marker, b"a" * 32)
        self.cli.create_session.side_effect = lambda *_: write(marker, b"b" * 32)
        outcome = m.route(
            self.fake, self.root, self.plan, self.now, revision="a" * 32
        )
        self.assertEqual(outcome.status, "paused")
        self.cli.create_session.assert_called_once()
        self.cli.upload_file.assert_not_called()
        self.cli.exec_script.assert_not_called()
        self.guard.stop_session("local")
        self.cli.stop_session.assert_called_once()

    def test_revoke_after_start(self):
        self.cli.create_session.side_effect = lambda *_: self.owner.control(
            self.request, "revoke", now=self.now
        )
        self.assertEqual(self.dispatch().status, "not_enabled")
        self.cli.upload_file.assert_not_called()
        self.guard.stop_session("local")
        self.cli.stop_session.assert_called_once()
        self.assertEqual(self.status()["state"], "started")

    def test_revoke_in_flight_keeps_readback_without_promoting_result(self):
        self.cli.exec_script.side_effect = lambda *_: self.owner.control(
            self.request, "revoke", now=self.now
        )
        self.assertEqual(self.dispatch().status, "not_enabled")
        self.runtime.research_out.get_bytes.assert_called_once()
        self.cli.checked_sessions.assert_called_once()
        self.assertEqual(self.status()["state"], "released")
        self.assertEqual(
            self.owner.balance(now=self.now).held_micro_cu, 2_000_000
        )
        self.assertEqual(self.dispatch().status, "revoked")
        self.cli.create_session.assert_called_once()

    def test_mismatched_report_does_not_release(self):
        self.runtime.research_out.get_bytes.return_value = b"{}"
        self.assertEqual(self.dispatch().status, "report_changed")
        self.assertEqual(self.status()["state"], "started")
        self.assertEqual(self.dispatch().status, "started")
        self.cli.create_session.assert_called_once()

    def test_live_session_prevents_release(self):
        self.cli.checked_sessions.return_value = (
            {"local": Obj(session_name="local")},
            None,
        )
        self.assertEqual(self.dispatch().status, "release_unconfirmed")
        self.assertEqual(self.status()["state"], "started")

    def test_unlicensed_and_unbound_never_claim(self):
        self.runtime._check_licenses_and_route.return_value = (False, "not_licensed")
        self.assertEqual(self.dispatch().status, "hosted_license_required")
        self.fake.read_approval.return_value = None
        self.assertEqual(self.dispatch().status, "program_required")
        self.cli.create_session.assert_not_called()
        self.assertEqual(self.status()["generation"], 0)


class Pinned(unittest.TestCase):
    def test_operator_binding(self):
        plan, _, catalog = build_synthetic_v4_pair("factor_mining")
        bars = plan.dataset_refs[0]
        route = hosted_route("f" * 64, "inbox", "dev", "output")
        approval = dict(
            schema="approved-column.v1",
            input=bars.canonical_uri,
            plan=plan.key,
            column="close_px",
            worker_sha256="a" * 64,
            route_sha256=route,
            metadata=[catalog[plan.universe_ref.identity_slot].to_dict()],
        )
        with self.assertRaisesRegex(ValueError, "program_mismatch"):
            m.bind(plan, approval, "e" * 64)
        with patch.object(m, "import_module", side_effect=ImportError):
            with self.assertRaisesRegex(ValueError, "program_required"):
                m.bind(plan, approval, route)
        with self.assertRaisesRegex(ValueError, "missing_metadata"):
            m.metadata(plan, [])
        self.assertIn(
            plan.universe_ref.identity_slot, m.metadata(plan, approval["metadata"])
        )


class MatrixBinding(unittest.TestCase):
    """approved-matrix.v1 selects the plan's inputs; Finance derives everything else."""

    def setUp(self):
        plan, _, _ = build_synthetic_v4_pair("factor_combination_search")
        self.plan = replace(plan, execution_venue="hosted_colab")
        self.route = "f" * 64
        self.body = dict(
            schema="approved-matrix.v1",
            plan=self.plan.key,
            inputs=[
                ref.canonical_uri for ref in (*self.plan.dataset_refs, *self.plan.factor_refs)
            ],
            worker_sha256="2" * 64,
            route_sha256=self.route,
            metadata=[],
        )
        self.derive = Mock(return_value="derived")
        api = Obj(MatrixProgram=Obj(from_plan=self.derive))
        self.enterContext(patch.object(m, "import_module", return_value=api))

    def test_plan_alone_defines_the_program(self):
        self.assertEqual(m.bind(self.plan, self.body, self.route), "derived")
        self.derive.assert_called_once_with(self.plan, "2" * 64)

    def test_older_finance_pin_stays_blocked(self):
        with (
            patch.object(m, "import_module", side_effect=ImportError),
            self.assertRaisesRegex(ValueError, "program_required"),
        ):
            m.bind(self.plan, self.body, self.route)

    def test_finance_refusal_is_a_mismatch(self):
        self.derive.side_effect = ValueError("over_request")
        with self.assertRaisesRegex(ValueError, "program_mismatch"):
            m.bind(self.plan, self.body, self.route)

    def test_any_drift_is_refused_before_import(self):
        for fields in (
            dict(inputs=self.body["inputs"][::-1]),
            dict(inputs=self.body["inputs"][1:]),
            dict(inputs=[*self.body["inputs"], "extra"]),
            dict(worker_sha256="bad"),
            dict(route_sha256="e" * 64),
            dict(plan="0" * 64),
            dict(metadata={}),
            dict(script="anything"),
            dict(input=self.body["inputs"][0]),
        ):
            with self.subTest(fields=fields), self.assertRaises(ValueError):
                m.bind(self.plan, {**self.body, **fields}, self.route)
        neural, _, _ = build_synthetic_v4_pair("deep_learning_factor")
        for plan in (replace(self.plan, execution_venue="research_node"), neural):
            inputs = [ref.canonical_uri for ref in (*plan.dataset_refs, *plan.factor_refs)]
            with self.subTest(plan=plan.task_type), self.assertRaises(ValueError):
                m.bind(plan, dict(self.body, plan=plan.key, inputs=inputs), self.route)
        self.derive.assert_not_called()


class ManagedMatrix(unittest.TestCase):
    def setUp(self):
        f = self.f = Managed()
        self.addCleanup(f.doCleanups)
        f.setUp()
        f.plan.task_type = "factor_correlation"
        program = Obj(key=f.report.program, purpose="matrix_compute")
        f.runtime.program = program
        self.enterContext(patch.object(m, "bind", return_value=program))
        f.report.purpose = "matrix_compute"
        f.report.total_units = None
        f.report.matrix = {"task": "factor_correlation", "items": 6}

    def test_verified_matrix_is_released_once(self):
        self.assertEqual(self.f.dispatch().status, "computation_verified")
        self.assertEqual(self.f.dispatch().status, "released")
        self.f.cli.create_session.assert_called_once()

    def test_unproven_reports_are_rejected_and_charges_stay_reserved(self):
        for fields in (
            dict(purpose="column_sum"),
            dict(total_units=5),
            dict(matrix=None),
            dict(matrix={"task": "factor_mining", "items": 6}),
            dict(matrix={"task": "factor_correlation", "items": 0}),
        ):
            with self.subTest(fields=fields):
                f = Managed()
                self.addCleanup(f.doCleanups)
                f.setUp()
                f.plan.task_type = "factor_correlation"
                program = Obj(key=f.report.program, purpose="matrix_compute")
                f.runtime.program = program
                report = dict(purpose="matrix_compute", total_units=None)
                report["matrix"] = {"task": "factor_correlation", "items": 6}
                report.update(fields)
                for name, value in report.items():
                    setattr(f.report, name, value)
                with patch.object(m, "bind", return_value=program):
                    self.assertEqual(f.dispatch().status, "unverified_result")
                    self.assertEqual(f.status()["state"], "released")
                    self.assertEqual(
                        f.owner.balance(now=f.now).held_micro_cu, 2_000_000
                    )
                    self.assertEqual(f.dispatch().status, "released")
                f.cli.create_session.assert_called_once()

    def test_failed_matrix_with_live_session_stays_started(self):
        self.f.report.matrix = None
        self.f.cli.checked_sessions.return_value = (
            {"local": Obj(session_name="local")},
            None,
        )
        self.assertEqual(self.f.dispatch().status, "release_unconfirmed")
        self.assertEqual(self.f.status()["state"], "started")


class MatrixIndex(unittest.TestCase):
    def test_hosted_matrix_proof_keeps_program(self):
        f = idx.IndexTests()
        self.addCleanup(f.doCleanups)
        f.setUp()
        row = {
            **idx.receipt(idx.A, "1", "host"),
            "compute_type": "matrix_compute",
            "program_sha256": "1" * 64,
            "input_sha256": "2" * 64,
            "engine": "remote_gpu",
            "simulated": False,
            "computation_verified": True,
        }
        for invalid in (
            dict(row, engine="local_cpu"),
            dict(row, simulated=True),
            dict(row, program_sha256=None),
        ):
            with self.assertRaises(ValueError):
                update(f.root, ident=idx.ID, receipts=[invalid])
        result = update(f.root, ident=idx.ID, receipts=[row])
        proof = result["plans"][idx.A.key]["shards"][row["task_id"]][row["attempt_id"]]
        self.assertEqual(proof["program_sha256"], row["program_sha256"])
        self.assertIs(proof["computation_verified"], True)
        self.assertEqual(proof["compute_type"], "matrix_compute")


if __name__ == "__main__":
    unittest.main()
