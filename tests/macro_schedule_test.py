"""Private temporary state and deterministic subprocess substitutes only."""

import json
from datetime import datetime
import os
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import Mock, patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))
from host_config import private_dir, write, read
from production_macro import schedule, dispatch, due, clock


def today(text):
    return datetime.fromisoformat(text)


class Schedule(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.private = private_dir(self.root / "secrets")
        self.config = self.private / "macro-schedule.json"
        self.event = dict(
            event_id="release-1",
            series="PCE",
            period="2025-03",
            unit="index",
            scheduled_at="2025-04-04T08:30:00-04:00",
            allowed_domains=["example.org"],
            evidence=dict(enabled=True, license="local", until="2027-01-01"),
            source_ref="https://www.bea.gov/news/schedule",
            windows=["pre_release", "pre_market", "after_close", "follow_up", "weekly"],
        )
        self.policy = dict(
            enabled=True,
            license="local",
            until="2027-01-01",
            interval=86400,
            retry=300,
            max_daily=4,
            mode="official",
            events=["release-1"],
        )
        self.cfg = {
            "schema": "macro-schedule.v1",
            "sources": {"prices": self.policy},
            "events": [self.event],
            "web": False,
        }
        self.now = today("2025-04-04T12:09:00Z")
        self.run = Mock(return_value={"status": "published"})
        private_dir(self.root / "data")
        private_dir(self.root / "data/market-radar")
        self.release = self.root / "release"

    def save(self):
        write(self.config, json.dumps(self.cfg).encode())
        for name in self.cfg["sources"]:
            write(
                self.private / f"macro-{name}.json",
                json.dumps({"series": {name: {"license": "local"}}}).encode(),
            )

    def tick(self, name="prices", now=None):
        self.save()
        return dispatch(
            self.root,
            self.release,
            name,
            now=now or self.now,
            run=self.run,
            session=lambda day: day.weekday() < 5,
        )

    def test_interruption_after_staging_recovers_despite_source_limit_and_weekly_interval(
        self,
    ):
        self.policy.update(max_daily=1, interval=604800)
        self.run.side_effect = [{"status": "staged"}, {"status": "published"}]
        folder = self.root / "macro-jobs/prices"

        def interrupt(path, data):
            if path.name == "pending" and self.run.call_count == 1:
                raise SystemExit("lost power after staging")
            write(path, data)

        with patch("production_macro.write", side_effect=interrupt):
            with self.assertRaises(SystemExit):
                self.tick()
        self.assertEqual(
            json.loads(read(folder / "daily/status.json"))["status"], "staged"
        )
        self.assertTrue((folder / "pending").exists())
        self.assertEqual(self.tick(now=today("2025-04-04T12:09:30Z")), "waiting")
        self.assertEqual(self.tick(now=today("2025-04-04T12:14:00Z")), "published")
        self.assertEqual(self.run.call_args.args[0][-1], "resume")
        self.assertEqual(json.loads(read(folder / "quota.json"))["attempts"], 1)
        self.assertEqual(self.tick(now=today("2025-04-04T12:15:00Z")), "waiting")
        self.assertFalse((folder / "pending").exists())
        self.assertEqual(self.run.call_count, 2)

    def test_history_wait_does_not_exhaust_daily_budget_or_claim_completion(self):
        self.policy.update(max_daily=1)
        self.run.side_effect = [{"status": "deferred", "sent": False}, {"status": "published"}]
        self.assertEqual(self.tick(), "deferred")
        folder = self.root / "macro-jobs/prices"
        self.assertEqual(json.loads(read(folder / "quota.json"))["attempts"], 0)
        self.assertFalse((folder / "pending").exists())
        env = self.run.call_args.args[1]
        self.assertEqual(env["FINANCE_BACKFILL_HEALTH"], str(self.root / "run/production/backfill.json"))
        self.assertEqual(self.tick(), "published")
        self.assertEqual(json.loads(read(folder / "quota.json"))["attempts"], 1)

    def test_veto_after_partial_download_keeps_quota_and_retry_delay(self):
        self.policy.update(max_daily=1)
        self.run.return_value = {"status": "deferred", "sent": True}
        self.assertEqual(self.tick(), "deferred")
        folder = self.root / "macro-jobs/prices"
        self.assertEqual(json.loads(read(folder / "quota.json"))["attempts"], 1)
        self.assertEqual(self.tick(), "waiting")
        self.assertEqual(self.tick(now=today("2025-04-04T12:20:00Z")), "limited")
        self.assertEqual(self.run.call_count, 1)

    def test_missing_durable_intent_does_not_start_collector(self):
        def no_space(path, data):
            if path.name == "pending":
                raise OSError("no space")
            write(path, data)

        with patch("production_macro.write", side_effect=no_space):
            with self.assertRaises(OSError):
                self.tick()
        self.run.assert_not_called()

    def test_interrupted_invocation_reconciles_then_retries_if_nothing_was_staged(self):
        urgent = today("2025-04-04T12:31:00Z")
        self.run.side_effect = [
            SystemExit("killed"),
            {"status": "empty"},
            {"status": "unchanged"},
        ]
        with self.assertRaises(SystemExit):
            self.tick(now=urgent)
        self.policy["enabled"] = False
        self.assertEqual(self.tick(now=today("2025-04-04T12:36:00Z")), "disabled")
        self.policy["enabled"] = True
        self.policy["until"] = "2025-04-03"
        self.assertEqual(self.tick(now=today("2025-04-04T12:37:00Z")), "expired")
        self.assertEqual(self.run.call_count, 1)
        self.policy["until"] = "2027-01-01"
        self.assertEqual(self.tick(now=today("2025-04-04T12:38:00Z")), "empty")
        self.assertEqual(self.run.call_args.args[0][-1], "resume")
        self.assertEqual(self.tick(now=today("2025-04-04T12:39:00Z")), "unchanged")
        self.assertIn("--stage-only", self.run.call_args.args[0])
        self.assertFalse((self.root / "macro-jobs/prices/pending").exists())

    def test_publishing_rechecks_archive_binding_and_retains_unconfirmed_batch(self):
        self.run.side_effect = [
            {"status": "staged"},
            {"status": "empty"},
            {"status": "current"},
        ]
        self.assertEqual(self.tick(), "staged")
        marker = self.root / "macro-jobs/prices/pending"
        old = read(marker)
        self.policy["mode"] = "fred"
        with self.assertRaises(ValueError):
            self.tick()
        self.policy["mode"] = "official"
        self.policy["license"] = "other"
        with self.assertRaises(ValueError):
            self.tick()
        self.policy["license"] = "local"
        self.save()
        config = self.private / "macro-prices.json"
        write(config, b'{"series":{"prices":{"license":"local","source":"new"}}}')
        with self.assertRaises(ValueError):
            dispatch(self.root, self.release, "prices", now=self.now, run=self.run)
        self.assertEqual(self.run.call_count, 1)
        self.assertEqual(read(marker), old)
        self.assertEqual(self.tick(), "failed")
        self.assertEqual(read(marker), old)
        self.assertEqual(self.tick(), "waiting")
        self.assertEqual(self.tick(now=today("2025-04-04T12:14:00Z")), "current")
        self.assertFalse(marker.exists())

    def test_publish_ack_interruption_keeps_pending_and_rechecks_idempotently(self):
        self.run.side_effect = [
            {"status": "staged"},
            SystemExit("interrupted"),
            {"status": "current"},
        ]
        self.assertEqual(self.tick(), "staged")
        with self.assertRaises(SystemExit):
            self.tick()
        self.assertEqual(self.tick(), "waiting")
        self.assertEqual(self.tick(now=today("2025-04-04T12:14:01Z")), "current")
        self.assertEqual(
            [x.args[0][-1] for x in self.run.call_args_list],
            ["--stage-only", "resume", "resume"],
        )
        self.assertFalse((self.root / "macro-jobs/prices/pending").exists())

    def test_legacy_marker_requires_resume_and_no_extra_collection(self):
        self.save()
        folder = private_dir(private_dir(self.root / "macro-jobs") / "prices")
        write(folder / "pending", b"1")
        self.assertEqual(self.tick(), "published")
        self.assertEqual(self.run.call_args.args[0][-1], "resume")
        self.assertFalse((folder / "pending").exists())
        self.assertFalse((folder / "quota.json").exists())

    def test_interrupted_source_without_a_fresh_health_receipt_is_retrying(self):
        from production_macro import health

        self.run.side_effect = [SystemExit("interrupted"), {"status": "empty"}]
        with self.assertRaises(SystemExit):
            self.tick()
        self.assertEqual(health(self.root, "prices", "starting"), "retrying")
        write(self.root / "macro-jobs/prices/health.json", b'{"status":"published"}')
        self.assertEqual(self.tick(), "waiting")
        self.assertEqual(health(self.root, "prices", "running"), "retrying")
        self.policy["until"] = "2025-04-03"
        self.assertEqual(self.tick(), "expired")
        self.assertEqual(health(self.root, "prices", "running"), "attention")
        self.policy["until"] = "2027-01-01"
        self.assertEqual(self.tick(now=today("2025-04-04T12:14:00Z")), "empty")
        self.assertEqual(health(self.root, "prices", "running"), "running")

    def test_failed_source_is_not_healthy_while_its_process_waits(self):
        from production_macro import health

        self.run.side_effect = [
            TimeoutError(),
            {"status": "empty"},
            {"status": "unchanged"},
        ]
        self.assertEqual(self.tick(), "failed")
        self.assertEqual(health(self.root, "prices", "running"), "retrying")
        self.assertEqual(self.tick(), "waiting")
        self.assertEqual(health(self.root, "prices", "starting"), "retrying")
        self.assertEqual(self.tick(now=today("2025-04-04T12:14:00Z")), "empty")
        self.assertEqual(self.tick(now=today("2025-04-04T12:14:30Z")), "unchanged")
        self.assertEqual(health(self.root, "prices", "running"), "running")
        self.policy["until"] = "2025-04-03"
        self.assertEqual(self.tick(), "expired")
        self.assertEqual(health(self.root, "prices", "running"), "attention")
        self.assertEqual(health(self.root, "prices", "retrying"), "retrying")

    def test_completed_stage_receipt_cannot_be_downgraded_after_marker_write_interruption(
        self,
    ):
        self.run.side_effect = [{"status": "staged"}, {"status": "empty"}]

        def interrupt(path, data):
            if path.name == "pending" and self.run.call_count == 1:
                raise SystemExit()
            write(path, data)

        with patch("production_macro.write", side_effect=interrupt):
            with self.assertRaises(SystemExit):
                self.tick()
        self.assertEqual(self.tick(now=today("2025-04-04T12:14:00Z")), "failed")
        self.assertTrue((self.root / "macro-jobs/prices/pending").exists())

    def test_changed_grant_must_still_use_a_boolean_enable_flag(self):
        def replace_grant(path, data):
            write(path, data)
            if path.name == "pending":
                self.policy["enabled"] = 1
                self.save()

        with patch("production_macro.write", side_effect=replace_grant):
            self.assertEqual(self.tick(), "failed")
        self.assertEqual(schedule(self.root), ())
        self.run.assert_not_called()

    def test_revocation_during_attempt_registration_prevents_both_commands(self):
        def revoke(path, data):
            write(path, data)
            if path.name == "pending" or path.parent.name == "publish":
                self.policy["enabled"] = False
                self.save()

        with patch("production_macro.write", side_effect=revoke):
            self.assertEqual(self.tick(), "failed")
            self.policy["enabled"] = True
            self.assertEqual(self.tick(now=today("2025-04-04T12:14:00Z")), "failed")
        self.run.assert_not_called()
        self.assertTrue((self.root / "macro-jobs/prices/pending").exists())

    def test_web_does_not_inherit_public_calendar_rights(self):
        self.cfg["web"] = True
        self.event["evidence"]["until"] = "2025-04-03"
        self.assertEqual(self.tick("web"), "waiting")
        del self.event["evidence"]
        self.assertEqual(self.tick("web"), "waiting")
        self.run.assert_not_called()
        self.assertEqual(self.tick(), "published")

    def test_denial_default_expiry_and_isolation(self):
        self.assertEqual(schedule(self.root), ())
        self.policy["enabled"] = False
        self.save()
        self.assertEqual(schedule(self.root), ())
        self.assertEqual(self.tick(), "disabled")
        self.policy.update(enabled=True, until="2025-04-03")
        self.assertEqual(self.tick(), "expired")
        self.run.assert_not_called()
        self.policy["until"] = "2027-01-01"
        self.cfg["sources"]["jobs"] = {**self.policy, "mode": "fred"}
        self.run.side_effect = [TimeoutError(), {"status": "published"}]
        self.assertEqual(self.tick(), "failed")
        self.assertEqual(self.tick("jobs"), "published")
        self.assertEqual(self.tick(), "waiting")
        self.assertEqual(self.run.call_count, 2)

    def test_event_wakes_daily_collection_and_budget_failure_cannot_block_it(self):
        self.cfg["web"] = True
        self.assertEqual(self.tick(), "published")
        self.run.return_value = {"status": "budget_exhausted"}
        self.assertEqual(self.tick("web"), "budget_exhausted")
        self.assertEqual(self.tick("web"), "waiting")
        self.run.return_value = {"status": "published"}
        self.assertEqual(self.tick(now=today("2025-04-04T12:31:00Z")), "published")
        self.assertEqual(self.run.call_count, 3)
        self.assertNotIn("WEB_OPENAI_CALENDAR_KEY", str(self.run.call_args))

    def test_window_reschedule_early_release_and_restart(self):
        self.cfg["web"] = True

        def web(args, env):
            self.assertNotIn("WEB_OPENAI_CALENDAR_KEY", env)
            job = json.loads(read(Path(args[2])))
            self.assertEqual(job["scheduled_at"], "2025-04-04T12:30:00Z")
            self.assertEqual(job["window"], "pre_release")
            return {"status": "missing"}

        self.run.side_effect = web
        with patch.dict(os.environ, {"WEB_OPENAI_CALENDAR_KEY": "not-a-real-key"}):
            self.assertEqual(self.tick("web"), "missing")
            self.assertEqual(self.tick("web"), "waiting")
        self.event["scheduled_at"] = "2025-04-04T09:30:00-04:00"
        self.event["released_at"] = "2025-04-04T13:03:00Z"
        self.assertEqual(self.tick("web", today("2025-04-04T13:04:00Z")), "waiting")
        self.assertEqual(self.run.call_count, 1)

    def test_staged_publish_resumes_and_source_limit_is_shared(self):
        self.policy["max_daily"] = 1
        self.run.side_effect = [{"status": "staged"}, {"status": "current"}]
        self.assertEqual(self.tick(), "staged")
        self.assertEqual(self.tick(), "current")
        self.assertIn("resume", self.run.call_args.args[0])
        self.assertEqual(self.tick(now=today("2025-04-04T12:31:00Z")), "limited")
        self.assertEqual(self.run.call_count, 2)

    def test_reject_mismatched_license_and_unverified_calendar(self):
        self.policy["license"] = "revoked"
        with self.assertRaises(ValueError):
            self.tick()
        self.cfg["web"] = True
        self.event["source_ref"] = "https://example.org/unreviewed"
        self.assertEqual(self.tick("web"), "waiting")
        self.run.assert_not_called()

    def test_rolling_report_with_web_disabled(self):
        self.assertEqual(self.tick(), "published")
        after_week = today("2025-04-06T14:00:00Z")
        self.assertEqual(self.tick("report", after_week), "ready")
        self.assertEqual(self.tick("report", after_week), "current")
        report = json.loads(read(self.root / "macro-jobs/report/2025-04-05.json"))
        self.assertEqual(report["events"][0]["status"], "missed")
        self.assertTrue(report["sources"]["prices"]["stale"])
        self.assertNotIn("allowed_domains", str(report))
        self.assertEqual(self.run.call_count, 1)

    def test_recorded_calendar_changes_and_cancellation(self):
        self.cfg["web"] = True
        self.event.update(calendar="dates", uid="uid")

        def stamp(when):
            return str(int(today(when).timestamp()) * 10**9)

        rows = [
            dict(
                release_id="uid",
                kind="capture",
                available_ns="1",
                details=dict(
                    status="CONFIRMED", scheduled_ns=stamp("2025-04-04T13:30:00Z")
                ),
            )
        ]
        archive = Mock()
        archive.source.return_value = "bea-calendar"
        archive.read.return_value = rows
        self.run.return_value = {"status": "missing"}
        with patch("importlib.import_module") as imported:
            imported.return_value.MacroArchive.return_value = archive
            self.assertEqual(self.tick("web"), "waiting")
            rows.append(
                dict(
                    release_id="uid",
                    kind="schedule_moved",
                    available_ns="2",
                    details=dict(
                        status="CONFIRMED", scheduled_ns=stamp("2025-04-04T12:30:00Z")
                    ),
                )
            )
            self.assertEqual(self.tick("web"), "missing")
            rows.append(dict(release_id="uid", kind="withdrawn", available_ns="3"))
            self.assertEqual(self.tick("web", today("2025-04-04T12:31:00Z")), "waiting")
            self.assertEqual(archive.read.call_args.kwargs["visibility"], "recorded")
            self.assertEqual(self.run.call_count, 1)

    def test_dst_market_sessions_and_weekend(self):
        self.assertEqual(clock("2025-03-07T08:30:00-05:00").hour, 13)
        self.assertEqual(clock("2025-03-14T08:30:00-04:00").hour, 12)
        event = {**self.event, "scheduled_at": "2025-04-06T08:30:00-04:00"}
        self.assertEqual(
            list(due(event, today("2025-04-06T12:10:00Z"), lambda d: False)),
            ["pre_release"],
        )
        self.assertEqual(
            list(due(event, today("2025-04-04T12:45:00Z"), lambda d: True)),
            ["pre_market"],
        )
        self.assertEqual(
            list(due(event, today("2025-04-04T20:45:00Z"), lambda d: True)),
            ["after_close"],
        )
        with self.assertRaises(ValueError):
            clock("2025-03-07T08:30:00")


if __name__ == "__main__":
    unittest.main()
