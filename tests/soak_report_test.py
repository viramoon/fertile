"""Exercise the report CLI against small on-disk healthwatch histories."""

import json
from datetime import datetime, timedelta, timezone
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from weakref import WeakValueDictionary


REPORT = Path(__file__).resolve().parents[1] / "scripts" / "soak_report.py"
sys.path.insert(0, str(REPORT.parent))
from soak_report import Sample, summarize

EPOCH = datetime(2025, 11, 1, tzinfo=timezone.utc)


def at(offset):
    return (EPOCH + timedelta(seconds=offset)).isoformat().replace("+00:00", "Z")


class SoakReportTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        self.samples = self.root / "samples.jsonl"
        self.alerts = self.root / "alerts.jsonl"
        self.output = self.root / "reports" / "soak.md"
        self.samples.touch()
        self.alerts.touch()

    def sample(self, offset, state="ok", *, interval=30, market_age=None, include_ready=True, **metadata):
        checks = {"public:ready": {"state": "skipped", "detail": "公网域名尚未确认"}}
        if include_ready:
            checks["service:web:ready"] = {"state": state}
        if market_age is not None:
            checks["market:fresh"] = {"state": "ok", "max_age_seconds": market_age}
        with self.samples.open("a") as handle:
            handle.write(json.dumps({"timestamp": at(offset), "interval_seconds": interval,
                                     "checks": checks, **metadata}) + "\n")

    def run_report(self, *args):
        return subprocess.run([sys.executable, REPORT, "--samples", self.samples, "--alerts",
                               self.alerts, "--output", self.output, "--label", "测试夹具", *args],
                              capture_output=True, text=True, check=False)

    def test_short_window_reports_actual_health_and_only_real_alerts(self):
        self.sample(0, market_age=4)
        self.sample(30, "failed", market_age=34)
        self.sample(60, market_age=3)
        self.alerts.write_text(json.dumps({"timestamp": at(31), "check": "service:web:ready",
                                          "event": "failure", "detail": "HTTP 503 | failed"}) + "\n")
        self.assertEqual(self.run_report().returncode, 0)
        report = self.output.read_text()
        self.assertIn("连续 24 小时采样门禁：未达到", report)
        self.assertIn("| service:web:ready | 2 | 1 | 0 | 0 | 66.67% |", report)
        self.assertIn("| public:ready | 0 | 0 | 3 | 0 | 无实测 | 公网域名尚未确认 |", report)
        self.assertIn("最大实测行情年龄 34 秒", report)
        self.assertIn("| 已恢复 | 30 |", report)
        self.assertIn(r"HTTP 503 \| failed", report)
        self.assertEqual(self.run_report("--require-hours", "24").returncode, 1)

    def test_gaps_missing_checks_and_uncovered_window_edges_fail_gate(self):
        self.sample(30, "failed")
        self.sample(60, include_ready=False)
        self.sample(150, "failed")
        self.sample(180)
        result = self.run_report("--start", at(0), "--end", at(210), "--require-hours", "0.001")
        self.assertEqual(result.returncode, 1, result.stderr)
        report = self.output.read_text()
        self.assertIn("相邻实测样本覆盖 60 秒，窗口共 210 秒。缺口 3 段，共 150 秒", report)
        self.assertIn("| service:web:ready | 1 | 2 | 0 | 1 | 33.33% |", report)
        self.assertIn("观测中断，恢复未知", report)
        self.assertIn("| 已恢复 | 30 |", report)
        self.assertNotIn("| 已恢复 | 150 |", report)

    def test_outage_carries_into_window_without_looking_past_its_end(self):
        for offset, state in ((0, "ok"), (30, "failed"), (60, "failed"),
                              (90, "failed"), (120, "ok")):
            self.sample(offset, state)
        args = ["--start", at(60), "--end", at(90)]
        self.assertEqual(self.run_report(*args).returncode, 0)
        report = self.output.read_text()
        self.assertIn(at(30) + "（窗前已失败）", report)
        self.assertIn("末次采样仍失败", report)
        self.assertNotIn(at(120), report)
        self.assertEqual(self.run_report("--start", at(65), "--end", at(120)).returncode, 0)
        self.assertIn("| 已恢复 | 90 |", self.output.read_text())

    def test_source_segments_keep_switches_and_unknown_release_visible(self):
        replay = {"profile": "cloudbox", "market_source": "replay", "release": None}
        paper = {"profile": "stable", "market_source": "ib", "release": "abc123"}
        for offset, meta in ((0, replay), (30, replay), (60, paper), (90, replay)):
            self.sample(offset, **meta)
        self.assertEqual(self.run_report().returncode, 0)
        report = self.output.read_text()
        self.assertIn("窗口含 2 组运行配置", report)
        self.assertIn(f"| {at(0)} | {at(30)} | cloudbox | replay | 未记录 | 2 |", report)
        self.assertIn(f"| {at(60)} | {at(60)} | stable | ib | abc123 | 1 |", report)
        self.assertIn(f"| {at(90)} | {at(90)} | cloudbox | replay | 未记录 | 1 |", report)

    def test_full_24h_window_and_gap_of_one_missing_sample(self):
        # Fixture uses real scheduled instants. Each completed pair contributes 30 s.
        for offset in range(0, 86401, 30):
            self.sample(offset)
        self.assertEqual(self.run_report("--require-hours", "24").returncode, 0)
        self.assertIn("相邻实测样本覆盖 86400 秒", self.output.read_text())
        rows = self.samples.read_text().splitlines()
        del rows[100]
        self.samples.write_text("\n".join(rows) + "\n")
        self.assertEqual(self.run_report("--require-hours", "24").returncode, 1)
        self.assertIn("缺口 1 段，共 60 秒", self.output.read_text())

    def test_single_source_requires_identified_deployment_only_on_request(self):
        fields = {"profile": "paper", "market_source": "ib", "release": "r1"}
        for offset in (0, 30, 60):
            self.sample(offset, **fields)
        gate = ["--require-hours", "0.01"]
        self.assertEqual(self.run_report(*gate).returncode, 0)
        self.assertNotIn("单一部署来源门禁", self.output.read_text())
        self.assertEqual(self.run_report(*gate, "--require-single-source").returncode, 0)
        self.assertIn("单一部署来源门禁：通过", self.output.read_text())
        self.assertEqual(self.run_report("--require-single-source").returncode, 1)  # default 24h
        for key in fields:
            with self.subTest(key=key):
                self.samples.write_text("")
                for offset in (0, 30, 60):
                    self.sample(offset, **{**fields, key: " "})
                self.assertEqual(self.run_report(*gate).returncode, 0)
                self.assertEqual(self.run_report(*gate, "--require-single-source").returncode, 1)
                self.assertIn("未记录 " + key, self.output.read_text())

    def test_strict_gate_checks_both_evidence_edges_and_ignores_unrelated_samples(self):
        for offset, version in ((0, "r0"), (30, "r1"), (60, "r1"), (90, "r2")):
            self.sample(offset, profile="paper", market_source="ib", release=version)
        for start, end, expected in ((30, 60, 0), (29, 60, 1), (30, 61, 1), (0, 90, 1)):
            with self.subTest(start=start, end=end):
                gate = ("--start", at(start), "--end", at(end), "--require-hours", "0.001")
                self.assertEqual(self.run_report(*gate).returncode, 0)
                self.assertEqual(self.run_report(*gate, "--require-single-source").returncode, expected)
                report = self.output.read_text()
                self.assertIn("0.001 小时采样门禁：通过", report)
                if expected:
                    self.assertIn("覆盖证据来自", report)
                if start == 29:
                    self.assertIn(f"窗外样本：{at(0)}，profile=paper，行情源=ib，release=r0", report)
                if end == 61:
                    self.assertIn(f"窗外样本：{at(90)}，profile=paper，行情源=ib，release=r2", report)
        self.assertEqual(self.run_report("--start", at(1), "--end", at(29), "--require-hours",
                                         "0.001", "--require-single-source").returncode, 1)
        self.assertIn("窗口内没有样本", self.output.read_text())

    def test_out_of_window_sample_across_a_gap_cannot_supply_source_or_coverage(self):
        self.sample(0, profile="paper", market_source="ib", release="r0")
        for offset in (120, 150):
            self.sample(offset, profile="paper", market_source="ib", release="r1")
        args = ("--start", at(60), "--end", at(150), "--require-hours", "0.001",
                "--require-single-source")
        self.assertEqual(self.run_report(*args).returncode, 1)
        report = self.output.read_text()
        self.assertIn("缺口 1 段，共 60 秒", report)
        self.assertIn("单一部署来源门禁：通过", report)

    def test_stable_history_keeps_only_adjacent_samples(self):
        live = WeakValueDictionary()
        def history():
            for index in range(500):
                sample = Sample(EPOCH + timedelta(seconds=index * 30), 30,
                                {"ready": {"state": "ok"}}, ("paper", "ib", "release"))
                live[index] = sample
                self.assertLessEqual(len(live), 2)
                yield sample
        summary, _, _ = summarize(history(), None, None)
        self.assertEqual(summary.samples, 500)
        self.assertEqual(len(summary.sources), 1)

    def test_previous_check_absent_for_entire_selected_window_counts_as_missing(self):
        self.sample(0, market_age=3)
        self.sample(30)
        self.sample(60)
        result = self.run_report("--start", at(30), "--end", at(60), "--require-hours", "0.001")
        self.assertEqual(result.returncode, 1, result.stderr)
        self.assertIn("| market:fresh | 0 | 0 | 0 | 2 | 无实测 |", self.output.read_text())

    def test_bad_evidence_does_not_replace_existing_report(self):
        self.sample(1)
        self.assertEqual(self.run_report().returncode, 0)
        original = self.output.read_bytes()
        for content in ("{", json.dumps({"timestamp": "2100-01-01T00:00:00Z"}),
                        self.samples.read_text() * 2):
            self.samples.write_text(content)
            self.assertEqual(self.run_report().returncode, 2)
            self.assertEqual(original, self.output.read_bytes())
        self.samples.write_text("")
        self.assertEqual(self.run_report("--start", at(0), "--end", at(3600),
                                         "--require-hours", "1").returncode, 1)
        self.assertIn("窗内样本：0", self.output.read_text())


if __name__ == "__main__":
    unittest.main()
