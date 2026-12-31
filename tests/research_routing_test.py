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

    def test_old_pinned_controller_is_only_reaped_and_flushed(self):
        legacy = Mock(spec=["reap", "flush", "poll", "launch"])
        routing.settle(legacy, api, self.f.root, {})
        legacy.reap.assert_called_once_with()
        legacy.flush.assert_called_once_with()
        legacy.poll.assert_not_called()
        legacy.launch.assert_not_called()

    def test_remote_manifest_cannot_be_claimed_even_with_a_fully_approved_account(self):
        self.publish()
        c = self.controller()
        self.addCleanup(c.close)
        for action in (None, "pause", "resume", "revoke"):
            if action:
                self.owner.control(self.req, action, now=api.clock())
            routing.settle(c, api, self.f.root, {})
            self.assertFalse(self.f.tasks.known(self.task.sha))
            self.assertIsNone(self.f.tasks.active())
            self.assertFalse((self.f.root / "calls").exists())
            self.assertEqual(self.owner.balance(now=api.clock()).held_micro_cu, 0)
        with self.assertRaisesRegex(RuntimeError, "retired_coordinator"):
            c.ledger.claim(self.task, "forbidden", b"claimed", api.clock())

    def test_journaled_request_needs_a_new_grant_and_does_not_restart_compute(self):
        self.publish()
        raw = self.f.inbox.get("manifest-" + self.task.sha + ".json", 65536)
        self.f.tasks.discover(self.task, raw, api.clock())
        c = self.controller()
        self.addCleanup(c.close)
        routing.settle(c, api, self.f.root, {})
        self.assertEqual(len(self.f.tasks.tasks()), 1)
        self.owner.control(self.req, "pause", now=api.clock())
        self.f.inbox.put(
            f"cancel-{self.task.sha}.json",
            fixture.canonical(dict(schema="colab-cancel.v1", manifest_sha256=self.task.sha)),
        )
        if hasattr(c, "drain"):
            routing.settle(c, api, self.f.root, {})
            self.assertEqual(self.f.tasks.status(self.task.sha)["state"], "CANCELLED")
        self.assertFalse((self.f.root / "calls").exists())
        self.assertIsNone(self.f.tasks.active())
        self.assertEqual(self.owner.balance(now=api.clock()).held_micro_cu, 0)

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
