"""Lockstep tests using the real pinned Finance code and its private synthetic transports."""

from dataclasses import replace
from hashlib import sha256
import json
from pathlib import Path
import subprocess
import sys
import threading
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch

REPO = Path(__file__).resolve().parents[1]
sys.path[:0] = [str(REPO / p) for p in ("scripts", "finance/python", "finance/tests")]

import production_research_dispatcher as dispatcher  # noqa: E402
import research_admission as a  # noqa: E402
import research_routing as routing  # noqa: E402
import test_ingest_drive_colab as fixture  # noqa: E402
from fertile_finance.runtime.research import drive_colab as api  # noqa: E402
from fertile_finance.core.study_v4 import build_synthetic_v4_pair  # noqa: E402


class StagedProjection(unittest.TestCase):
    def test_real_node_archive_and_quarantined_revision(self):
        import tempfile
        import node_runtime

        stage = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        node_runtime.source_files(stage, REPO)
        library = stage / "release/finance/python"
        subprocess.run(
            [
                sys.executable,
                "-I",
                "-B",
                "-c",
                """
from decimal import Decimal
from pathlib import Path
import sys
import unittest
library = Path(sys.argv[1])
sys.path[:0] = [str(library), sys.argv[2]]
from fertile_finance.data_layer.research_drive_snapshot import extract_macro_archive_records
if extract_macro_archive_records([]) != []:
    raise ValueError("empty archive produced records")
row = dict(event_id="first", series_id="demo", period="2026-11",
           revision_seq=1, value="101.4", release_ts_ns=100)
new = dict(row, event_id="next", revision_seq=2, value="203.1",
           release_ts_ns=200, first_available_ts_ns=201, recorded_ts_ns=202)
bad = dict(new, event_id="excluded", quarantined=True)
rows = extract_macro_archive_records([row, new, bad])
if [(r.event_id, r.value) for r in rows] != [("first", Decimal("101.4")), ("next", Decimal("203.1"))]:
    raise ValueError("node projection lost a revision or included quarantine")
# Use the pinned dual-replica archive fixtures, including their clock assertions.
suite = unittest.defaultTestLoader.loadTestsFromName("test_macro_archive_projection")
result = unittest.TextTestRunner().run(suite)
if not result.testsRun or not result.wasSuccessful() or result.skipped:
    raise ValueError("offline archive fixture failed")
for name, module in sys.modules.copy().items():
    if name.startswith("fertile_finance.") and getattr(module, "__file__", None):
        if not Path(module.__file__).resolve().is_relative_to(library):
            raise ImportError("Finance import outside staged package")
""",
                str(library),
                str(REPO / "finance/tests"),
            ],
            check=True,
        )


class Recovery(unittest.TestCase):
    def test_only_ledger_owned_sessions_are_stopped_even_on_crash(self):
        import tempfile
        from fertile_finance.runtime.research import colab_reaper as reap

        root = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        folder = (root / a.DIRECTORY).parent
        folder.mkdir(mode=0o700, parents=True)
        ledger = reap.ColabSessionLedger(folder / "colab_sessions.sqlite")
        self.addCleanup(ledger.close)
        ours, other = "research-" + "a" * 16, "research-" + "b" * 24
        account = "c" * 64
        now = api.clock()
        ledger.reserve_session(
            session_name=ours,
            account_digest=account,
            plan_digest="d" * 64,
            shard_id="0",
            allocated_tier="CPU",
            estimated_vram_mb=0,
            reserved_cu="1.0",
            lease_expires_at=now + 120,
            pre_existing_endpoints=("foreign",),
            now_ts=now,
        )
        ledger.bind_endpoint_and_state(
            ours, endpoint="owned", lifecycle_state="running", now_ts=now
        )
        server = {
            "owned": reap.ColabServerSession("owned", ours, "CPU"),
            "foreign": reap.ColabServerSession("foreign", other, "CPU"),
        }
        cli = Mock()
        cli.checked_sessions.side_effect = lambda: (
            dict(server),
            reap.ColabUsageReport(len(server), "20.0"),
        )
        cli.stop_session.side_effect = lambda name: (
            server.pop("owned") if name == ours else self.fail("foreign session")
        )
        safe = routing.OwnedSessions(cli, ledger, reap.ACTIVE_SESSION_STATES)
        safe.verify_version_and_account(account)
        with self.assertRaisesRegex(a.Refused, "stop_sessions_first"):
            a.enroll(root, "2", now=now)
        self.assertFalse((root / a.DIRECTORY).exists())
        with self.assertRaisesRegex(a.Refused, "ownership_unconfirmed"):
            safe.stop_session(other)
        with self.assertRaisesRegex(a.Refused, "account_changed"):
            safe.verify_version_and_account("e" * 64)
            safe.checked_sessions()
        safe.verify_version_and_account(account)
        reaper = reap.OrphanSessionReaper(
            cli=safe, ledger=ledger, status_json_path=folder / "status.json"
        )
        result = reaper.reap_once(now_ts=now + 5, assume_controller_crashed=True)
        self.assertEqual(list(result.reaped_sessions), [ours])
        cli.stop_session.assert_called_once_with(ours)
        self.assertEqual(set(server), {"foreign"})
        self.assertEqual(safe.checked_sessions()[1].active_assignments, 1)
        self.assertEqual(ledger.list_sessions()[0].lifecycle_state, "reaped")

    def test_anonymous_or_ambiguous_endpoint_is_not_a_lease(self):
        from fertile_finance.runtime.research import colab_reaper as reap

        ledger = Mock()
        ledger.list_sessions.return_value = []
        cli = Mock()
        safe = routing.OwnedSessions(cli, ledger, reap.ACTIVE_SESSION_STATES)
        safe.verify_version_and_account("a" * 64)
        cli.checked_sessions.return_value = (
            {"unknown": reap.ColabServerSession("unknown", "?", "CPU")},
            reap.ColabUsageReport(1),
        )
        with self.assertRaisesRegex(a.Refused, "ownership_unconfirmed"):
            safe.stop_session("unknown")
        cli.stop_session.assert_not_called()


class Historical(unittest.TestCase):
    def test_only_reduce_an_existing_registry_entry_and_propagate_independently(self):
        from contextlib import closing
        from dataclasses import asdict
        import json
        import sqlite3
        import tempfile

        from fertile_finance.core.research_plan import encode
        from fertile_finance.core.study_evidence import sample_request
        from fertile_finance.core.study_request import example
        from fertile_finance.runtime.research.exchange import Exchange
        from fertile_finance.runtime.research.reporting import propagate_stops, sync
        from fertile_finance.runtime.research.storage import Local
        import research_control

        root = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        registry = root / "data/research"
        state = Local(registry / "research-v2")
        db = self.enterContext(closing(sqlite3.connect(state.root / "requests.sqlite")))
        db.executescript((REPO / "finance/sql/research-requests.sql").read_text())
        requests = (
            example(4102444800),
            replace(
                sample_request("intraday-direction-v1", 4102444800), research_id="event"
            ),
        )
        with db:
            for r in requests:
                db.execute(
                    "INSERT INTO requests VALUES(?,?,?,?,?)",
                    (
                        r.key,
                        r.research_id,
                        r.version,
                        encode(asdict(r)).decode(),
                        api.clock(),
                    ),
                )
        exchange = Exchange.connect(Local(root / "publisher"), None, root / "share")
        sync(exchange, registry)
        for r in requests:
            with self.subTest(protocol=r.schema):

                def issue(action, **fields):
                    raw = dict(protocol=r.schema, sha256=r.key, action=action, **fields)
                    return research_control.apply(
                        root, json.dumps(raw).encode(), now=api.clock()
                    )

                self.assertEqual(issue("status")["state"], "active")
                first = issue("pause", expected_revision=0)
                self.assertEqual(first["state"], "paused")
                self.assertEqual(issue("pause", expected_revision=0), first)
                with self.assertRaisesRegex(a.Refused, "legacy_restrictions_only"):
                    issue("resume", expected_revision=1)
                with self.assertRaisesRegex(a.Refused, "stale_revision"):
                    issue("cancel", expected_revision=0)
                # A damaged status projection cannot prevent a stop.
                with db:
                    db.execute(
                        "UPDATE summaries SET snapshot='broken' WHERE digest=?",
                        (r.key,),
                    )
                final = issue("cancel", expected_revision=1)
                self.assertEqual(
                    (final["state"], final["remote_confirmation"]),
                    ("cancelled", "unknown"),
                )
                self.assertEqual(propagate_stops(exchange, registry, r.key), 0)
                self.assertEqual(issue("status")["revision"], 2)
        self.assertEqual(db.execute("SELECT COUNT(*) FROM controls").fetchone()[0], 4)


class Routing(unittest.TestCase):
    def setUp(self):
        f = fixture.Ingest()
        self.addCleanup(f.doCleanups)
        f.setUp()
        self.f = f
        (f.root / "data").mkdir(mode=0o700, exist_ok=True)
        self.owner = a.enroll(f.root, "2", now=api.clock())
        f.setup_cli()
        f.job()
        self.task = f.submit()
        self.req = routing.bundle(self.task)

    def publish(self, **grants):
        route = a.hosted_route(
            api.digest(("fixture" + "@" + "research.invalid").encode()),
            self.f.inbox.folder_id,
            self.f.data.folder_id,
            self.f.outbox.folder_id,
        )
        self.owner.publish(
            self.req,
            "1",
            self.task.expires,
            now=api.clock(),
            hosted_use=dict(route_sha256=route, **(grants or {"ibkr": "d" * 64})),
        )

    def status(self):
        return self.owner.status(self.req, now=api.clock())["state"]

    def controller(self):
        f = self.f
        machine = api.DriveColab(
            f.local, api.digest(("fixture" + "@" + "research.invalid").encode())
        )
        return routing.admitted_controller(
            api,
            a.installation(f.root),
            f.tasks,
            f.pool,
            f.inbox,
            f.outbox,
            machine,
            f.health,
            threading.Event(),
        )

    def blocked_without_pool_access(self, controller):
        try:
            self.f.sample()
            controller.poll()
        finally:
            controller.close()
        status = self.f.tasks.status(self.task.sha)
        self.assertEqual((status["state"], status["reason"]), ("BLOCKED", "permission"))
        self.assertEqual(self.f.data.reads, [])
        self.assertEqual(self.f.data.items, {})
        self.assertFalse((self.f.root / "calls").exists())
        self.assertEqual(self.owner.balance(now=api.clock()).held_micro_cu, 0)
        self.assertEqual(self.status(), "unclaimed")

    def test_account_change_stops_before_pool_synchronization(self):
        self.publish()
        controller = self.controller()
        controller.machine.account = "b" * 64
        self.blocked_without_pool_access(controller)

    def test_changed_drive_folder_cannot_inherit_an_approval(self):
        self.publish()
        self.f.data.folder_id = "synthetic_replacement"
        self.blocked_without_pool_access(self.controller())

    def test_partial_symbols_cannot_waive_the_second_provider(self):
        self.f.inbox.items.clear()
        self.task = self.f.submit(option_roots=["SYN"], allow_partial_symbols=True)
        self.req = routing.bundle(self.task)
        self.assertTrue(self.task.options and self.task.symbols)
        self.publish()
        self.blocked_without_pool_access(self.controller())

    def test_theta_only_target_uses_the_licensed_option_path_without_an_ibkr_grant(
        self,
    ):
        self.f.inbox.items.clear()
        self.task = self.f.submit(asset_type="option")
        self.req = routing.bundle(self.task)
        self.publish(thetadata="e" * 64)
        controller = self.controller()
        try:
            self.f.sample(theta_ready=False)
            controller.poll()
        finally:
            controller.close()
        self.assertTrue(self.f.data.reads)
        self.assertTrue(
            all(k.startswith("thetadata.options.") for k in self.f.data.reads)
        )
        self.assertEqual(self.f.tasks.status(self.task.sha)["reason"], "resources")
        self.assertFalse((self.f.root / "calls").exists())

    def test_reviewed_pair_checks_both_sources_and_does_not_run_on_missing_quotes(self):
        self.f.inbox.items.clear()
        self.task = self.f.submit(option_roots=["SYN"])
        self.req = routing.bundle(self.task)
        self.publish(ibkr="d" * 64, thetadata="e" * 64)
        controller = self.controller()
        try:
            self.f.sample(theta_ready=False)
            controller.poll()
        finally:
            controller.close()
        self.assertEqual(
            {name.split(".")[0] for name in self.f.data.reads}, {"ibkr", "thetadata"}
        )
        self.assertEqual(self.f.tasks.status(self.task.sha)["verified"], 1)
        self.assertEqual(self.status(), "unclaimed")
        self.assertFalse((self.f.root / "calls").exists())

    def test_revoke_after_metadata_prevents_the_object_body_upload(self):
        self.publish()
        controller = self.controller()
        original = self.f.data.store_file

        def revoke(name, body):
            saved = original(name, body)
            self.owner.control(self.req, "revoke", now=api.clock())
            return saved

        self.f.data.store_file = revoke
        try:
            self.f.sample()
            controller.poll()
            controller.poll()
        finally:
            controller.close()
        self.assertEqual(len(self.f.data.items), 1)
        self.assertTrue(next(iter(self.f.data.items)).endswith(".json"))
        self.assertEqual(self.f.tasks.status(self.task.sha)["state"], "CANCELLED")
        self.assertEqual(self.owner.balance(now=api.clock()).held_micro_cu, 0)
        self.assertFalse((self.f.root / "calls").exists())

    def test_published_once_only_consume_after_resume_and_verify_release(self):
        f = self.f
        c = self.controller()
        c.poll()
        self.assertFalse((f.root / "calls").exists())
        self.publish()
        self.owner.control(self.req, "pause", now=api.clock())
        c.poll()
        self.assertEqual(self.status(), "unclaimed")
        self.assertFalse((f.root / "calls").exists())
        self.owner.control(self.req, "resume", now=api.clock())
        f.sample()
        c.poll()
        c.close()
        receipt = f.outbox.items[f"receipt-{self.task.sha}.json"]
        self.assertEqual(api.document(receipt)["state"], "COMPLETED")
        self.assertEqual(self.status(), "released")
        self.assertEqual(self.owner.balance(now=api.clock()).held_micro_cu, 1_000_000)
        self.owner.settle(
            self.req,
            1,
            now=api.clock(),
            receipt_sha=sha256(receipt).hexdigest(),
            meter_sha="a" * 64,
            charged="0.5",
        )
        c = self.controller()
        c.poll()
        c.close()
        calls = (f.root / "calls").read_text().splitlines()
        self.assertEqual((calls.count("new"), calls.count("stop")), (1, 1))
        self.assertEqual(
            self.owner.balance(now=api.clock()), a.Balance(2_000_000, 0, 500_000)
        )

    def test_restart_unknown_release_and_withdrawal_cannot_reallocate(self):
        f = self.f
        self.publish()
        (f.root / "stop-blocked").touch()
        f.sample()
        c = self.controller()
        c.poll()
        c.executor.shutdown(wait=True)
        self.assertIsNotNone(f.tasks.active())
        self.assertEqual(self.status(), "started")
        self.owner.control(self.req, "revoke", now=api.clock())
        c = self.controller()
        c.poll()
        self.assertEqual(self.status(), "started")
        self.assertEqual(f.tasks.status(self.task.sha)["reason"], "verifying_release")
        (f.root / "stop-blocked").unlink()
        c.poll()
        c.close()
        self.assertEqual(self.status(), "released")
        self.assertIsNone(f.tasks.active())
        self.assertEqual((f.root / "calls").read_text().splitlines().count("new"), 1)
        self.assertEqual(
            self.owner.status(self.req, now=api.clock())["control"], "revoked"
        )

    def test_failed_remote_claim_consumes_generation_without_machine(self):
        self.f.outbox.refuse = "claim-"
        self.publish()
        c = self.controller()
        self.f.sample()
        c.poll()
        c.close()
        self.assertEqual(self.status(), "released")
        self.assertNotIn("new", (self.f.root / "calls").read_text().splitlines())
        self.assertEqual(self.f.tasks.status(self.task.sha)["state"], "FAILED")

    def test_revoke_during_claim_write_prevents_allocation_and_keeps_receipt(self):
        self.publish()
        controller = self.controller()
        original = self.f.outbox.put

        def revoke(name, body):
            result = original(name, body)
            if name.startswith("claim-"):
                self.owner.control(self.req, "revoke", now=api.clock())
            return result

        self.f.outbox.put = revoke
        self.f.sample()
        try:
            # Do not let the next poll hide the race between claim and machine start.
            controller.discover()
            (row,) = self.f.tasks.tasks()
            controller.advance(self.task, row)
        finally:
            controller.close()
        calls = (self.f.root / "calls").read_text().splitlines()
        self.assertFalse({"new", "upload", "exec"} & set(calls))
        self.assertEqual(self.status(), "released")
        receipt = self.f.outbox.items[f"receipt-{self.task.sha}.json"]
        self.assertEqual(api.document(receipt)["state"], "CANCELLED")
        self.assertEqual(
            self.owner.balance(now=api.clock()), a.Balance(2_000_000, 1_000_000, 0)
        )

    def test_revoke_during_allocation_prevents_upload_and_releases_once(self):
        from fertile_finance.runtime.research import machine

        self.publish()
        controller = self.controller()
        original = machine._colab

        def revoke(local, command, *args, **kwargs):
            result = original(local, command, *args, **kwargs)
            if command == "new":
                self.owner.control(self.req, "revoke", now=api.clock())
            return result

        self.f.sample()
        with patch.object(machine, "_colab", revoke):
            try:
                controller.discover()
                (row,) = self.f.tasks.tasks()
                controller.advance(self.task, row)
            finally:
                controller.close()
        calls = (self.f.root / "calls").read_text().splitlines()
        self.assertEqual((calls.count("new"), calls.count("stop")), (1, 1))
        self.assertFalse({"upload", "exec"} & set(calls))
        self.assertIsNone(self.f.tasks.active())
        self.assertEqual(self.status(), "released")
        self.assertEqual(self.f.tasks.status(self.task.sha)["state"], "CANCELLED")

    def test_drive_cancellation_while_paused_is_terminal(self):
        self.publish()
        self.owner.control(self.req, "pause", now=api.clock())
        self.f.inbox.put(
            f"cancel-{self.task.sha}.json",
            api.canonical(
                dict(schema="colab-cancel.v1", manifest_sha256=self.task.sha)
            ),
        )
        c = self.controller()
        c.poll()
        c.close()
        self.assertEqual(self.f.tasks.status(self.task.sha)["state"], "CANCELLED")
        self.assertFalse((self.f.root / "calls").exists())

    def test_managed_real_branch_never_runs_the_synthetic_dispatcher(self):
        local, *_ = build_synthetic_v4_pair("factor_mining")
        plan = replace(local, execution_venue="hosted_colab")
        inbox = Mock()
        inbox.list_files.return_value = ["plans/1.json", "plans/2.json", "plans/3.json"]
        inbox.get_bytes.side_effect = [
            b"bad",
            local.canonical_bytes(),
            plan.canonical_bytes(),
        ]
        dis = SimpleNamespace(
            research_in=inbox, dispatch_plan=Mock(side_effect=AssertionError)
        )
        self.owner.publish(routing.managed(plan), "2", plan.expires_at, now=api.clock())
        results, skipped = dispatcher._poll_plans(
            dis, root=self.f.root, now_ts=api.clock(), offline=False
        )
        self.assertEqual(skipped, 2)
        self.assertEqual(results, [routing.HeldPlan(plan.key, "program_required")])
        self.assertEqual(self.owner.balance(now=api.clock()).held_micro_cu, 0)
        dis.dispatch_plan.assert_not_called()

    def test_optional_views_are_scoped_and_failure_does_not_repeat_admission(self):
        from contextlib import redirect_stderr
        from io import StringIO

        root = self.f.root
        plans = Mock()
        target = root / "run/research-dispatcher/views"
        self.assertEqual(dispatcher.projection_options(lambda: None, root), {})
        self.assertFalse(target.exists())
        with self.assertRaises(dispatcher.DispatcherIsolationError):
            dispatcher.validate_environment({"FINANCE_RESEARCH_VIEWS_ROOT": str(target)})
        module = "fertile_finance.runtime.research.plan_views"
        with patch.dict(sys.modules, {module: plans}):
            options = dispatcher.projection_options(lambda *, projection_root=None: None, root)
            self.assertEqual(options, {"projection_root": target})
            self.assertEqual(target.stat().st_mode & 0o777, 0o700)
            now = api.clock()
            plan = replace(build_synthetic_v4_pair("factor_mining")[0], execution_venue="hosted_colab")
            self.owner.publish(routing.managed(plan), "2", plan.expires_at, now=now)
            inbox = Mock()
            inbox.list_files.return_value = [f"plans/{plan.key}.json"]
            inbox.get_bytes.return_value = plan.canonical_bytes()
            held = routing.HeldPlan(plan.key, "program_required")
            dis = SimpleNamespace(research_in=inbox, dispatch_plan=Mock(), **options)
            error = StringIO()
            plans.publish_held_plan.side_effect = OSError("private provider diagnostic")
            with redirect_stderr(error):
                outcomes = dispatcher._poll_plans(dis, root=root, now_ts=now, offline=False)
            self.assertEqual(outcomes, ([held], 0))
            plans.publish_held_plan.assert_called_once_with(target, plan, reason=held.status, now_ts=now)
            self.assertNotIn("private provider", error.getvalue())
            inbox.get_bytes.assert_called_once()
            dis.dispatch_plan.assert_not_called()
            self.assertEqual(self.owner.balance(now=now).held_micro_cu, 0)

            pause = root / "data/research-dispatcher/paused"
            pause.touch()
            status = {"last_orphan_reap_at": now}
            dispatcher.publish_view(dis, root, now, capacity=status)
            plans.publish_dispatcher_capacity.assert_called_once_with(
                target, status, accepting=False, now_ts=now
            )
            dispatcher.publish_view(dis, root, now, held=(plan, held))
            plans.publish_held_plan.assert_called_once()
            pause.unlink()
            dis.projection_root = root / "data/research"
            dispatcher.publish_view(dis, root, now, capacity=status)
            plans.publish_dispatcher_capacity.assert_called_once()
            target.rmdir()
            target.symlink_to(root / "data")
            with redirect_stderr(error):
                self.assertEqual(dispatcher.projection_options(lambda projection_root: None, root), {})

    def test_selected_finance_can_publish_only_local_recovery_and_held_evidence(self):
        from fertile_finance.runtime.research import colab_dispatcher, colab_reaper

        root = self.f.root

        def original_inbox():
            return {
                path: sha256(path.read_bytes()).digest()
                for path in (root / "data/research").rglob("*") if path.is_file()
            }

        before = original_inbox()
        views = root / "run/research-dispatcher/views"
        options = dispatcher.projection_options(colab_dispatcher.ParallelColabDispatcher, root)
        if not Path(colab_dispatcher.__file__).with_name("plan_views.py").is_file():
            self.assertEqual(options, {})
            self.assertFalse(views.exists())
            return
        self.assertEqual(options, {"projection_root": views})
        now = api.clock()
        plan = replace(build_synthetic_v4_pair("factor_mining")[0], execution_venue="hosted_colab")
        self.owner.publish(routing.managed(plan), "2", plan.expires_at, now=now)
        inbox = Mock()
        inbox.list_files.return_value = [f"plans/{plan.key}.json"]
        inbox.get_bytes.return_value = plan.canonical_bytes()
        runtime = SimpleNamespace(research_in=inbox, dispatch_plan=Mock(), **options)
        cli = Mock()
        cli.checked_sessions.return_value = ({}, colab_reaper.ColabUsageReport(0, "9.25"))
        ledger = colab_reaper.ColabSessionLedger((root / a.DIRECTORY).parent / "colab_sessions.sqlite")
        self.addCleanup(ledger.close)
        status = views.parent / "dispatcher-status.json"
        reaper = colab_reaper.OrphanSessionReaper(cli=cli, ledger=ledger, status_json_path=status)
        report = reaper.reap_once(now_ts=now)
        dispatcher.publish_view(runtime, root, now, capacity=report.dispatcher_status)
        outcomes = dispatcher._poll_plans(runtime, root=root, now_ts=now, offline=False)
        self.assertEqual(outcomes, ([routing.HeldPlan(plan.key, "program_required")], 0))
        entry = views / "plan-views" / f"{plan.key}.json"
        capacity = views / "capacity/dispatcher.v1.json"
        for path in (entry, capacity):
            self.assertEqual(path.stat().st_mode & 0o777, 0o600)
            self.assertEqual(path.parent.stat().st_mode & 0o777, 0o700)
        record = json.loads(entry.read_bytes())
        self.assertEqual(record["canonical"].encode(), plan.canonical_bytes())
        self.assertEqual(record["plan_digest"], plan.key)
        self.assertEqual(record["status"], "program_required")
        current = json.loads(capacity.read_bytes())["dispatcher"]
        self.assertEqual(current["last_orphan_reap_at"], report.dispatcher_status["last_orphan_reap_at"])
        self.assertEqual(current["remaining_daily_cu"], report.dispatcher_status["remaining_daily_cu"])
        self.assertNotEqual(current["status"], "disabled")
        (root / "data/research-dispatcher/paused").touch()
        dispatcher.publish_view(runtime, root, now, capacity=report.dispatcher_status)
        self.assertEqual(json.loads(capacity.read_bytes())["dispatcher"]["status"], "disabled")
        self.assertEqual(json.loads(status.read_bytes()), report.dispatcher_status)
        self.assertEqual(original_inbox(), before)
        runtime.dispatch_plan.assert_not_called()
        self.assertEqual(self.owner.balance(now=now).held_micro_cu, 0)


if __name__ == "__main__":
    unittest.main()
