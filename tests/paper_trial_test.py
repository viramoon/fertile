"""End-to-end synthetic Paper evidence. No SDK, broker account, sockets or licensed records."""

from contextlib import closing
from datetime import datetime, timedelta, timezone
import hashlib
from io import StringIO
import json
import os
from pathlib import Path
import sqlite3
import sys
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))
import healthwatch as watch
import paper_analysis as analysis
import paper_report as report
import paper_trial as trial

END = datetime(2024, 11, 30, 2, 30, tzinfo=timezone.utc)
PLAN = "a" * 64
POLICY = "b" * 64
RELEASE = "c" * 40
SECRET = "PRIVATE_TEST_TOKEN"
CODE = "TOP_PERC_GAIN"
MINUTE = 60 * trial.NS


def session(day, close):
    n = close - trial.OPEN
    minutes = dict.fromkeys(analysis.MINUTES, n)
    minutes.update(
        last=close - 1,
        largest_gap=0,
        ready=n - 15,
        ready_slots=n - 15,
        blocked=0,
        overflow=0,
        motion=dict(measured=n - 4, up=3, down=2),
        boards={CODE: dict(active=n, nonempty=n, live=n)},
    )
    evidence = dict.fromkeys(analysis.TRIAL_FIELDS, 0)
    evidence.update(
        minutes=minutes,
        trades=100,
        eligible_trades=95,
        fresh_books=90,
        signed_trades=70,
        zero_volume=2,
        coverage=dict(interruptions=0, late=0),
        review=dict(
            universe=120,
            complete=1,
            partial=110,
            unknown=9,
            via_flow=1,
            via_scanner=2,
            via_premarket=1,
        ),
        rules={
            key: dict(live_checks=200, emitted=4, replay_checks=600, detected=110, captured=3)
            for key in analysis.RULES
        },
    )
    return dict(
        day=day,
        close_minute=close,
        same_config=True,
        evidence=evidence,
        prints=dict(block=7, cluster=2, sweep=4),
    )


def calendar(days, end):
    day = (end - timedelta(days=days)).astimezone(trial.NY).date()
    result = []
    while day <= end.astimezone(trial.NY).date():
        if day.weekday() < 5 and day.isoformat() != "2024-11-28":
            result.append(session(day.isoformat(), 780 if day.isoformat() == "2024-11-29" else 960))
        day += timedelta(days=1)
    return dict(ib=True, theta=True, history=True, positions=False, boards=[CODE], sessions=result)


class Fixture:
    def __init__(self, root, days=1, end=END, mode="minute"):
        self.root = root
        self.days = days
        self.end = end
        self.start = end - timedelta(days=days)
        self.data = self.root / "data"
        self.folder = self.data / "finance-state/decisions"
        self.folder.mkdir(parents=True)
        self.decisions = self.folder / "decisions.sqlite3"
        self.orders = self.folder / ("paper-" + "d" * 24 + ".sqlite3")
        self.evidence = calendar(days, end)
        self.conf = {
            **watch.settings(root),
            "paper_trial": True,
            "paper_scanners": 1,
            "interval_seconds": 60,
            "paper_input": mode,
        }
        self.cal = {row["day"]: row["close_minute"] for row in self.evidence["sessions"]}
        self.log = root / "logs/healthwatch/samples.jsonl"
        self.log.parent.mkdir(parents=True)
        self.seed()
        with trial.readers(self.data) as (orders, decisions):
            self.key = trial.identity(orders, decisions, self.conf)[0]

    def seed(self):
        with (
            closing(sqlite3.connect(self.orders)) as o,
            closing(sqlite3.connect(self.decisions)) as d,
            o,
            d,
        ):
            for db in (o, d):
                db.executescript("""
                    CREATE TABLE trial_identity(id INTEGER PRIMARY KEY,nonce TEXT,policy TEXT);
                    CREATE TABLE trial_heartbeat(id INTEGER PRIMARY KEY,at_ns INTEGER,state TEXT,replay_offset INTEGER,
                        plan_sha256 TEXT,verified_ns INTEGER,following INTEGER);
                """)
                db.execute(
                    "INSERT INTO trial_identity VALUES(1,?,?)",
                    ("1" * 32, POLICY if db is o else ""),
                )
            o.executescript("""
                CREATE TABLE trial_attempts(at_ns INTEGER,replay_offset INTEGER,plan_sha256 TEXT,result TEXT,
                    submitted INTEGER,targets INTEGER,policy TEXT);
                CREATE TABLE executions(ref TEXT PRIMARY KEY,replay_offset INTEGER,plan TEXT,instrument TEXT,
                    signal_ns TEXT,target INTEGER,previous INTEGER,delta INTEGER,price TEXT,status TEXT,
                    filled INTEGER,con_id INTEGER,created_ns TEXT);
            """)
            d.executescript("""
                CREATE TABLE decision_checkpoint(id INTEGER PRIMARY KEY,replay_offset INTEGER);
                CREATE TABLE trial_frames(replay_offset INTEGER PRIMARY KEY,at_ns INTEGER,
                    plan_sha256 TEXT,event_ns TEXT,input_kind TEXT,following INTEGER,targets INTEGER);
                CREATE TABLE execution_targets(replay_offset INTEGER,plan_sha256 TEXT,instrument_id TEXT,
                    signal_ns TEXT,shares TEXT,reference TEXT,available_ns TEXT,PRIMARY KEY(replay_offset,instrument_id));
                CREATE TABLE trial_lifecycle(at_ns INTEGER,state TEXT,replay_offset INTEGER);
            """)
            offset = 0
            held = 0
            for day, close in self.cal.items():
                opened, closed = analysis.window(day, close)
                if opened < self.start or closed > self.end:
                    continue
                steps = (
                    [close - 570]
                    if self.conf["paper_input"] == "session"
                    else range(1, close - 569)
                )
                for minute in steps:
                    offset += 1
                    stamp = analysis.epoch_ns(opened) + minute * MINUTE
                    at = stamp + 2 * trial.NS
                    target = (
                        int(minute <= 10)
                        if self.conf["paper_input"] == "minute"
                        else int(offset % 2)
                        if day != max(self.cal)
                        else held
                    )
                    delta = target - held
                    kind = "ib_minutes" if self.conf["paper_input"] == "minute" else "session"
                    d.execute(
                        "INSERT INTO trial_frames VALUES(?,?,?,?,?,1,1)",
                        (offset, at, PLAN, str(stamp), kind),
                    )
                    d.execute(
                        "INSERT INTO execution_targets VALUES(?,?,?,?,?,?,?)",
                        (offset, PLAN, SECRET, str(stamp), str(target), "15.25", str(at)),
                    )
                    if kind == "session" and delta:
                        next_day = min(date for date in self.cal if date > day)
                        next_open, _ = analysis.window(next_day, self.cal[next_day])
                        o.execute(
                            "INSERT INTO trial_attempts VALUES(?,?,?,'closed',0,1,?)",
                            (at + 1, offset, PLAN, POLICY),
                        )
                        at = analysis.epoch_ns(next_open) + 3 * trial.NS
                    ref = analysis.ref_for(PLAN, SECRET, str(stamp))
                    o.execute(
                        "INSERT INTO executions VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?)",
                        (
                            ref,
                            offset,
                            PLAN,
                            SECRET,
                            str(stamp),
                            target,
                            held,
                            delta,
                            "15.25" if delta else None,
                            "Filled" if delta else "unchanged",
                            abs(delta),
                            7,
                            str(at + 1),
                        ),
                    )
                    o.execute(
                        "INSERT INTO trial_attempts VALUES(?,?,?,'checked',?,1,?)",
                        (at + 2, offset, PLAN, int(delta != 0), POLICY),
                    )
                    held = target
            now = analysis.epoch_ns(self.end)
            d.execute("INSERT INTO decision_checkpoint VALUES(1,?)", (offset,))
            for db in (o, d):
                db.execute(
                    "INSERT INTO trial_heartbeat VALUES(1,?,'following',?,?,?,1)",
                    (now, offset, PLAN, now if db is o else None),
                )

    def sample(self, at):
        local = at.astimezone(trial.NY)
        minute = local.hour * 60 + local.minute
        end = self.cal.get(local.date().isoformat(), 0)
        regular = 570 <= minute < end
        keys = (
            *report.CORE,
            "service:finance-collector:ready",
            "paper:factors",
            "paper:lines",
            "paper:scanners",
            "paper:theta",
            "paper:input",
        )
        checks = {key: dict(state="ok") for key in keys}
        checks["paper:binding"]["trial"] = self.key
        checks["paper:radar"].update(regular=regular, close=end, asof=int(at.timestamp()))
        checks["market:fresh"] = dict(state="ok" if regular else "skipped", source="ib-realtime")
        checks["webhook:delivery"] = dict(state="ok", acknowledged=["f" * 24])
        if not regular:
            checks["service:finance-collector:ready"]["state"] = "skipped"
            for key in ("paper:lines", "paper:scanners", "paper:theta", "paper:factors"):
                checks[key]["state"] = "skipped"
        return dict(
            timestamp=watch.iso(at),
            interval_seconds=60,
            checks=checks,
            profile="cloudbox",
            market_source="ib",
            release=RELEASE,
        )

    def samples(self, change=None):
        with self.log.open("w") as out:
            for index in range(self.days * 1440 + 1):
                row = self.sample(self.start + timedelta(minutes=index))
                if change and change(index, row) is False:
                    continue
                out.write(json.dumps(row, separators=(",", ":")) + "\n")

    def build(self):
        with patch.object(report, "load_radar", return_value=(self.evidence, RELEASE)):
            return report.build(self.root, self.conf, self.days, self.end)

    def change(self, path, query, args=()):
        with closing(sqlite3.connect(path)) as db, db:
            db.execute(query, args)


class TrialTests(unittest.TestCase):
    def setUp(self):
        self.enterContext(patch.dict(os.environ, {}, clear=True))
        self.root = Path(self.enterContext(TemporaryDirectory()))
        self.f = Fixture(self.root)

    def test_option_monitor_requires_continuous_business_health_not_only_a_running_process(self):
        os.environ["FERTILE_ENABLE_OPTION_HISTORY"] = "1"
        f = self.f

        def sampling(index, row):
            row["checks"]["service:finance-options:process"] = {"state": "ok"}
            row["checks"]["options:collection"] = dict(
                state="ok", age_seconds=19, blocked=0, retrying=0, pending=5, due=17,
            )

        f.samples()
        self.assertIn("observer_missing", f.build()["insufficient"])
        f.samples(sampling)
        healthy = f.build()
        self.assertEqual(healthy["result"], "passed", healthy["failed"])
        self.assertIn("options:collection", "".join(report.text_report(healthy)))

        def fail(index, row):
            sampling(index, row)
            if 20 <= index < 25:
                row["checks"]["options:collection"]["state"] = "failed"

        f.samples(fail)
        os.environ["FERTILE_ENABLE_OPTION_HISTORY"] = "0"
        self.assertIn("observer_failure", f.build()["failed"])

        def gap(index, row):
            if index:
                sampling(index, row)
            if index == 1:
                row["checks"]["options:collection"]["age_seconds"] = 301

        f.samples(gap)
        report_data = f.build()
        self.assertIn("observer_missing", report_data["insufficient"])
        self.assertEqual(report_data["samples"]["observation"]["probes"]["options:collection"]["missing"], 2)

    def test_missing_observations_break_the_continuous_failure_clock(self):
        from soak_report import Sample

        for gap in ("missing", "skipped", "time"):
            with self.subTest(gap=gap):
                coverage = report.ObservationCoverage(self.root, END)
                for n in range(200):
                    checks = {
                        report.OPTION_PROBES[0]: dict(state="ok"),
                        report.OPTION_PROBES[1]: dict(state="ok", age_seconds=20, blocked=0,
                                                      retrying=0, pending=0, due=0),
                    }
                    if n == 100:
                        checks["options:collection"]["state"] = "failed"
                    if 100 < n < 105:
                        if gap == "time":
                            continue
                        if gap == "missing":
                            del checks["options:collection"]
                        else:
                            checks["options:collection"]["state"] = "skipped"
                    coverage.record(Sample(END + timedelta(minutes=n), 60, checks, ()), False, False)
                failed, missing = set(), set()
                row = coverage.finish(failed, missing)["probes"]["options:collection"]
                self.assertNotIn("observer_failure", failed)
                self.assertIn("observer_missing", missing)
                self.assertEqual((row["failed"], row["longest_seconds"], row["recovered"]), (1, 0, 0))

    def test_off_hours_do_not_extend_a_last_minute_producer_failure(self):
        from soak_report import Sample

        os.environ["FERTILE_RUN_MODE"] = "observation"
        coverage = report.ObservationCoverage(self.root, END)
        for n in range(1200):
            active = n < 100 or n >= 1150
            checks = {key: dict(state="ok") for key in report.LOG_PROBES}
            checks[report.PRODUCER] = dict(
                state=("failed" if n == 99 else "ok") if active else "skipped",
                paper_recorded=active,
            )
            coverage.record(Sample(END + timedelta(minutes=n), 60, checks, ()), active, False)
        failed, missing = set(), set()
        row = coverage.finish(failed, missing)["probes"][report.PRODUCER]
        self.assertNotIn("observer_failure", failed)
        self.assertIn("observer_missing", missing)
        self.assertEqual((row["samples"], row["failed"], row["longest_seconds"], row["recovered"]),
                         (150, 1, 0, 0))

    def test_monthly_observers_distinguish_missing_transient_and_continuous_faults(self):
        f = self.f
        os.environ.update(
            FERTILE_ENABLE_ACCOUNTS="1",
            FERTILE_RUN_MODE="observation",
            FERTILE_LOG_REMOTE="test:private",
        )
        f.samples()
        empty = f.build()
        self.assertEqual(empty["result"], "insufficient")
        self.assertIn("observer_missing", empty["insufficient"])
        self.assertIn("no_account_receipts", empty["insufficient"])
        self.assertIn("no_archive_receipts", empty["insufficient"])

        def add(index, row):
            for label in report.ACCOUNT_PROBES + report.LOG_PROBES + (report.PRODUCER,):
                row["checks"][label] = {"state": "ok"}
            row["checks"]["diagnostics:sync"].update(
                encrypted_remote=True,
                verified_ms=int(f.start.timestamp()) * 1000,
                mode="observation",
            )
            row["checks"]["diagnostics:finance"].update(
                paper_recorded=True, account_recorded=True, reconciliation_recorded=True
            )
            row["checks"]["accounts:reconciliation"].update(confirmed=2, orders=2, reconciled=1)
            if index == 15:
                row["checks"]["accounts:reconciliation"]["state"] = "failed"

        f.samples(add)
        recovered = f.build()
        self.assertEqual(
            recovered["result"], "passed", recovered["failed"] + recovered["insufficient"]
        )
        coverage = recovered["samples"]["observation"]
        self.assertEqual(coverage["probes"]["accounts:reconciliation"]["recovered"], 1)
        self.assertEqual(coverage["probes"]["accounts:reconciliation"]["longest_seconds"], 60)
        self.assertTrue(coverage["verified"])
        self.assertIn("账户与诊断覆盖", "".join(report.text_report(recovered)))
        self.assertNotIn("test:private", json.dumps(recovered))

        def restart(index, row):
            add(index, row)
            at = datetime.fromisoformat(row["timestamp"])
            if (at.hour, at.minute) == (23, 45):
                for key in ("market:fresh", "service:finance-collector:ready"):
                    row["checks"][key].update(
                        state="skipped", source="ib-realtime", scheduled_restart=True
                    )
                for key in ("accounts:fresh", "accounts:reconciliation"):
                    row["checks"][key] = {"state": "failed"}
                row["checks"][report.PRODUCER]["reconciliation_recorded"] = False
            elif (at.hour, at.minute) == (23, 46):
                row["checks"]["market:fresh"].update(bar_pause=True)

        f.samples(restart)
        recovery = f.build()
        self.assertEqual(recovery["samples"]["scheduled_recoveries"], 1)
        self.assertEqual(
            recovery["result"], "passed", recovery["failed"] + recovery["insufficient"]
        )

        def lag(index, row):
            add(index, row)
            if index == 1440:
                row["checks"]["accounts:reconciliation"].update(confirmed=1, orders=1)

        f.samples(lag)
        lagging = f.build()
        self.assertEqual(lagging["samples"]["observation"]["expected"], 2)
        self.assertIn("no_account_receipts", lagging["insufficient"])

        def fail(index, row):
            add(index, row)
            for label in report.ACCOUNT_PROBES + report.LOG_PROBES:
                row["checks"][label]["state"] = "failed"

        f.samples(fail)
        failed = f.build()
        self.assertEqual((failed["stability"], failed["result"]), ("failed", "failed"))
        self.assertIn("observer_failure", failed["failed"])
        self.assertEqual(
            failed["samples"]["observation"]["probes"]["diagnostics:sync"]["failed"], 1441
        )

        def consecutive(index, row):
            add(index, row)
            if 60 <= index < 65:
                row["checks"]["diagnostics:recording"]["state"] = "failed"

        f.samples(consecutive)
        self.assertIn("observer_failure", f.build()["failed"])

        def tail(index, row):
            add(index, row)
            if index == 1440:
                row["checks"]["accounts:fresh"]["state"] = "failed"

        f.samples(tail)
        self.assertIn("observer_missing", f.build()["insufficient"])

        def inactive(index, row):
            add(index, row)
            row["checks"]["accounts:reconciliation"]["confirmed"] = 0
            row["checks"]["diagnostics:sync"]["verified_ms"] = None

        f.samples(inactive)
        no_evidence = f.build()
        self.assertIn("no_account_receipts", no_evidence["insufficient"])
        self.assertIn("no_archive_receipts", no_evidence["insufficient"])

    def test_observed_failure_is_not_erased_by_disabling_feature_before_report(self):
        def sample(index, row):
            row["checks"]["accounts:fresh"] = {"state": "failed"}

        self.f.samples(sample)
        self.assertIn("observer_failure", self.f.build()["failed"])

    def test_complete_half_session_no_double_counting_or_secret_output(self):
        f = self.f
        f.samples()
        value = f.build()
        self.assertEqual(value["result"], "passed", value["failed"] + value["insufficient"])
        self.assertEqual(value["samples"]["http_acks"], 1)
        self.assertEqual(value["radar"]["totals"]["expected"], 210)
        self.assertEqual(value["radar"]["rules"]["rsi1m"]["missed"], 107)
        self.assertEqual(value["radar"]["rules"]["rsi1m"]["revised"], 1)
        self.assertEqual(value["paper"]["frames"]["repeat"], 208)
        self.assertEqual(value["paper"]["orders"]["full"], 2)
        self.assertEqual(value["paper"]["orders"]["unchanged"], 208)
        for text in (
            json.dumps(value),
            " ".join(report.text_report(value)),
            " ".join(report.html_report(value)),
        ):
            for hidden in (SECRET, PLAN, POLICY, "15.25", str(self.root), f.key):
                self.assertNotIn(hidden, text)
        self.assertIn("<table>", "".join(report.html_report(value)))

    def test_entire_month_with_dst_weekends_and_short_session(self):
        f = Fixture(self.root / "month", days=30)
        f.samples()
        value = f.build()
        self.assertEqual(value["result"], "passed", value["failed"] + value["insufficient"])
        self.assertEqual(value["samples"]["samples"], 43201)
        self.assertEqual(len(value["radar"]["days"]), 21)
        self.assertEqual(value["radar"]["totals"]["expected"], 390 * 20 + 210)
        self.assertEqual(value["paper"]["orders"]["full"], 42)
        self.assertEqual(value["paper"]["frames"]["timely"], 390 * 20 + 210)

    def test_no_signal_is_distinct_from_no_input_and_missing_days(self):
        f = self.f
        f.samples()
        row = f.evidence["sessions"][-1]
        rule = row["evidence"]["rules"]["rsi5m"]
        rule.update(emitted=0, captured=0)
        value = f.build()
        self.assertEqual(value["stability"], "passed")
        self.assertIn("quiet_rules", value["insufficient"])
        rule["live_checks"] = 0
        self.assertIn("rule_input", f.build()["insufficient"])
        row["evidence"] = None
        value = f.build()
        self.assertIn("missing_session", value["insufficient"])
        self.assertEqual(value["radar"]["days"][0]["gap"], 210)

    def test_incomplete_or_unverified_flow_and_tail_gaps(self):
        f = self.f
        f.samples()
        data = f.evidence["sessions"][-1]["evidence"]
        data.update(signed_trades=0, fresh_books=0)
        data["minutes"].update(
            observed=10,
            live=10,
            ready=0,
            theta=10,
            ib=10,
            flow_fresh=0,
            last=579,
            boards={CODE: dict(active=10, nonempty=1, live=1)},
        )
        value = f.build()
        self.assertEqual(value["result"], "failed")
        self.assertIn("trade_direction", value["insufficient"])
        self.assertEqual(value["radar"]["days"][0]["gap"], 200)
        self.assertIn("theta_coverage", value["failed"])

    def test_continuous_failed_samples_never_pass_even_with_a_current_tail(self):
        f = self.f

        def bad(i, row):
            row["checks"]["paper:decision"].update(state="failed", detail=SECRET)
            if i == 32:
                row["release"] = "0" * 40
            if i == 51:
                row["checks"].pop("paper:account")

        f.samples(bad)
        value = f.build()
        self.assertEqual(value["result"], "failed")
        self.assertIn("identity", value["failed"])
        self.assertEqual(value["samples"]["errors"]["paper:decision"], 1441)
        self.assertIn("required_missing", value["insufficient"])
        self.assertNotIn(SECRET, json.dumps(value))

    def test_sampling_stopped_then_changed_policy_or_missing_close(self):
        f = self.f
        f.samples(lambda i, row: i < 1350 and i != 1111)
        value = f.build()
        self.assertIn("sample_gaps", value["insufficient"])
        self.assertGreater(value["samples"]["tail_seconds"], 5000)
        self.assertEqual(value["samples"]["gaps"], 2)
        f.change(f.orders, "UPDATE trial_identity SET policy=?", ("5" * 64,))
        value = f.build()
        self.assertIn("identity", value["failed"])
        self.assertIn("plan_mismatch", value["failed"])

    def test_minute_strategy_buy_block_is_not_a_fill_or_a_holding_change(self):
        f = self.f
        f.samples()
        f.change(f.decisions, "UPDATE trial_frames SET input_kind='ib_strategy'")
        f.change(f.orders, "UPDATE executions SET filled=0 WHERE replay_offset=1")
        f.change(f.orders, "UPDATE trial_attempts SET submitted=0 WHERE replay_offset=1")
        f.change(f.orders, """UPDATE executions SET status='Filled', previous=0, delta=1,
                     filled=1, price='15.25' WHERE replay_offset=2""")
        f.change(f.orders, "UPDATE trial_attempts SET submitted=1 WHERE replay_offset=2")
        for reason in analysis.BUY_BLOCKS:
            f.change(f.orders, "UPDATE executions SET status=? WHERE replay_offset=1", (reason,))
            value = f.build()
            self.assertEqual(value["result"], "passed", value["failed"] + value["insufficient"])
            self.assertEqual(value["paper"]["frames"]["timely"],210)
            orders = value["paper"]["orders"]
            self.assertEqual((orders["full"], orders["unchanged"], orders["risk_blocked"]), (2,207,1))
            self.assertEqual(orders[reason], 1)
            self.assertIn("买入风控阻断", "".join(report.text_report(value)))
        f.change(f.orders, "UPDATE executions SET filled=1 WHERE replay_offset=1")
        self.assertIn("order_outcome", f.build()["failed"])
        f.change(f.orders, "UPDATE executions SET filled=0 WHERE replay_offset=1")
        f.change(f.orders, "UPDATE executions SET status='session_buy_count',filled=0 WHERE replay_offset=11")
        self.assertIn("order_outcome", f.build()["failed"])

    def blocked_buy(self, next_offset):
        f = self.f
        f.change(f.decisions, "UPDATE trial_frames SET input_kind='ib_strategy'")
        f.change(f.orders, "UPDATE executions SET status='session_buy_count',filled=0 WHERE replay_offset=1")
        f.change(f.orders, "UPDATE trial_attempts SET submitted=0 WHERE replay_offset=1")
        f.change(f.orders, """UPDATE executions SET status='Filled', previous=0, delta=1,
                     filled=1, price='15.25' WHERE replay_offset=?""", (next_offset,))
        f.change(f.orders, "UPDATE trial_attempts SET submitted=1 WHERE replay_offset=?", (next_offset,))
        return f

    def test_blocked_buy_must_be_between_decision_and_check_even_outside_the_report(self):
        f = self.blocked_buy(2)
        with closing(sqlite3.connect(f.orders)) as orders:
            signal, created = map(int, orders.execute(
                "SELECT signal_ns,created_ns FROM executions WHERE replay_offset=1"
            ).fetchone())
        # A later duplicate check must not repair an impossible first receipt.
        f.change(f.orders, """INSERT INTO trial_attempts
                 SELECT at_ns+300000000000,replay_offset,plan_sha256,result,0,targets,policy
                 FROM trial_attempts WHERE replay_offset=1""")
        for value in ("1", str(signal - 1), str(signal + 1), str(created + 2),
                      str(created + 181 * trial.NS), str(created + 8 * 3600 * trial.NS),
                      str(analysis.epoch_ns(f.end) + 1), "0" + str(created), "invalid"):
            with self.subTest(stamp=value):
                f.change(f.orders, "UPDATE executions SET created_ns=? WHERE replay_offset=1", (value,))
                failed = set()
                analysis.ledger_summary(f.data, f.start, f.end, f.conf, [], f.cal, failed, set())
                self.assertIn("order_time", failed)
        f.change(f.orders, "UPDATE executions SET created_ns=? WHERE replay_offset=1", (str(created),))
        f.samples()
        self.assertEqual(f.build()["result"], "passed")

    def test_short_window_does_not_replace_a_first_check_with_a_later_retry(self):
        f = self.blocked_buy(2)
        opened, _ = analysis.window(*next(iter(f.cal.items())))
        cut = opened + timedelta(seconds=63)
        f.change(f.orders, """INSERT INTO trial_attempts
                 SELECT at_ns+3000000000,replay_offset,plan_sha256,result,0,targets,policy
                 FROM trial_attempts WHERE replay_offset=1""")
        f.change(f.orders, """UPDATE executions SET created_ns=CAST(created_ns AS INTEGER)+2000000000
                 WHERE replay_offset=1""")
        for start, checks in ((f.start, 211), (cut, 210)):
            failed = set()
            data, _ = analysis.ledger_summary(f.data, start, f.end, f.conf, [], f.cal, failed, set())
            self.assertIn("order_time", failed)
            self.assertEqual(data["orders"]["risk_blocked"], 1)
            self.assertEqual(data["attempts"]["checked"], checks)

    def test_block_after_cut_checks_original_target_count_and_submission(self):
        f = self.blocked_buy(2)
        opened, _ = analysis.window(*next(iter(f.cal.items())))
        cut = opened + timedelta(seconds=63)
        f.change(f.orders, "UPDATE trial_attempts SET at_ns=at_ns+3000000000 WHERE replay_offset=1")
        f.change(f.orders, """UPDATE executions SET created_ns=CAST(created_ns AS INTEGER)+2000000000
                 WHERE replay_offset=1""")
        for targets, submitted in ((0, 0), (2, 0), (1, 1), (1, 0)):
            with self.subTest(targets=targets, submitted=submitted):
                f.change(f.orders, "UPDATE trial_attempts SET targets=?,submitted=? WHERE replay_offset=1",
                         (targets, submitted))
                failed = set()
                data, _ = analysis.ledger_summary(f.data, cut, f.end, f.conf, [], f.cal, failed, set())
                self.assertEqual(data["orders"]["risk_blocked"], 1)
                self.assertEqual(failed, set() if (targets, submitted) == (1, 0) else {"target_mismatch"})
        f.change(f.decisions, "UPDATE trial_frames SET targets=2 WHERE replay_offset=1")
        f.change(f.orders, "UPDATE trial_attempts SET targets=2 WHERE replay_offset=1")
        failed = set()
        analysis.ledger_summary(f.data, cut, f.end, f.conf, [], f.cal, failed, set())
        self.assertIn("target_mismatch", failed)

    def test_previous_block_must_have_a_valid_clock_and_a_matching_decision(self):
        f = self.blocked_buy(2)
        opened, _ = analysis.window(*next(iter(f.cal.items())))
        cut = opened + timedelta(seconds=90)
        f.change(f.orders, "UPDATE executions SET created_ns='1' WHERE replay_offset=1")
        failed = set()
        analysis.ledger_summary(f.data, cut, f.end, f.conf, [], f.cal, failed, set())
        self.assertIn("order_time", failed)
        f.change(f.orders, """UPDATE executions SET created_ns=CAST(signal_ns AS INTEGER)+2000000001
                 WHERE replay_offset=1""")
        f.change(f.decisions, "UPDATE execution_targets SET shares='2' WHERE replay_offset=1")
        failed = set()
        analysis.ledger_summary(f.data, cut, f.end, f.conf, [], f.cal, failed, set())
        self.assertIn("target_mismatch", failed)

    def test_previous_block_cannot_borrow_a_future_or_other_plan_check(self):
        f = self.blocked_buy(2)
        opened, _ = analysis.window(*next(iter(f.cal.items())))
        cut = opened + timedelta(seconds=90)
        f.change(f.orders, """INSERT INTO trial_attempts
                 SELECT ?,replay_offset,plan_sha256,result,0,targets,policy
                 FROM trial_attempts WHERE replay_offset=1""", (analysis.epoch_ns(f.end) + 1,))
        f.change(f.orders, """UPDATE trial_attempts SET plan_sha256=?
                 WHERE replay_offset=1 AND at_ns<?""", ("e" * 64, analysis.epoch_ns(cut)))
        missing = set()
        data, _ = analysis.ledger_summary(f.data, cut, f.end, f.conf, [], f.cal, set(), missing)
        self.assertIn("missing_execution_receipt", missing)
        self.assertEqual(data["orders"]["risk_blocked"], 0)
        self.assertEqual(data["attempts"]["checked"], 209)

    def test_prior_block_allows_a_policy_change_between_windows_only(self):
        f = self.blocked_buy(2)
        opened, _ = analysis.window(*next(iter(f.cal.items())))
        cut = opened + timedelta(seconds=90)
        # Restarting with another verification interval changes the execution
        # policy digest. The old plan and inventory have not changed.
        f.change(f.orders, "UPDATE trial_attempts SET policy=? WHERE replay_offset=1", ("e" * 64,))
        for start, expected in ((f.start, {"plan_mismatch"}), (cut, set())):
            failed, unknown = set(), set()
            analysis.ledger_summary(f.data, start, f.end, f.conf, [], f.cal, failed, unknown)
            self.assertEqual(failed, expected)
            self.assertEqual(unknown, set())
        f.change(f.orders, "UPDATE trial_attempts SET policy='bad' WHERE replay_offset=1")
        failed = set()
        analysis.ledger_summary(f.data, cut, f.end, f.conf, [], f.cal, failed, set())
        self.assertIn("plan_mismatch", failed)

    def test_minute_block_must_be_executable_on_the_original_input(self):
        f = self.blocked_buy(2)
        opened, _ = analysis.window(*next(iter(f.cal.items())))
        for kind, following, reason, valid in (
            ("ib_strategy", 0, "session_buy_count", False),
            ("session", 1, "session_buy_count", False),
            ("replay", 1, "session_buy_budget", False),
            ("ib_minutes", 1, "position_value_limit", False),
            ("ib_minutes", 1, "session_buy_count", True),
            ("ib_minutes", 1, "session_buy_budget", True),
            ("ib_strategy", 1, "position_value_limit", True),
        ):
            f.change(f.decisions, "UPDATE trial_frames SET input_kind=?,following=? WHERE replay_offset=1",
                     (kind, following))
            f.change(f.orders, "UPDATE executions SET status=? WHERE replay_offset=1", (reason,))
            for seconds in (30, 90):
                with self.subTest(kind=kind, following=following, reason=reason, cut=seconds):
                    failed = set()
                    start = opened + timedelta(seconds=seconds)
                    analysis.ledger_summary(f.data, start, f.end, f.conf, [], f.cal, failed, set())
                    self.assertEqual(failed, set() if valid else {"target_mismatch"})

    def test_prior_closed_skip_conflicts_with_a_block_but_other_plans_do_not(self):
        f = self.blocked_buy(2)
        opened, _ = analysis.window(*next(iter(f.cal.items())))
        cut = opened + timedelta(seconds=90)
        f.change(f.orders, """INSERT INTO trial_attempts
                 SELECT at_ns-1,replay_offset,?,'closed_skip',0,targets,policy
                 FROM trial_attempts WHERE replay_offset=1""", ("e" * 64,))
        for plan, expected in (("e" * 64, set()), (PLAN, {"target_mismatch"})):
            f.change(f.orders, "UPDATE trial_attempts SET plan_sha256=? WHERE result='closed_skip'", (plan,))
            failed = set()
            analysis.ledger_summary(f.data, cut, f.end, f.conf, [], f.cal, failed, set())
            self.assertEqual(failed, expected)

    def test_prior_minute_skip_matches_the_same_signal_after_a_replay_offset_change(self):
        f = self.blocked_buy(2)
        opened, _ = analysis.window(*next(iter(f.cal.items())))
        cut = opened + timedelta(seconds=90)
        signal = analysis.epoch_ns(opened + timedelta(minutes=1))
        trace = hashlib.sha256(f"decision\0{PLAN}\0{signal}".encode()).hexdigest()[:32]
        f.change(f.orders, """CREATE TABLE minute_attempts(
                 trace TEXT,at_ns INTEGER,result TEXT,probe INTEGER)""")
        f.change(f.orders, "INSERT INTO minute_attempts VALUES(?,?,'closed_skip',0)", (trace, signal + 1))
        for probe, at, expected in ((0, signal + 1, {"target_mismatch"}), (1, signal + 1, set()),
                                    (0, analysis.epoch_ns(f.end) + 1, set())):
            f.change(f.orders, "UPDATE minute_attempts SET probe=?, at_ns=?", (probe, at))
            failed = set()
            analysis.ledger_summary(f.data, cut, f.end, f.conf, [], f.cal, failed, set())
            self.assertEqual(failed, expected)

    def traced_block(self, next_offset=2):
        f = self.blocked_buy(next_offset)
        f.change(f.orders, """CREATE TABLE minute_attempts(
                 trace TEXT,at_ns INTEGER,result TEXT,probe INTEGER)""")
        with closing(sqlite3.connect(f.orders)) as db, db:
            for at, signal in db.execute("""SELECT a.at_ns,o.signal_ns FROM trial_attempts a
                    JOIN executions o USING(replay_offset)"""):
                trace = hashlib.sha256(f"decision\0{PLAN}\0{signal}".encode()).hexdigest()[:32]
                db.execute("INSERT INTO minute_attempts VALUES(?,?,'checked',0)", (trace, at))
        return f

    def test_other_minutes_at_same_offset_cannot_invalidate_a_block_after_rebuild(self):
        f = self.traced_block()
        old = analysis.epoch_ns(f.start - timedelta(hours=1))
        for index, result in enumerate(("closed_skip", "checked")):
            at = old + index * MINUTE
            trace = hashlib.sha256(f"decision\0{PLAN}\0{at}".encode()).hexdigest()[:32]
            f.change(f.orders, "INSERT INTO minute_attempts VALUES(?,?,?,0)", (trace, at, result))
            f.change(f.orders, "INSERT INTO trial_attempts VALUES(?,1,?,?,0,0,?)",
                     (at, PLAN, result, POLICY))
            failed, unknown = set(), set()
            data, _ = analysis.ledger_summary(f.data, f.start, f.end, f.conf, [], f.cal, failed, unknown)
            self.assertEqual((failed, unknown), (set(), set()))
            self.assertEqual(data["attempts"]["checked"], 210)
            self.assertEqual(data["orders"]["risk_blocked"], 1)

    def test_wrong_trace_cannot_confirm_a_block_at_the_same_offset(self):
        f = self.traced_block()
        f.change(f.orders, """UPDATE minute_attempts SET trace=(
                 SELECT trace FROM minute_attempts ORDER BY at_ns LIMIT 1 OFFSET 1)
                 WHERE at_ns=(SELECT min(at_ns) FROM minute_attempts)""")
        failed, unknown = set(), set()
        analysis.ledger_summary(f.data, f.start, f.end, f.conf, [], f.cal, failed, unknown)
        self.assertIn("missing_execution_receipt", unknown)

    def test_same_minute_after_rebuild_keeps_its_first_receipt_across_offsets(self):
        f = self.traced_block()
        f.change(f.orders, "UPDATE trial_attempts SET replay_offset=700 WHERE replay_offset=1")
        f.change(f.orders, "UPDATE executions SET replay_offset=800 WHERE replay_offset=1")
        failed, unknown = set(), set()
        data, _ = analysis.ledger_summary(f.data, f.start, f.end, f.conf, [], f.cal, failed, unknown)
        self.assertEqual((failed, unknown), (set(), set()))
        self.assertEqual(data["orders"]["risk_blocked"], 1)
        f.change(f.orders, """INSERT INTO trial_attempts SELECT at_ns+3000000000,1,plan_sha256,
                 result,0,targets,policy FROM trial_attempts WHERE replay_offset=700""")
        f.change(f.orders, """INSERT INTO minute_attempts SELECT trace,at_ns+3000000000,result,probe
                 FROM minute_attempts ORDER BY at_ns LIMIT 1""")
        f.change(f.orders, """UPDATE executions SET created_ns=CAST(created_ns AS INTEGER)+2000000000
                 WHERE replay_offset=800""")
        analysis.ledger_summary(f.data, f.start, f.end, f.conf, [], f.cal, failed, unknown)
        self.assertIn("order_time", failed)

    def test_rebuilt_offset_does_not_make_an_unfilled_repeat_safe_to_skip(self):
        f = self.traced_block(3)
        opened, _ = analysis.window(*next(iter(f.cal.items())))
        cut = opened + timedelta(seconds=90)
        f.change(f.orders, """DELETE FROM minute_attempts WHERE at_ns IN
                 (SELECT at_ns FROM trial_attempts WHERE replay_offset=2)""")
        f.change(f.orders, "DELETE FROM trial_attempts WHERE replay_offset=2")
        f.change(f.orders, "DELETE FROM executions WHERE replay_offset=2")
        # The stored block has the same offset as the next (unexamined)
        # minute in the rebuilt source. It still predates that signal.
        f.change(f.orders, "UPDATE executions SET replay_offset=2 WHERE replay_offset=1")
        f.change(f.orders, "UPDATE trial_attempts SET replay_offset=2 WHERE replay_offset=1")
        failed, unknown = set(), set()
        analysis.ledger_summary(f.data, cut, f.end, f.conf, [], f.cal, failed, unknown)
        self.assertFalse(failed)
        self.assertIn("unchecked_change", unknown)

    def test_new_signal_after_a_block_is_not_an_already_satisfied_repeat(self):
        f = self.blocked_buy(3)
        f.change(f.orders, "DELETE FROM trial_attempts WHERE replay_offset=2")
        f.change(f.orders, "DELETE FROM executions WHERE replay_offset=2")
        f.samples()
        value = f.build()
        self.assertIn("unchecked_change", value["insufficient"])
        self.assertEqual(value["paper"]["frames"]["unchecked_changes"], 1)
        self.assertNotEqual(value["result"], "passed")

    def test_blocked_buy_requires_whole_units_even_when_the_delta_balances(self):
        f = self.blocked_buy(2)
        f.change(f.orders, "UPDATE executions SET previous=0.5,delta=0.5 WHERE replay_offset=1")
        with closing(sqlite3.connect(f.orders)) as orders:
            orders.row_factory = sqlite3.Row
            row = orders.execute("SELECT * FROM executions WHERE replay_offset=1").fetchone()
            self.assertEqual(analysis.outcome(row), "invalid")

    def test_blocked_position_carries_over_the_report_boundary(self):
        f = self.blocked_buy(2)
        day, close = next(iter(f.cal.items()))
        opened, _ = analysis.window(day, close)

        def read(start):
            failed = set()
            data, _ = analysis.ledger_summary(f.data, start, f.end, f.conf, [], f.cal, failed, set())
            return failed, data["orders"]

        cut = opened + timedelta(seconds=90)
        failed, orders = read(cut)
        self.assertNotIn("holding_changed", failed)
        self.assertEqual(orders["risk_blocked"], 0)
        # The first in-window check falsely claims that the blocked buy
        # reached its target. A shorter report must still catch this.
        f.change(f.orders, """UPDATE executions SET previous=1,delta=0,status='unchanged',
                     filled=0,price=NULL WHERE replay_offset=2""")
        f.change(f.orders, "UPDATE trial_attempts SET submitted=0 WHERE replay_offset=2")
        for start in (f.start, cut):
            with self.subTest(start=start):
                failed, orders = read(start)
                self.assertIn("holding_changed", failed)
                self.assertEqual(orders["position_changes"], 1)

    def test_first_block_in_window_must_match_a_fill_before_the_window(self):
        f = self.f
        day, close = next(iter(f.cal.items()))
        opened, _ = analysis.window(day, close)
        cut = opened + timedelta(seconds=90)
        f.change(f.decisions, "UPDATE trial_frames SET input_kind='ib_strategy'")
        f.change(f.decisions, "UPDATE execution_targets SET shares='2' WHERE replay_offset=2")
        f.change(f.orders, """UPDATE executions SET status='position_value_limit',price='15.25',
                 previous=1,target=2,delta=1,filled=0 WHERE replay_offset=2""")
        failed = set()
        analysis.ledger_summary(f.data, cut, f.end, f.conf, [], f.cal, failed, set())
        self.assertEqual(failed, set())
        f.change(f.orders, "UPDATE executions SET previous=0,delta=2 WHERE replay_offset=2")
        f.change(f.orders, """UPDATE executions SET previous=0,delta=1,price='15.25',
                 status='Filled',filled=1 WHERE replay_offset=3""")
        f.change(f.orders, "UPDATE trial_attempts SET submitted=1 WHERE replay_offset=3")
        data, _ = analysis.ledger_summary(f.data, cut, f.end, f.conf, [], f.cal, failed, set())
        self.assertIn("holding_changed", failed)
        self.assertEqual(data["orders"]["position_changes"], 1)

    def test_blocked_buys_require_an_exact_positive_limit(self):
        f = self.blocked_buy(2)
        for price in (None, "", "0", "0.000", "-1.23", "+1", "02.25", "1e1",
                      "NaN", "Infinity", "1" * 29, "0." + "1" * 28, "invalid"):
            with self.subTest(price=price):
                f.change(f.orders, "UPDATE executions SET price=? WHERE replay_offset=1", (price,))
                failed = set()
                analysis.ledger_summary(f.data, f.start, f.end, f.conf, [], f.cal, failed, set())
                self.assertIn("order_outcome", failed)
        for price in ("15.2500", "0." + "1" * 27, "1", "1" * 28):
            with self.subTest(valid=price):
                f.change(f.orders, "UPDATE executions SET price=? WHERE replay_offset=1", (price,))
                failed = set()
                analysis.ledger_summary(f.data, f.start, f.end, f.conf, [], f.cal, failed, set())
                self.assertEqual(failed, set())

    def test_structural_coherence_pending_from_before_window_partial_and_cancel(self):
        f = self.f
        f.samples()
        f.change(
            f.orders, "UPDATE executions SET status='Cancelled',filled=0 WHERE replay_offset=1"
        )
        f.change(
            f.orders,
            "UPDATE executions SET status='pending',filled=NULL,created_ns='1' WHERE replay_offset=11",
        )
        f.change(
            f.orders,
            "UPDATE executions SET target=4,delta=3,status='Cancelled',filled=1 WHERE replay_offset=2",
        )
        f.change(f.decisions, "DELETE FROM execution_targets WHERE replay_offset=3")
        value = f.build()
        self.assertEqual(value["result"], "failed")
        self.assertIn("unconfirmed", value["failed"])
        self.assertIn("target_mismatch", value["failed"])
        self.assertEqual(value["paper"]["orders"]["cancelled"], 1)
        self.assertEqual(value["paper"]["orders"]["partial"], 1)
        self.assertEqual(value["paper"]["orders"]["unresolved_all_time"], 1)

    def test_no_replay_or_historical_substitute_for_live_decisions(self):
        f = self.f
        f.samples()
        f.change(f.decisions, "UPDATE trial_frames SET following=0")
        f.change(f.orders, "DELETE FROM trial_attempts WHERE replay_offset=11")
        value = f.build()
        self.assertEqual(value["result"], "insufficient")
        for key in ("input_gaps", "no_live_targets", "unchecked_change"):
            self.assertIn(key, value["insufficient"])
        self.assertEqual(value["paper"]["frames"]["superseded"], 1)

    def test_stale_or_unconfirmed_ledger_rejects_other_account_and_symlink(self):
        f = self.f
        at = analysis.epoch_ns(f.end)
        f.change(f.orders, "UPDATE trial_heartbeat SET verified_ns=1,at_ns=2")
        checks, _ = trial.ledger_checks(f.data, f.conf, at)
        self.assertEqual(checks["account"]["state"], "failed")
        self.assertEqual(checks["executor"]["state"], "failed")
        extra = f.folder / ("paper-" + "e" * 24 + ".sqlite3")
        extra.touch()
        with self.assertRaises(ValueError):
            trial.ledger_checks(f.data, f.conf, at)
        extra.unlink()
        target = f.folder / "different"
        f.orders.rename(target)
        f.orders.symlink_to(target)
        with self.assertRaises(ValueError):
            trial.ledger_checks(f.data, f.conf, at)

    def test_daily_sessions_are_not_subject_to_intraday_freshness(self):
        f = Fixture(self.root / "daily", days=5, mode="session")
        f.samples()
        value = f.build()
        self.assertEqual(value["result"], "passed", value["failed"] + value["insufficient"])
        self.assertTrue(all(day["input_expected"] == 1 for day in value["radar"]["days"]))


class ProbeTests(unittest.TestCase):
    def setUp(self):
        self.enterContext(patch.dict(os.environ, {}, clear=True))
        self.root = Path(self.enterContext(TemporaryDirectory()))
        self.f = Fixture(self.root)
        self.service = {
            "deployment": {"profile": "cloudbox", "market_source": "ib", "release": RELEASE},
            "services": {
                "finance-api": {
                    "enabled": True,
                    "state": "RUNNING",
                    "ready_url": "http://127.0.0.1:32101/healthz/ready",
                },
                "finance-collector": {
                    "enabled": True,
                    "state": "RUNNING",
                    "ready": 503,
                    "ready_url": "http://127.0.0.1:32102/healthz/ready",
                },
            },
        }
        self.at = datetime(2024, 11, 29, 15, 0, tzinfo=timezone.utc)
        self.radar = {
            "generated_at": self.at.isoformat(),
            "minute": 600,
            "session": "2024-11-29",
            "close_minute": 780,
            "regular": True,
            "ib": "connected",
            "theta": "connected",
            "totals": {
                "selected": 10,
                "live": 9,
                "ready": 8,
                "blocked": 0,
                "protected_overflow": 0,
            },
            "motion": {"measured": 8},
            "scanner": {"boards": [{"code": CODE, "state": "active"}]},
        }
        self.coverage = {"session": "2024-11-29", "coverage": {"last_ms": 600 * 60 * 1000 - 500}}
        self.last = dict(
            input_kind="ib_minutes",
            following=1,
            event_ns=str(analysis.epoch_ns(self.at) - MINUTE),
            at_ns=analysis.epoch_ns(self.at) - MINUTE + trial.NS,
        )
        self.collector = {
            "source": "ib-realtime",
            "state": "degraded",
            "instruments": [{"instrument": SECRET, "age_seconds": 500, "stale": True}],
            "checks": [
                {"name": k, "ok": True}
                for k in ["source_connected", "backfill_complete", "catalog_writable"]
            ]
            + [
                {"name": "fresh:" + SECRET, "ok": False},
                {"name": "heartbeat_published", "ok": False},
            ],
        }

    def fetch(self, url, timeout, local):
        self.assertTrue(local)
        self.assertEqual(timeout, self.f.conf["timeout_seconds"])
        if url == "http://127.0.0.1:32102/status":
            return 200, self.collector
        if url == "http://127.0.0.1:32101/api/v1/market/radar?limit=1":
            return 200, self.radar
        self.assertEqual(
            url, "http://127.0.0.1:32101/api/v1/market/radar/alerts?session_date=2024-11-29"
        )
        return 200, self.coverage

    def read(self):
        return trial.radar_checks(self.service, self.f.conf, self.at, self.last, self.fetch)

    def test_auto_scanner_threshold_preserves_legacy_trial_identity(self):
        with trial.readers(self.f.data) as (orders, decisions):
            def key(scanners):
                return trial.identity(orders, decisions, dict(self.f.conf, paper_scanners=scanners))[0]
            self.assertEqual(key("auto"), key(10))
            self.assertNotEqual(key("auto"), key(0))

    def test_static_reference_budget_skips_retired_checks_but_verifies_live_lines(self):
        self.f.conf["paper_scanners"] = "auto"
        self.radar.update(
            positions="disabled",
            history="disabled",
            budget=dict(
                lines=8,
                reserve=5,
                core=3,
                locked=0,
                premarket=0,
                expiring=0,
                flow=0,
                hold_minutes=0,
                replacement_margin=0,
            ),
        )
        self.radar["totals"].update(live=3, selected=3, ready=0)
        del self.radar["scanner"], self.radar["motion"]
        result = self.read()
        self.assertTrue(result["radar"]["references_only"])
        self.assertEqual(result["lines"]["state"], "ok")
        for name in ("factors", "scanners"):
            self.assertEqual(result[name]["state"], "skipped")
        self.radar["totals"]["live"] = 2
        self.assertEqual(self.read()["lines"]["state"], "failed")
        self.f.conf["paper_scanners"] = 1
        self.assertIn("incompatible", self.read()["scanners"]["detail"])

    def test_static_reference_report_distinguishes_inactive_and_missing_evidence(self):
        f = self.f
        f.conf["paper_scanners"] = "auto"
        f.evidence.update(references_only=True, history=False, boards=[])
        for session_row in f.evidence["sessions"]:
            session_row.update(references_only=True)
            data = session_row["evidence"]
            n = data["minutes"]["observed"]
            data.update(review=None, rules={})
            data["minutes"].update(
                live_core_slots=2 * n,
                core_slots=2 * n,
                live_slots=3 * n,
                selected_slots=3 * n,
                ready=0,
                ready_slots=0,
                boards={},
                motion=dict(measured=0, up=0, down=0),
            )

        def static_sample(_index, row):
            row["checks"]["paper:radar"]["references_only"] = True
            for key in ("paper:factors", "paper:scanners"):
                row["checks"][key] = trial.skipped("static references only")

        with trial.readers(f.data) as (orders, decisions):
            f.key = trial.identity(orders, decisions, f.conf)[0]
        f.samples(static_sample)
        value = f.build()
        self.assertEqual(value["failed"], [])
        self.assertEqual(value["stability"], "passed", value["insufficient"])
        self.assertIn("未验证", str(list(report.panels(value))))
        f.conf["paper_scanners"] = 1
        self.assertIn("radar_configuration", f.build()["failed"])
        f.conf["paper_scanners"] = "auto"
        f.evidence["sessions"][-1]["evidence"]["minutes"]["live_core_slots"] = 0
        self.assertIn("line_coverage", f.build()["failed"])
        f.evidence["sessions"][-1]["evidence"] = None
        self.assertIn("missing_session", f.build()["insufficient"])

    def test_loopback_only_fresh_independent_direction_probes(self):
        self.assertTrue(all(v["state"] == "ok" for v in self.read().values()))
        self.coverage["coverage"]["last_ms"] -= 91_000
        self.radar["totals"]["ready"] = 0
        self.last["following"] = 0
        self.radar["scanner"]["boards"].append({"code": CODE, "state": "active"})
        self.assertEqual(
            {k for k, v in self.read().items() if v["state"] == "failed"},
            {"theta", "factors", "input", "scanners"},
        )
        self.radar["totals"]["live"] = 7
        del self.radar["scanner"]["boards"][0]["code"]
        with self.assertRaises(KeyError):
            self.read()
        self.radar["scanner"]["boards"].pop(0)
        self.assertEqual(self.read()["lines"]["state"], "failed")
        self.radar["generated_at"] = (self.at - timedelta(seconds=46)).isoformat()
        with self.assertRaises(ValueError):
            self.read()
        self.service["services"]["finance-api"]["ready_url"] = (
            "http://127.0.0.1:32101@other.invalid/"
        )
        with self.assertRaisesRegex(ValueError, "loopback"):
            self.read()

    def test_new_york_midnight_uses_the_probed_clock_and_rejects_stale_samples(self):
        self.at = datetime(2024, 11, 30, 5, 0, 1, tzinfo=timezone.utc)
        before = self.at - timedelta(seconds=2)
        self.radar.update(minute=1439, regular=False, generated_at=before.isoformat())
        self.assertEqual(self.read()["radar"]["asof"], int(before.timestamp()))

        def change(i, row):
            at = datetime.fromisoformat(row["timestamp"]).astimezone(trial.NY)
            if at.hour == 0 and at.minute == 0:
                row["checks"]["paper:radar"].update(asof=int(at.timestamp()) - 1, close=0)

        self.f.samples(change)
        self.assertNotIn("clock", self.f.build()["failed"])

        def stale(i, row):
            if i == 211:
                row["checks"]["paper:radar"]["asof"] -= 600

        self.f.samples(stale)
        self.assertIn("clock", self.f.build()["failed"])

    def test_only_stale_bars_after_close_are_suppressed(self):
        checks = self.f.sample(END)["checks"]
        checks["market:fresh"].update(
            state="failed", detail="degraded", instrument_count=1, stale_count=1
        )
        checks["service:finance-collector:ready"].update(state="failed", detail="HTTP 503")

        def probe():
            trial.closed_market(checks, self.service, self.f.conf, self.fetch)
            return checks["market:fresh"]["state"]

        checks["paper:radar"]["regular"] = True
        self.assertEqual(probe(), "failed")
        checks["paper:radar"]["regular"] = False
        for item in self.collector["checks"][:3]:
            item["ok"] = False
            self.assertEqual(probe(), "failed")
            item["ok"] = True
        checks["market:fresh"]["detail"] = "expired"
        self.assertEqual(probe(), "failed")
        checks["market:fresh"]["detail"] = "degraded"
        self.assertEqual(probe(), "skipped")
        self.assertEqual(checks["service:finance-collector:ready"]["state"], "skipped")
        self.assertNotIn(SECRET, json.dumps(checks))

    def attempt(self, instant, kind):
        self.f.change(
            self.f.orders,
            "INSERT INTO trial_attempts VALUES(?,210,?,?,0,NULL,?)",
            (analysis.epoch_ns(instant), PLAN, kind, POLICY),
        )

    def test_recovery_grace_is_bounded_idle_and_outside_rth(self):
        f = self.f
        f.samples()
        self.radar.update(regular=False, minute=1290, generated_at=END.isoformat())
        end_ns = analysis.epoch_ns(END)
        self.attempt(END - timedelta(seconds=80), "probe_offline")
        f.change(
            f.orders,
            "UPDATE trial_heartbeat SET state='reconnecting',verified_ns=?",
            (end_ns - 370 * trial.NS,),
        )
        with patch.object(trial.time, "time_ns", return_value=end_ns):
            checks = trial.observe(f.root, f.conf, self.service, END, self.fetch)
            self.assertEqual(checks["paper:executor"]["state"], "ok")
            self.assertEqual(checks["paper:executor"]["idle_retry_seconds"], 80)
            self.assertEqual(trial.ledger_checks(f.data, f.conf)[0]["account"]["state"], "failed")
        self.assertIn("probe_offline", f.build()["failed"])
        f.change(f.orders, "UPDATE trial_heartbeat SET state='following',verified_ns=?", (end_ns,))
        self.attempt(END - timedelta(seconds=10), "verified")
        value = f.build()
        self.assertEqual(value["result"], "passed", value["failed"] + value["insufficient"])
        self.assertEqual(value["paper"]["attempts"]["overnight_recovered"], 1)
        self.attempt(self.at, "probe_offline")
        self.attempt(self.at + timedelta(seconds=60), "verified")
        self.assertIn("probe_offline", f.build()["failed"])
        f.change(
            f.orders, "DELETE FROM trial_attempts WHERE result IN ('verified','probe_offline')"
        )
        self.attempt(END - timedelta(seconds=205), "probe_offline")
        self.attempt(END, "verified")
        self.assertIn("probe_offline", f.build()["failed"])

    def test_closed_skip_never_authorizes_a_later_order(self):
        f = self.f
        f.samples()
        f.change(f.orders, "DELETE FROM executions WHERE replay_offset=210")
        f.change(f.orders, "UPDATE trial_attempts SET result='closed_skip' WHERE replay_offset=210")
        f.change(f.decisions, "UPDATE execution_targets SET shares='1' WHERE replay_offset=210")
        value = f.build()
        self.assertEqual(value["result"], "passed", value["failed"] + value["insufficient"])
        self.assertEqual(value["paper"]["frames"]["closed_skip"], 1)
        f.change(
            f.orders,
            "UPDATE trial_attempts SET result='closed_skip',submitted=0 WHERE replay_offset=11",
        )
        self.assertIn("target_mismatch", f.build()["failed"])

    def test_offline_order_and_unchecked_replays_cannot_validate_a_live_trial(self):
        f = self.f
        f.samples()
        f.change(f.decisions, "UPDATE trial_frames SET following=0 WHERE replay_offset IN (1,11)")
        value = f.build()
        self.assertEqual(value["paper"]["orders"]["unverified_fills"], 2)
        self.assertIn("no_fills", value["insufficient"])
        f.change(
            f.orders,
            "UPDATE executions SET created_ns=? WHERE replay_offset=1",
            (str(analysis.epoch_ns(END)),),
        )
        self.assertIn("order_time", f.build()["failed"])
        data = f.evidence["sessions"][-1]["evidence"]
        data["minutes"]["universe_slots"] *= 100
        data["minutes"]["boards"][CODE]["live"] = 0
        data["rules"]["rsi5m"].update(replay_checks=0, detected=0, captured=0)
        self.assertTrue(
            {"daily_history", "scanner_no_live", "replay_unconfirmed"}
            <= set(f.build()["insufficient"])
        )

    def test_left_edge_and_broken_overnight_collector(self):
        f = self.f

        def gaps(i, row):
            if i == 3:
                row["checks"]["service:finance-collector:ready"]["state"] = "failed"
            return i > 2

        f.samples(gaps)
        value = f.build()
        self.assertIn("required_failures", value["failed"])
        self.assertIn("sample_gaps", value["insufficient"])

    def test_local_report_cli_overlay_and_exit_status(self):
        config = self.root / "config"
        config.mkdir()
        settings = config / "health.yaml"
        (config / "runtime.env").write_text("FERTILE_HEALTH_CONFIG=" + str(settings) + "\n")
        settings.write_text("paper_trial: true\npaper_scanners: 1\ninterval_seconds: 60\n")
        self.assertTrue(watch.settings(self.root)["paper_trial"])
        self.f.samples()
        data = self.f.build()
        for fmt in ("text", "html", "json"):
            output = StringIO()
            with (
                patch.object(sys, "argv", ["paper-report", "--format", fmt]),
                patch.object(sys, "stdout", output),
                patch.object(report, "resolve_root", return_value=self.root),
                patch.object(report, "build", return_value=data),
            ):
                self.assertEqual(report.main(), 0)
            self.assertNotIn(SECRET, output.getvalue())
        settings.write_text("paper_trial: true\ninterval_seconds: 120\n")
        with self.assertRaisesRegex(ValueError, "60"):
            watch.settings(self.root)

    def test_rule_inputs_without_review_are_counted_but_not_called_revisions(self):
        f = self.f
        f.samples()
        data = f.evidence["sessions"][-1]["evidence"]
        data["review"] = None
        data["minutes"].update(live_slots=210 * 95, selected_slots=210 * 95, ready_slots=195)
        value = f.build()
        rule = value["radar"]["rules"]["rsi1m"]
        self.assertEqual(
            (rule["unchecked_replay"], rule["emitted"], rule["live_checks"]), (4, 4, 200)
        )
        self.assertEqual((rule["revised"], rule["missed"]), (0, 0))
        self.assertIn("indicators", value["failed"])
        self.assertIn("missing_review", value["insufficient"])
        self.radar["totals"]["ready"] = 1
        self.assertEqual(self.read()["factors"]["state"], "failed")

    def test_unexpected_pause_during_normal_trading(self):
        f = self.f
        f.samples()
        f.change(f.orders, "DELETE FROM executions WHERE replay_offset>=61")
        f.change(
            f.orders,
            "UPDATE trial_attempts SET result='closed_skip',submitted=0 WHERE replay_offset>=61",
        )
        f.change(
            f.decisions,
            "UPDATE execution_targets SET shares=CAST(replay_offset%2 AS TEXT) WHERE replay_offset>=61",
        )
        value = f.build()
        self.assertIn("unexpected_skip", value["failed"])
        self.assertIn("unchecked_change", value["insufficient"])
        self.assertEqual(value["paper"]["frames"]["unchecked_changes"], 149)

    def test_prior_close_is_not_mistaken_for_unproven_fill(self):
        f = Fixture(self.root / "custom", days=9, mode="session")
        f.samples()
        f.days = 4
        # The release CLI always clips evidence to the requested window.
        f.evidence = calendar(f.days, f.end)
        value = f.build()
        self.assertEqual(value["paper"]["orders"]["prior_window"], 1)
        self.assertNotIn("unverified_fills", value["insufficient"])
        self.assertEqual(value["result"], "passed", value["failed"] + value["insufficient"])

    def test_duration_bound_on_planned_restart_and_first_bar(self):
        moment = END.replace(day=29, hour=23, minute=45)

        def probing(at):
            checks = self.f.sample(at)["checks"]
            checks["market:fresh"].update(
                state="failed", detail="recovering", instrument_count=1, stale_count=1
            )
            checks["service:finance-collector:ready"].update(state="failed", detail="HTTP 503")
            self.collector["state"] = "recovering"
            self.collector["checks"][1]["ok"] = False
            trial.closed_market(checks, self.service, self.f.conf, self.fetch)
            return checks

        self.assertEqual(probing(moment - timedelta(seconds=1))["market:fresh"]["state"], "failed")
        self.assertEqual(probing(moment + timedelta(minutes=3))["market:fresh"]["state"], "failed")
        self.assertTrue(probing(moment)["market:fresh"]["scheduled_restart"])

        def scheduled(i, row):
            at = datetime.fromisoformat(row["timestamp"])
            if at == moment:
                row["checks"] = probing(moment)
            if at == moment + timedelta(minutes=1):
                row["checks"]["market:fresh"].update(bar_pause=True)

        self.f.samples(scheduled)
        value = self.f.build()
        self.assertEqual(value["samples"]["scheduled_recoveries"], 1)
        self.assertEqual(value["result"], "passed", value["failed"] + value["insufficient"])
        self.f.samples(
            lambda i, row: (
                row.update(checks=probing(moment))
                if row["timestamp"] == watch.iso(moment)
                else None
            )
        )
        self.assertIn("collector_restart", self.f.build()["failed"])
        self.collector["checks"][1]["ok"] = True
        self.collector["state"] = "degraded"
        for minutes in (0, 1, 2, 5):
            at = self.at.replace(hour=14, minute=30 + minutes)
            checks = self.f.sample(at)["checks"]
            checks["market:fresh"].update(
                state="failed", detail="degraded", instrument_count=1, stale_count=1
            )
            checks["service:finance-collector:ready"].update(state="failed", detail="HTTP 503")
            trial.closed_market(checks, self.service, self.f.conf, self.fetch)
            self.assertEqual(
                checks["market:fresh"]["state"], "skipped" if minutes < 2 else "failed"
            )

    def test_read_contention_only_retries_alerts_within_original_timeout(self):
        calls = []

        def busy(url, timeout, local):
            calls.append(timeout)
            if len(calls) == 2:
                return 503, None
            if len(calls) > 2:
                self.assertLess(timeout, calls[1])
                return 200, self.coverage
            return self.fetch(url, timeout, local)

        results = trial.radar_checks(self.service, self.f.conf, self.at, self.last, busy)
        self.assertEqual(results["theta"]["state"], "ok")
        self.assertEqual(len(calls), 3)
        with self.assertRaises(ValueError):
            trial.radar_checks(
                self.service, self.f.conf, self.at, self.last, lambda *a, **k: (503, None)
            )

    def test_readonly_snapshot_does_not_block_active_decision(self):
        with trial.readers(self.f.data, history=True) as (_, decisions):
            original = decisions.execute("SELECT state FROM trial_heartbeat").fetchone()[0]
            with closing(sqlite3.connect(self.f.decisions, timeout=0)) as updater, updater:
                updater.execute("UPDATE trial_heartbeat SET state='stopped'")
            self.assertEqual(
                decisions.execute("SELECT state FROM trial_heartbeat").fetchone()[0], original
            )
            with self.assertRaises(sqlite3.OperationalError):
                decisions.execute("DELETE FROM trial_heartbeat")

    def test_nightly_probe_grace_in_verifying_only_after_a_confirmed_disconnect(self):
        f = self.f
        self.radar.update(regular=False, minute=1290, generated_at=END.isoformat())
        now = analysis.epoch_ns(END)
        f.change(
            f.orders,
            "UPDATE trial_heartbeat SET state='verifying',verified_ns=?",
            (now - 440 * trial.NS,),
        )
        with patch.object(trial.time, "time_ns", return_value=now):

            def account():
                return trial.observe(f.root, f.conf, self.service, END, self.fetch)[
                    "paper:account"
                ]["state"]

            self.assertEqual(account(), "failed")
            self.attempt(END - timedelta(seconds=130), "probe_offline")
            self.assertEqual(account(), "ok")
            self.attempt(END - timedelta(seconds=181), "probe_offline")
            self.assertEqual(account(), "failed")

    def test_storage_probe_reads_the_backup_file_and_both_overrides_without_exporting_a_target(
        self,
    ):
        config = self.root / "config"
        config.mkdir()
        self.assertEqual(trial.storage_check(self.root)["state"], "ok")
        self.f.samples()
        for filename in ("backup.conf", "runtime.env"):
            config_file = config / filename
            config_file.write_text("FERTILE_BACKUP_REMOTE=" + SECRET + "\n")
            result = trial.storage_check(self.root)
            self.assertEqual(result["state"], "failed")
            self.assertNotIn(SECRET, json.dumps(result))
            self.assertIn("storage", self.f.build()["failed"])
            self.assertEqual(config_file.read_text(), "FERTILE_BACKUP_REMOTE=" + SECRET + "\n")
            config_file.write_text("")
        out = StringIO()
        with (
            patch.dict(os.environ, FERTILE_BACKUP_REMOTE=SECRET, FERTILE_ROOT=str(self.root)),
            patch.object(sys, "argv", ["paper-report", "--check-storage", "--format", "json"]),
            patch.object(sys, "stdout", out),
        ):
            self.assertEqual(report.main(), 1)
        self.assertEqual(json.loads(out.getvalue()), {"storage": "failed"})

    def test_sunday_hourly_backfill_is_bounded_and_needs_a_connected_collector(self):
        f = self.f
        when = datetime(2024, 11, 24, 23, 45, tzinfo=timezone.utc)
        self.collector["state"] = "recovering"
        self.collector["checks"][1]["ok"] = False
        self.collector["instruments"][0]["age_seconds"] = 47 * 3600

        def step(i):
            checks = f.sample(when + timedelta(minutes=i))["checks"]
            checks["market:fresh"].update(
                state="failed", detail="recovering", instrument_count=1, stale_count=1
            )
            checks["service:finance-collector:ready"].update(state="failed", detail="HTTP 503")
            trial.closed_market(checks, self.service, f.conf, self.fetch)
            return checks["market:fresh"]

        self.assertEqual(step(10)["state"], "failed")
        for i in range(14):
            current = step(i)
            self.assertEqual(current["state"], "skipped")
            self.assertEqual(current["restart_budget"], trial.IDLE_GRACE + 47 * 20)
        self.collector["checks"][0]["ok"] = False
        self.assertEqual(step(14)["state"], "failed")
        self.collector["checks"][0]["ok"] = True
        self.assertEqual(step(15)["state"], "failed")
        for i in range(19):
            self.assertEqual(step(i)["state"], "skipped")
        self.assertEqual(step(19)["state"], "failed")
        self.assertLessEqual(trial._backfill_budget([{"age_seconds": 1000 * 3600}]), 5400)
        self.assertEqual(trial._backfill_budget([{"age_seconds": 86400}] * 4), trial.IDLE_GRACE)

    def test_several_minutes_of_connected_weekend_backfill_require_a_recovery_sample(self):
        f = Fixture(self.root / "week", days=7)
        moment = datetime(2024, 11, 24, 23, 45, tzinfo=timezone.utc)

        def operation(i, row):
            at = datetime.fromisoformat(row["timestamp"])
            elapsed = (at - moment).total_seconds()
            if 0 <= elapsed < 780:
                for key in ("market:fresh", "service:finance-collector:ready"):
                    row["checks"][key].update(
                        state="skipped",
                        source="ib-realtime",
                        scheduled_restart=True,
                        restart_budget=1120,
                        source_connected=elapsed >= 120,
                    )
            elif elapsed == 780:
                row["checks"]["market:fresh"].update(bar_pause=True)

        f.samples(operation)
        value = f.build()
        self.assertEqual(value["result"], "passed", value["failed"] + value["insufficient"])
        self.assertEqual(value["samples"]["longest_restart_seconds"], 780)

        def fault(i, row):
            operation(i, row)
            if datetime.fromisoformat(row["timestamp"]) == moment + timedelta(minutes=12):
                row["checks"]["market:fresh"]["source_connected"] = False

        f.samples(fault)
        self.assertIn("collector_restart", f.build()["failed"])

    def test_halt_categories_are_safe_and_inventory_changes_fail(self):
        f = self.f
        f.samples()
        for value in (
            "order_rejected",
            "quote_permission",
            "price_deviation",
            "inactive_decision",
            "order_unconfirmed",
            SECRET,
        ):
            self.attempt(END, value)
        f.change(f.orders, "UPDATE trial_heartbeat SET state='halted'")
        f.change(f.orders, "UPDATE executions SET con_id=77 WHERE replay_offset=2")
        result = f.build()
        self.assertIn("holding_changed", result["failed"])
        self.assertIn("execution_halted", result["failed"])
        self.assertEqual(
            result["paper"]["halts"],
            dict(rejected=1, permissions=1, risk=1, signal=1, uncertain=1, other=1),
        )
        current, _ = trial.ledger_checks(f.data, f.conf, analysis.epoch_ns(END))
        self.assertEqual(current["executor"]["detail"], "Paper halted: other")
        self.assertNotIn(SECRET, json.dumps([result, current]))
        self.assertNotIn(SECRET, " ".join(report.html_report(result)))
        self.assertIn("券商拒单", " ".join(report.text_report(result)))


if __name__ == "__main__":
    unittest.main()
