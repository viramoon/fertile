"""Private, synthetic-only checks for the optional observation loop."""

import json
import os
from pathlib import Path
import sqlite3
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

HERE = Path(__file__).resolve().parent
sys.path[:0] = [str(HERE.parent / "scripts"), str(HERE)]
from diagnostic_events import EvidenceError, HOUR, encoded, load, record_checks
from host_config import write
from observation_drive import Drive
from observation_feedback import MemoryDrive
from observation_inputs import MINUTE, identity, projection, sample, task_summary
import observation_store
from observation_store import (
    DAY,
    cleanup,
    connect,
    context,
    cycle,
    expire_sources,
    status,
    sync,
)

NOW = 20800 * DAY - HOUR


def normal(*args):
    return dict(
        host={"queued": 1}, checks={"market:fresh": "ok"}, services={}, coverage={}
    ), {}


class Observations(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name).resolve()
        self.conf = load(self.root, {"FERTILE_RUN_MODE": "observation"})
        self.conf.data.mkdir()
        self.db = connect(self.conf)
        self.addCleanup(lambda: self.db.close())
        self.sources = self.conf.directory / "sources"
        self.sources.mkdir(mode=0o700)
        self.remote = MemoryDrive()

    def reopen(self):
        self.db.close()
        self.db = connect(self.conf)

    def reports(self, kind):
        return [
            json.loads(row[0])
            for row in self.db.execute(
                "SELECT body FROM objects WHERE kind=? ORDER BY at", (kind,)
            )
        ]

    def tick(self, at, **kwargs):
        return cycle(self.db, self.conf, at, sampler=normal, **kwargs)

    def test_complete_hour_gap_and_midnight(self):
        def export(conf, root, start, end):
            return projection(
                dict(
                    schema="finance.sources.v1",
                    start_ms=start,
                    end_ms=end,
                    invalid_records=0,
                    missing_hours=0,
                    sources=[],
                    collection=[],
                ),
                start,
                end,
            )

        for minute in range(60):
            self.tick(NOW + minute * MINUTE, sources=self.sources, export=export)
        self.tick(NOW + HOUR + 2 * MINUTE, sources=self.sources, export=export)
        self.reopen()
        self.tick(NOW + HOUR + 2 * MINUTE, sources=self.sources, export=export)
        missing, hour = self.reports("hourly")
        self.assertEqual((missing["samples"], missing["evidence"]), (0, "missing"))
        self.assertEqual((hour["samples"], hour["evidence"]), (60, "complete"))
        self.assertEqual(hour["host"]["queued"]["maximum"], 1)
        self.assertEqual(self.reports("daily")[0]["evidence"], "partial")
        self.assertFalse(status(self.db, NOW + 2 * HOUR)["fresh"])

    def test_repeat_recovery_trace_and_excluded_raw_data(self):
        for i, state in enumerate(("failed", "failed", "skipped", "ok", "failed")):
            record_checks(
                self.conf,
                {"market:fresh": {"state": state, "detail": "PRIVATE_EXAMPLE"}},
                NOW + 100 * i,
                10,
            )
        path = self.conf.directory / f"finance-{NOW // HOUR}.jsonl"
        write(
            path,
            encoded(
                dict(
                    v=1,
                    source="ibkr",
                    phase="feed",
                    mode="observation",
                    at_ms=NOW + 100,
                    code="minute_gap",
                    trace="a" * 32,
                )
            )
            + b'{"raw":"PRIVATE_EXAMPLE"}\n',
        )
        self.tick(NOW + 3 * MINUTE)
        self.reopen()
        self.tick(NOW + HOUR + 2 * MINUTE)
        event, closed, repeat, finance = sorted(
            self.reports("incidents"),
            key=lambda row: (
                row["service"] == "finance",
                row["first_ms"],
                row["count"],
            ),
        )
        self.assertEqual(event["event_id"], closed["event_id"])
        self.assertEqual((closed["count"], closed["recovery_ms"]), (2, 300))
        self.assertTrue(repeat["repeat"])
        self.assertEqual(
            context(self.db, closed["event_id"])["windows"][0]["missing_minutes"], 10
        )
        self.assertNotEqual(repeat["event_id"], closed["event_id"])
        self.assertEqual(finance["trace"], "a" * 32)
        row = self.reports("hourly")[-1]
        self.assertEqual(row["invalid_records"], 1)
        self.assertNotIn("PRIVATE_EXAMPLE", json.dumps(row))

    def test_source_disconnection_timeout_permission_and_restart(self):
        path = self.sources / f"sources-{NOW // HOUR}.jsonl"

        def record(at, code):
            return encoded(
                dict(
                    at_ms=at,
                    source="ibkr_history",
                    outcome=code,
                    private="PRIVATE_EXAMPLE",
                )
            )

        write(
            path,
            b"".join(
                record(NOW + i, code)
                for i, code in enumerate(
                    ("disconnect", "timeout", "rate_limit", "permission")
                )
            ),
        )
        self.tick(NOW + 3 * MINUTE, sources=self.sources)
        self.reopen()
        write(path, path.read_bytes() + record(NOW + 5 * MINUTE, "success"))
        self.tick(NOW + 6 * MINUTE, sources=self.sources)
        events = self.reports("incidents")
        self.assertEqual(len(events), 8)
        self.assertEqual(sum(r["recovered_ms"] is not None for r in events), 4)
        self.assertEqual(
            {e["category"] for e in events},
            {"network", "timeout", "rate_limit", "permission"},
        )
        self.assertNotIn("PRIVATE_EXAMPLE", json.dumps(events))

    def test_interrupted_transfer_pinned_grant_and_resume(self):
        self.tick(NOW + 3 * MINUTE)
        self.assertEqual(sync(self.db, self.remote, NOW)["failed"], 1)
        self.reopen()
        cleanup(self.db, NOW + DAY)
        self.assertEqual(sync(self.db, self.remote, NOW + MINUTE)["pending"], 0)
        self.assertEqual(len(list(self.remote.reports())), 1)
        self.assertEqual(sync(self.db, self.remote, NOW + HOUR)["pending"], 0)
        self.remote.scope = "2" * 64
        with self.assertRaises(EvidenceError):
            sync(self.db, self.remote, NOW + DAY)

    def test_external_evidence_survives_missing_sampler(self):
        def export(*args):
            return dict(
                collection=[dict(product="ib", expected=36, actual=12, pending=24)],
                sources=[],
                source_evidence={"missing_hours": 1, "invalid_records": 0},
            )

        self.tick(NOW + 3 * MINUTE, sources=self.sources, export=export)
        hour = self.reports("hourly")[0]
        self.assertEqual(
            (hour["samples"], hour["segments"], hour["evidence"]), (0, 0, "partial")
        )
        self.assertEqual(hour["collection"][0]["pending"], 24)
        self.assertTrue(hour["snapshot_only"])
        self.tick(NOW + 4 * HOUR, ledger=self.root / "missing", kind="synthetic")
        with patch("observation_store.receipt_window", return_value={"attempts": 2}):
            self.tick(NOW + 5 * HOUR, ledger=self.root / "fixture", kind="synthetic")
        hour = self.reports("hourly")[-1]
        self.assertEqual(
            (hour["samples"], hour["compute"]["attempts"], hour["evidence"]),
            (0, 2, "partial"),
        )
        self.assertFalse(hour["snapshot_only"])

    def test_only_dated_collection_updates_count_toward_observed_hours(self):
        def export(conf, root, start, end):
            return dict(
                collection=[dict(product="ib", expected=10, completed_in_window=1)],
                sources=[],
                source_evidence={"missing_hours": 1, "invalid_records": 0},
            )

        self.tick(NOW + 3 * MINUTE, sources=self.sources, export=export)
        hour = self.reports("hourly")[0]
        self.assertEqual((hour["samples"], hour["evidence"]), (0, "partial"))
        self.assertFalse(hour["snapshot_only"])

    def test_long_corruption_and_interrupted_tail_do_not_hide_valid_events(self):
        path = self.sources / f"sources-{NOW // HOUR}.jsonl"

        def line(at, outcome):
            return encoded(dict(at_ms=NOW + at, source="ibkr_history", outcome=outcome))

        data = b"x" * 13000 + b"\n" + line(1, "disconnect") + line(3, "success")
        write(path, data[:-5])
        self.tick(NOW + 3 * MINUTE, sources=self.sources)
        self.assertEqual([x["code"] for x in self.reports("incidents")], ["disconnect"])
        self.reopen()
        write(path, data + b'{"unfinished":')
        self.tick(NOW + 4 * MINUTE, sources=self.sources)
        self.tick(NOW + HOUR + 2 * MINUTE, sources=self.sources)
        self.assertEqual(self.reports("incidents")[-1]["recovery_ms"], 2)
        self.assertEqual(self.reports("hourly")[-1]["invalid_records"], 2)

    def test_concurrent_events_and_late_record_after_restart(self):
        path = self.sources / f"sources-{NOW // HOUR}.jsonl"

        def line(at, outcome, name="ibkr_history"):
            return encoded(dict(at_ms=NOW + at, source=name, outcome=outcome))

        write(path, line(20, "success") + line(10, "timeout"))
        self.tick(NOW + 3 * MINUTE, sources=self.sources)
        self.assertEqual(self.reports("incidents")[-1]["recovery_ms"], 10)
        self.reopen()
        write(
            path, path.read_bytes() + line(12, "timeout") + line(9, "network", "colab")
        )
        self.tick(NOW + HOUR + 2 * MINUTE, sources=self.sources)
        row = self.reports("hourly")[-1]
        self.assertEqual((row["invalid_records"], row["evidence"]), (1, "partial"))
        self.assertEqual(
            [x["module"] for x in row["incidents"] if x["recovered_ms"] is None],
            ["colab"],
        )

    def test_retry_after_retention_gap_counts_skipped_hours_only_once(self):
        self.tick(NOW + 3 * MINUTE)
        restart = NOW + self.conf.retention * DAY + 5 * HOUR
        with patch("observation_store.stage", side_effect=sqlite3.OperationalError):
            with self.assertRaises(sqlite3.OperationalError):
                self.tick(restart)
        self.reopen()
        state = self.tick(restart)
        self.assertEqual(state["unobserved_hours"], 5)
        self.assertEqual(state["cursor_hour"], NOW // HOUR + 8)
        self.assertEqual(self.reports("hourly")[-3]["start_ms"], NOW + 5 * HOUR)

    def test_success_bursts_keep_first_recovery_and_last_watermark(self):
        path = self.sources / f"sources-{NOW // HOUR}.jsonl"

        def line(at, outcome="success", name="ibkr_history"):
            return encoded(dict(at_ms=NOW + at, source=name, outcome=outcome))

        write(path, line(1, "timeout") + line(2, "network", "colab"))
        self.tick(NOW + 3 * MINUTE, sources=self.sources)
        self.reopen()
        data = (
            path.read_bytes()
            + line(3)
            + line(4, "connect", "colab")
            + b"".join(line(i) for i in range(5, 4105))
            + line(4105, "timeout")
            + line(4106)
            + line(4107)
        )
        write(path, data)
        with patch("observation_store.incident", wraps=observation_store.incident) as record:
            self.tick(NOW + 4 * MINUTE, sources=self.sources)
            self.assertLessEqual(record.call_count, 5)
        self.reopen()
        write(path, data + line(4106, "timeout"))
        self.tick(NOW + HOUR + 2 * MINUTE, sources=self.sources)
        row = self.reports("hourly")[-1]
        self.assertEqual(row["invalid_records"], 1)
        self.assertEqual([e["recovered_ms"] - NOW for e in row["incidents"]], [4106, 4, 3])

    def test_conflict_never_overwritten(self):
        self.tick(NOW + 3 * MINUTE)
        sync(self.db, self.remote, NOW)
        name = next(iter(self.remote.objects))
        self.remote.objects[name] = b"invalid"
        state = sync(self.db, self.remote, NOW + HOUR)
        self.assertEqual((state["last_error"], state["pending"]), ("integrity", 1))
        self.assertEqual(self.remote.objects, {name: b"invalid"})

    def test_permissions_aliases_retention_and_quota(self):
        expired = self.sources / f"sources-{NOW // HOUR - 2}.jsonl"
        write(expired, b"{}\n")
        unrelated = self.sources / "other"
        write(unrelated, b"unchanged")
        expire_sources(self.sources, NOW)
        self.assertFalse(expired.exists())
        self.assertEqual(unrelated.read_bytes(), b"unchanged")
        expired.symlink_to(unrelated)
        with self.assertRaises(OSError):
            expire_sources(self.sources, NOW)
        with self.assertRaises(EvidenceError):
            connect(self.conf, 1)
        self.db.close()
        (self.conf.directory / "observations/observations.sqlite").chmod(0o644)
        with self.assertRaises(EvidenceError):
            connect(self.conf)

    def test_drive_strict_profile_isolation_and_transport(self):
        directory = self.root / "secrets"
        directory.mkdir(mode=0o700)
        path = directory / "observations-rclone.conf"
        settings = (
            "[observations]\ntype = drive\nroot_folder_id = "
            + "x" * 20
            + "\nscope = drive.file\ntoken = "
            + json.dumps({"access_token": "syntheticA", "refresh_token": "syntheticR"})
            + "\n"
        ).encode()
        write(path, settings.replace(b"drive.file", b"drive"))
        with self.assertRaises(EvidenceError):
            Drive(self.root)
        write(path, settings)
        write(
            directory / "setup-rclone.conf", settings.replace(b"observations", b"setup")
        )
        with self.assertRaises(EvidenceError):
            Drive(self.root)
        write(
            directory / "setup-rclone.conf",
            settings.replace(b"x" * 20, b"y" * 20).replace(
                b"syntheticR", b"syntheticZ"
            ),
        )
        drive = Drive(self.root)
        objects = {}

        def fake(cmd, **options):
            self.assertIn("--drive-skip-shortcuts", cmd)
            self.assertNotIn("PRIVATE_EXAMPLE", options["env"])
            if "lsf" in cmd:
                name = cmd[-1].removeprefix("/")
                reply = (name + "\n").encode() if name in objects else b""
            elif "rcat" in cmd:
                self.assertIn("--immutable", cmd)
                name = cmd[-1].split("/")[-1]
                self.assertNotIn(name, objects)
                objects[name] = options["input"]
                reply = b""
            else:
                reply = objects[cmd[cmd.index("cat") + 1].split("/")[-1]]
            return subprocess.CompletedProcess(cmd, 0, reply)

        self.tick(NOW + 3 * MINUTE)
        with (
            patch.dict(os.environ, PRIVATE_EXAMPLE="private"),
            patch("observation_drive.subprocess.run", side_effect=fake),
        ):
            self.assertEqual(sync(self.db, drive, NOW)["pending"], 0)
        self.assertEqual(len(objects), 2)

    def test_projection_unknowns_and_dangerous_fields(self):
        data = dict(
            schema="finance.sources.v1",
            start_ms=NOW,
            end_ms=NOW + HOUR,
            missing_hours=0,
            invalid_records=0,
            sources=[
                dict(
                    source="ibkr_history",
                    connection="unknown",
                    errors={"timeout": 1},
                    unsafe="PRIVATE_EXAMPLE",
                )
            ],
            collection=[
                dict(
                    product="ib",
                    expected=5,
                    actual=1,
                    states={"partial": 1, "permission": 4},
                    statistical_validity="not_evaluated",
                    raw="PRIVATE_EXAMPLE",
                )
            ],
        )
        result = projection(data, NOW, NOW + HOUR)
        self.assertIsNone(result["sources"][0]["requests"])
        self.assertNotIn("PRIVATE_EXAMPLE", json.dumps(result))
        data["sources"][0]["requests"] = "12"
        with self.assertRaises(EvidenceError):
            projection(data, NOW, NOW + HOUR)
        data["sources"][0].update(requests=1, errors={"PRIVATE_EXAMPLE": 1})
        with self.assertRaises(EvidenceError):
            projection(data, NOW, NOW + HOUR)

    @patch(
        "observation_inputs.process_results",
        return_value={"fertile-web.service": [2, True]},
    )
    def test_service_identity_queue_and_host_reset(self, _results):
        release = self.root / "current"
        release.mkdir()
        (release / "manifest.json").write_bytes(
            encoded(
                dict(
                    fertile_version="1.2.3",
                    fertile_commit="a" * 40,
                    finance_commit="b" * 40,
                    web_commit="PRIVATE_EXAMPLE",
                )
            )
        )
        self.assertIsNone(identity(self.root)["web"])
        self.assertEqual(identity(self.root)["finance"], "b" * 40)
        directory = self.conf.data / "finance-state/backtests"
        directory.mkdir(parents=True)
        db = sqlite3.connect(directory / "jobs.sqlite3")
        with db:
            db.execute("CREATE TABLE jobs(status,created_at)")
            db.execute("INSERT INTO jobs VALUES('queued','2026-01-11T00:00:00Z')")
        db.close()
        logs = self.root / "logs/healthwatch"
        logs.mkdir(parents=True, mode=0o700)
        write(
            logs / "samples.jsonl",
            encoded(
                dict(
                    timestamp="2026-01-11T00:00:00Z",
                    interval_seconds=60,
                    checks={
                        "service:web:process": {
                            "state": "ok",
                            "pid": 77,
                            "detail": "PRIVATE_EXAMPLE",
                        }
                    },
                )
            ),
        )
        at = 1768089600000 + MINUTE
        proc = self.root / "proc"
        (proc / "net").mkdir(parents=True)
        (proc / "stat").write_text("cpu  1 1 1 1 1 1 1 1\nbtime 11223344\n")
        (proc / "meminfo").write_text(
            "MemTotal: 8 kB\nMemAvailable: 4 kB\nSwapTotal: 0 kB\nSwapFree: 0 kB\n"
        )
        (proc / "net/dev").write_text("")
        (proc / "diskstats").write_text("")
        row, _ = sample(
            self.conf,
            at,
            {
                "boot": 0,
                "at": at - MINUTE,
                "pids": {"service:web:process": 76},
                "states": {},
            },
            proc=proc,
        )
        self.assertEqual(row["host"]["units_failed_exit"], 1)
        self.assertEqual(row["host"]["oldest_ms"], MINUTE)
        self.assertEqual(row["host"]["process_restarts"], 1)
        self.assertEqual(row["host"]["reboot"], 1)
        self.assertNotIn("cpu_ppm", row["host"])
        self.assertNotIn("PRIVATE_EXAMPLE", json.dumps(row))

    def test_unavailable_ledger_is_partial_even_with_every_minute(self):
        def export(*args):
            return dict(
                sources=[],
                collection=[],
                source_evidence={"invalid_records": 0, "missing_hours": 0},
            )

        for minute in range(60):
            self.tick(NOW + minute * MINUTE, sources=self.sources, export=export)
        self.tick(
            NOW + HOUR + 2 * MINUTE,
            sources=self.sources,
            export=export,
            ledger=self.root / "missing",
            kind="synthetic",
        )
        hour = self.reports("hourly")[-1]
        self.assertEqual(
            (hour["samples"], hour["evidence"], hour["compute_error"]),
            (60, "partial", "unavailable"),
        )
        self.assertIsNone(hour["compute"])

    def test_retry_ordinal_is_not_a_window_total(self):
        start = 1768089600000
        attempts = [
            encoded(
                dict(
                    schema="research-execution.v1",
                    kind="synthetic",
                    status="failed",
                    attempt_id=str(i) * 64,
                    retry_count=ordinal,
                    updated_at="2026-01-11T00:00:00Z",
                )
            )
            for i, ordinal in enumerate((0, 1, 2, None))
        ]

        def measured(raw):
            return task_summary(raw, "synthetic", start, start + HOUR)["measured"]

        self.assertEqual(
            measured(b"".join(attempts))["retry_attempts"], {"n": 3, "sum": 2}
        )
        self.assertEqual(measured(attempts[2])["retry_attempts"], {"n": 1, "sum": 1})
        self.assertNotIn("retry_attempts", measured(attempts[3]))

    def test_duration_basis_stays_separate_during_upgrade(self):
        def row(attempt, basis, ms):
            return encoded(
                dict(
                    schema="research-execution.v1",
                    kind="synthetic",
                    status="succeeded",
                    attempt_id=attempt * 64,
                    duration_basis=basis,
                    duration_ms=ms,
                    updated_at="2026-01-11T00:00:00Z",
                )
            )

        start = 1768089600000
        data = (
            row("1", "worker", 1000)
            + row("2", "attempt", 2000)
            + row("3", "attempt", 3000)
        )
        totals = task_summary(data, "synthetic", start, start + HOUR)["measured"]
        self.assertEqual(
            totals,
            {
                "duration_worker_ms": {"n": 1, "sum": 1000},
                "duration_attempt_ms": {"n": 2, "sum": 5000},
            },
        )
        with self.assertRaises(EvidenceError):
            task_summary(
                row("a", "PRIVATE_EXAMPLE", 1), "synthetic", start, start + HOUR
            )

    def test_workload_receipts_are_aggregated_and_deduplicated(self):
        row = dict(
            schema="research-execution.v1",
            kind="synthetic",
            status="cancelled",
            attempt_id="c" * 64,
            cpu_ms=123,
            updated_at="2026-01-11T00:00:00Z",
            task_id="PRIVATE_EXAMPLE",
        )
        data = encoded(row)
        start = 1768089600000
        result = task_summary(data, "synthetic", start, start + HOUR)
        self.assertEqual(result["measured"]["cpu_ms"]["sum"], 123)
        self.assertNotIn("PRIVATE_EXAMPLE", json.dumps(result))
        for raw, kind in ((data + data, "synthetic"), (data, "research")):
            with self.assertRaises(EvidenceError):
                task_summary(raw, kind, start, start + HOUR)


if __name__ == "__main__":
    unittest.main()
