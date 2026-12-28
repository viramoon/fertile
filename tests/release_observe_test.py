"""Synthetic timelines exercise the verifier only. They never create release evidence."""

from contextlib import closing
from datetime import UTC, datetime, timedelta
import json
from pathlib import Path
import sqlite3
import sys
from tempfile import TemporaryDirectory
import unittest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))
import release_observe as observer
from release_identity import fingerprint


class Observation(unittest.TestCase):
    def setUp(self):
        directory = TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.path = Path(directory.name)
        self.summary = self.path / "summary.json"
        self.log = self.path / "samples.jsonl"
        self.metadata = {
            "sha256": "1" * 64,
            "release": {
                "fertile": "2" * 40,
                "fertile_version": "1.0.0",
                "build_source": {"github_run_id": "77", "github_run_attempt": "2"},
                "release_id": "3" * 64,
                "nautilus": {"sha256": "4" * 64},
            },
            "acceptance": {"result_sha256": "5" * 64},
        }
        self.origin = datetime(2025, 1, 1, tzinfo=UTC)
        self.end = self.origin + timedelta(days=1)
        self.mark = fingerprint("instrument")
        self.bound = fingerprint(self.metadata)

    def sample(self, sequence):
        stamp = self.origin + timedelta(minutes=sequence)
        return {
            "sequence": sequence,
            "utc": stamp.isoformat(),
            "seconds": sequence * 60,
            "healthy": True,
            "candidate": self.bound,
            "business": self.metadata["acceptance"]["result_sha256"],
            "probe_ns": 1000,
            "process": {
                name: {
                    "pid": index + 2,
                    "start_ticks": 1,
                    "cpu_ticks": sequence,
                    "rss_kib": 32,
                }
                for index, name in enumerate(observer.trx.CORE)
            },
            "restarts": dict.fromkeys(observer.trx.CORE, 0),
            "queue": observer.IDLE.copy(),
            "watermarks_ns": {self.mark: int(stamp.timestamp()) * observer.NANO},
        }

    def write(self, rows):
        with self.log.open("w") as out:
            for row in rows:
                print(json.dumps(row, sort_keys=True), file=out)
        value = observer.report(self.metadata, rows, self.log, 86400, 60)
        self.summary.write_text(json.dumps(value, sort_keys=True, indent=2) + "\n")

    def verify(self):
        return observer.verify_observation(
            self.metadata,
            self.path,
            started_at=self.origin.isoformat(),
            completed_at=self.end.isoformat(),
        )

    def test_recompute_both_reports_and_bind_every_sample(self):
        self.write([self.sample(i) for i in range(1441)])
        self.assertTrue(self.verify()["passed"])
        for key in ("github_run_id", "github_run_attempt"):
            source = self.metadata["release"]["build_source"]
            original = source[key]
            source[key] = "9"
            with self.assertRaises(ValueError):
                self.verify()
            source[key] = original
        self.metadata["sha256"] = "a" * 64
        with self.assertRaises(ValueError):
            self.verify()
        self.metadata["sha256"] = "1" * 64
        self.summary.write_text(
            self.summary.read_text().replace('"samples": 1441', '"samples": 1')
        )
        with self.assertRaisesRegex(ValueError, "summary"):
            self.verify()

    def test_reject_short_run_partial_logs_duplicate_and_wrong_job_window(self):
        rows = [self.sample(i) for i in range(1441)]
        self.write(rows[:4])
        with self.assertRaises(ValueError):
            self.verify()
        self.write(rows)
        self.end -= timedelta(seconds=1)
        with self.assertRaisesRegex(ValueError, "job"):
            self.verify()
        self.origin -= timedelta(days=1)
        with self.assertRaisesRegex(ValueError, "full day"):
            self.verify()
        self.end += timedelta(seconds=1)
        self.write(rows[:8] + rows[9:])
        with self.assertRaises(ValueError):
            self.verify()
        self.write(rows[:8] + rows[7:])
        with self.assertRaises(ValueError):
            self.verify()
        self.write(rows)
        self.log.write_bytes(
            self.log.read_bytes().replace(
                b'{"business"', b'{"seconds": 0, "business"', 1
            )
        )
        with self.assertRaisesRegex(ValueError, "duplicate"):
            self.verify()

    def test_reject_even_if_summary_regenerated(self):
        rows = [self.sample(i) for i in range(1441)]
        for key, value in (
            ("healthy", False),
            ("seconds", 3),
            ("utc", self.origin.isoformat()),
            ("business", "6" * 64),
            ("queue", observer.IDLE | {"leases": 1}),
            ("watermarks_ns", {self.mark: self.sample(1)["watermarks_ns"][self.mark]}),
            ("candidate", "0" * 64),
            ("probe_ns", 0),
            ("restarts", rows[7]["restarts"] | {"web": 1}),
        ):
            with self.subTest(key=key), self.assertRaises(ValueError):
                self.write([*rows[:7], rows[7] | {key: value}, *rows[8:]])
                self.verify()
        for key, value in (
            ("cpu_ticks", 1),
            ("start_ticks", 8),
            ("pid", 300),
            ("rss_kib", 0),
        ):
            with self.subTest(key=key), self.assertRaises(ValueError):
                rows[7] = self.sample(7)
                rows[7]["process"]["web"][key] = value
                self.write(rows)
                self.verify()

    def test_read_only_queue_and_filtered_watermarks(self):
        state = self.path / "collector"
        state.mkdir()
        document = {
            "source": "replay",
            "state": "ready",
            "instruments": [{"instrument": "instrument", "stale": False}],
        }
        (state / "status.json").write_text(json.dumps(document))
        (state / "watermarks.json").write_text('{"instrument": 123}')
        self.assertEqual(observer.collector_sample(self.path), {self.mark: 123})
        document["source"] = "live"
        (state / "status.json").write_text(json.dumps(document))
        with self.assertRaises(ValueError):
            observer.collector_sample(self.path)
        queue = self.path / "backtests/jobs.sqlite3"
        queue.parent.mkdir()
        with self.assertRaises(ValueError):
            observer.queue_sample(self.path)
        self.assertFalse(queue.exists())
        with closing(sqlite3.connect(queue)) as db:
            db.executescript(
                "CREATE TABLE jobs(status TEXT); CREATE TABLE job_leases(job_id INTEGER);"
                "INSERT INTO jobs VALUES ('running'),('queued'); INSERT INTO job_leases VALUES (1);"
            )
        self.assertEqual(
            observer.queue_sample(self.path),
            {"jobs": 2, "leases": 1, "running": 1, "queued": 1},
        )


if __name__ == "__main__":
    unittest.main()
