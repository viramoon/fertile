"""Only synthetic event codes, temporary keys and a local test remote."""

import ast
from contextlib import redirect_stdout
from dataclasses import replace
import fcntl
import io
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

REPO = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO / "scripts"))

import diagnostic_archive as archive
import diagnostic_events as events
import diagnostics as logs
from backup_crypt import AgeCipher, BackupRemote, CryptError

RCLONE = shutil.which(os.environ.get("FERTILE_TEST_RCLONE", "rclone"))
AGE = shutil.which(os.environ.get("FERTILE_TEST_AGE", "age"))
KEYGEN = shutil.which(os.environ.get("FERTILE_TEST_AGE_KEYGEN", "age-keygen"))
HOUR = events.HOUR
AT = 500_000 * HOUR + 10000
NOW = AT + 2 * HOUR
TRIAL = "0123456789abcdef" * 2
RECORD = dict(
    v=1,
    at_ms=AT,
    mode="debug",
    phase="decision",
    code="target",
    trace=TRIAL,
    count=1,
    elapsed_us=5,
)


class Runtime(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory(dir="/tmp")
        self.addCleanup(temp.cleanup)
        self.base = Path(temp.name)
        self.root = self.base / "root"
        (self.root / "data").mkdir(parents=True)
        self.conf = events.load(self.root, {"FERTILE_RUN_MODE": "debug"})
        self.directory = events.secure_dir(self.conf.directory, create=True)
        self.path = self.directory / "finance-500000.jsonl"

    def put(self, path, data):
        path.write_bytes(data)
        path.chmod(0o600)
        return path

    def add(self, *rows):
        return self.put(self.path, b"".join(map(events.encoded, rows)))


class Events(Runtime):
    def test_gateway_errors_keep_later_records_without_confirming_execution(self):
        errors = ("gateway_backlog", "invalid_gateway_message")
        self.add(
            dict(RECORD, phase="indicator", code="warmup"),
            *(dict(RECORD, phase="execution", code=code) for code in errors),
            RECORD,
        )
        summary = logs.report(self.conf, 1, TRIAL, NOW)
        self.assertEqual((summary["invalid_segments"], summary["records"]), (0, 4))
        for code in errors:
            self.assertEqual(summary["counts"]["execution:" + code], 1)
        self.assertEqual(summary["events"][-1], RECORD)
        self.assertFalse(events.finance_evidence(self.conf, NOW, decision_start=AT)["complete"])

    def test_mixed_minute_records_require_publication_and_keep_later_evidence(self):
        wait = dict(RECORD, phase="feed", code="paper_reference_wait")
        published = dict(RECORD, phase="feed", code="published")
        tail = [
            dict(RECORD, phase="indicator", code="warmup"),
            dict(RECORD, code="no_target"),
            dict(RECORD, phase="execution", code="no_target"),
        ]
        self.add(wait, *tail)
        self.assertFalse(
            events.finance_evidence(self.conf, NOW, decision_start=AT, minute=True)["complete"]
        )
        self.add(published, wait, published, *tail)
        summary = logs.report(self.conf, 1, TRIAL, NOW)
        self.assertEqual((summary["invalid_segments"], summary["records"]), (0, 6))
        self.assertEqual(summary["counts"]["feed:published"], 2)
        self.assertEqual(summary["counts"]["feed:paper_reference_wait"], 1)
        self.assertEqual(summary["events"][-1], tail[-1])
        self.assertTrue(
            events.finance_evidence(self.conf, NOW, decision_start=AT, minute=True)["complete"]
        )

    def test_only_execution_checks_complete_a_minute_trace(self):
        prefix = [
            dict(RECORD, phase="feed", code="published"),
            dict(RECORD, phase="indicator", code="warmup"),
            dict(RECORD, code="no_target"),
        ]
        for phase, code, complete in (
            ("execution", "verified", False),
            ("execution", "probe_offline", False),
            ("execution", "open_orders", False),
            ("execution", "execution_unavailable", False),
            ("execution", "filter_blocked", True),
            ("execution", "no_target", True),
            ("execution", "no_change", True),
            ("execution", "submitted", True),
            ("risk", "checked", True),
            ("risk", "closed_skip", True),
        ):
            with self.subTest(code=code):
                self.add(*prefix, dict(RECORD, phase=phase, code=code))
                evidence = events.finance_evidence(self.conf, NOW, minute=True, decision_start=AT)
                self.assertEqual(evidence["complete"], complete)
                self.assertEqual(evidence["paper_recorded"], complete)
                summary = logs.report(self.conf, 1, TRIAL, NOW)
                self.assertEqual(summary["counts"][phase + ":" + code], 1)

    def test_finance_tail_keeps_aligned_account_and_skips_partial_record(self):
        # Fixed-size JSON lines put the only account event exactly on the boundary.
        def line(row):
            return events.encoded(row).rstrip(b"\n").ljust(255) + b"\n"

        filler = line(RECORD)
        account = line(dict(RECORD, phase="account", code="checked"))
        tail = account + filler * 2047
        self.assertEqual(len(tail), 512 * 1024)
        for data, expected in (
            (tail, True),
            (filler + tail, True),
            (filler + tail + events.encoded(RECORD), False),
        ):
            self.put(self.path, data)
            result = events.finance_evidence(self.conf, NOW, account_start=AT)
            self.assertEqual(result["account_recorded"], expected)
            self.assertEqual(result["complete"], expected)

        # A complete invalid row at the boundary cannot be quietly dropped.
        bad = line(dict(RECORD, code="unknown-code"))
        self.put(self.path, filler + bad + account + filler * 2046)
        with self.assertRaisesRegex(events.EvidenceError, "invalid_record"):
            events.finance_evidence(self.conf, NOW, account_start=AT)

    def test_gateway_failures_preserve_later_records_without_confirming_execution(self):
        self.add(
            dict(RECORD, phase="execution", code="gateway_backlog"),
            dict(RECORD, phase="execution", code="invalid_gateway_message"),
            dict(RECORD, phase="indicator", code="warmup"),
            RECORD,
        )
        summary = logs.report(self.conf, 1, TRIAL, NOW)
        self.assertEqual((summary["invalid_segments"], summary["records"]), (0, 4))
        self.assertEqual(summary["counts"]["execution:gateway_backlog"], 1)
        self.assertEqual(summary["counts"]["execution:invalid_gateway_message"], 1)
        self.assertEqual(summary["events"][-1], RECORD)
        evidence = events.finance_evidence(self.conf, NOW, decision_start=AT)
        self.assertFalse(evidence["paper_recorded"])

    def test_paper_evidence_crosses_hours_only_with_matching_trace(self):
        self.add(dict(RECORD, phase="indicator", code="warmup"), RECORD)
        path = self.directory / "finance-500001.jsonl"
        for trace, expected in (("0" * 32, False), (TRIAL, True)):
            row = dict(RECORD, at_ms=AT + HOUR, phase="execution", code="checked", trace=trace)
            self.put(path, events.encoded(row))
            result = events.finance_evidence(self.conf, NOW, decision_start=AT)
            self.assertEqual(result["paper_recorded"], expected)
            self.assertEqual(result["complete"], expected)

    def test_check_verifies_local_archive_and_lock_without_taking_it(self):
        directory = events.secure_dir(self.directory / "archive", create=True)
        directory.chmod(0o755)
        with self.assertRaisesRegex(events.EvidenceError, "unsafe_directory"):
            logs.check(self.conf)
        directory.chmod(0o700)
        lock = self.put(directory / "sync.lock", b"")
        lock.chmod(0o644)
        with self.assertRaisesRegex(events.EvidenceError, "unsafe_file"):
            logs.check(self.conf)
        self.put(lock, b"x")
        with self.assertRaisesRegex(events.EvidenceError, "unsafe_file"):
            logs.check(self.conf)
        with self.put(lock, b"").open("r+b") as active:
            fcntl.flock(active, fcntl.LOCK_EX)
            self.assertFalse(logs.check(self.conf)["encrypted_remote"])
            with self.assertRaisesRegex(events.EvidenceError, "worker_active"):
                logs.cycle(self.conf)

    def test_schema_matches_pinned_worker_without_loading_any_broker_module(self):
        path = REPO / "finance/python/fertile_finance/runtime/diagnostics.py"
        if not path.exists():
            self.skipTest("requires the finance submodule")
        tree = ast.parse(path.read_text())
        values = {
            node.targets[0].id: node.value.args[0].func.value.value.split()
            for node in tree.body
            if isinstance(node, ast.Assign)
            and isinstance(node.targets[0], ast.Name)
            and node.targets[0].id in ("PHASES", "CODES", "SOURCES")
        }
        for key in ("PHASES", "CODES", "SOURCES"):
            self.assertEqual(set(values[key]), getattr(events, key))

    def test_schema_rejects_unknown_keys_values_repeated_names_clock_errors_and_numeric_misuse(
        self,
    ):
        self.assertEqual(
            list(events.records(io.BytesIO(events.encoded(RECORD)), "finance", 500000)),
            [RECORD],
        )
        wrong = [
            events.encoded(dict(RECORD, **changes))
            for changes in (
                dict(extra="discard"),
                dict(phase="raw"),
                dict(code="unknown-id"),
                dict(trace="not-an-id"),
                dict(count=True),
                dict(count=1.2),
                dict(source="account-alias"),
                dict(v=True),
                dict(mode="observation"),
                dict(at_ms=AT + HOUR),
                dict(phase=[]),
                dict(trace=None),
            )
        ]
        wrong.extend(
            [
                b"{",
                b"x" * 1025 + b"\n",
                b'{"v":1,' + events.encoded(RECORD)[1:],
                b"\xff\n",
            ]
        )
        for line in wrong:
            with (
                self.subTest(length=len(line)),
                self.assertRaises(events.EvidenceError),
            ):
                list(events.records(io.BytesIO(line), "finance", 500000))

    def test_normal_is_quiet_debug_reports_time_and_observation_drops_context(self):
        checks = {
            "unknown:probe": {"state": "failed", "detail": "private"},
            "healthwatch:runtime": {"state": "ok", "private": "private"},
            "paper:scanners": {"state": "failed", "detail": "private"},
            "market:fresh": {"state": "ok", "label": "private"},
        }
        normal = replace(self.conf, mode="normal")
        events.record_checks(normal, checks, AT, 500)
        self.assertIsNone(logs.health(normal, NOW))
        self.assertEqual(list(self.directory.iterdir()), [])
        for index, conf in enumerate(
            (
                replace(normal, remote="test:"),
                self.conf,
                replace(normal, mode="observation"),
            )
        ):
            events.record_checks(conf, checks, AT + index * HOUR, 500)
            target = self.directory / f"system-{500000 + index}.jsonl"
            self.assertEqual(target.stat().st_mode & 0o777, 0o600)
            self.assertNotIn("private", target.read_text())
            self.assertEqual(len(target.read_text().splitlines()), 2 if index == 0 else 3)
            self.assertEqual("elapsed_us" in target.read_text(), index == 1)
        summary = logs.report(self.conf, 30, None, NOW)
        self.assertEqual(summary["failed_probes"], {"paper:scanners": 3})
        self.assertEqual(summary["invalid_segments"], 0)

    def test_trace_reports_only_valid_matching_rows_and_flags_incomplete_evidence(self):
        self.add(
            RECORD,
            dict(RECORD, trace="0" * 32),
            dict(RECORD, phase="risk", code="order_limit", at_ms=AT + 300),
        )
        self.put(self.directory / "finance-500001.jsonl", b"private")
        result = logs.report(self.conf, 30, TRIAL, NOW)
        self.assertEqual(result["counts"], {"decision:target": 1, "risk:order_limit": 1})
        self.assertEqual(result["records"], 2)
        self.assertEqual(result["invalid_segments"], 1)
        self.assertNotIn("private", json.dumps(result))
        self.assertRaises(events.EvidenceError, logs.report, self.conf, 3, "bad", NOW)

    def test_local_retention_ignores_unrelated_files_and_never_follows_links(self):
        marker = self.put(self.directory / "raw.log", b"private")
        self.add(RECORD)
        alias = self.directory / "finance-500001.jsonl"
        alias.symlink_to(marker)
        result = logs.cycle(replace(self.conf, retention=1), NOW + 24 * HOUR)
        self.assertEqual(result["errors"], 1)
        self.assertFalse(self.path.exists())
        self.assertTrue(alias.is_symlink())
        self.assertEqual(marker.read_bytes(), b"private")

    def test_stale_heartbeat_disabled_switch_and_lock(self):
        result = logs.cycle(self.conf, NOW)
        self.assertEqual(result["errors"], 0)
        self.assertTrue(logs.health(self.conf, NOW))
        self.assertFalse(logs.health(self.conf, NOW + logs.HEARTBEAT))
        self.assertFalse(logs.health(replace(self.conf, remote="test:"), NOW))
        self.assertRaises(events.EvidenceError, logs.cycle, replace(self.conf, mode="normal"), NOW)
        with (self.directory / "archive/sync.lock").open() as handle:
            fcntl.flock(handle, fcntl.LOCK_EX)
            with self.assertRaisesRegex(events.EvidenceError, "worker_active"):
                logs.cycle(self.conf, NOW)

    def test_rejects_invalid_modes_and_bounds(self):
        for settings in (
            {"FERTILE_RUN_MODE": "all"},
            {"FERTILE_LOG_RETENTION_DAYS": "0"},
            {"FERTILE_ENABLE_ACCOUNTS": "yes"},
            {"FERTILE_LOG_RETENTION_DAYS": "366"},
        ):
            self.assertRaises(events.EvidenceError, events.load, self.root, settings)


@unittest.skipUnless(RCLONE and AGE and KEYGEN, "requires rclone, age and age-keygen")
class Encrypted(Runtime):
    def key(self, name):
        path = self.base / name
        command = [KEYGEN, "-o", path]
        result = subprocess.run([KEYGEN, "-h"], capture_output=True)
        if b"-pq" in result.stdout + result.stderr:
            command.insert(1, "-pq=false")
        subprocess.run(command, capture_output=True, check=True)
        path.chmod(0o600)
        recipient = subprocess.check_output([KEYGEN, "-y", path], text=True).strip()
        return path, recipient

    def setUp(self):
        super().setUp()
        self.secret = self.root / "secrets"
        self.secret.mkdir(mode=0o700)
        self.remote = self.base / "remote"
        self.identity, recipient = self.key("identity")
        self.conf = replace(self.conf, age=AGE, rclone=RCLONE, remote="test:" + str(self.remote))
        self.public = self.put(
            self.secret / "diagnostics.env",
            ("AGE_RECIPIENT=" + recipient + "\n").encode(),
        )
        self.config = self.put(self.secret / "diagnostics-rclone.conf", b"[test]\ntype = local\n")
        self.add(RECORD)

    def files(self):
        return [item for item in self.remote.rglob("*") if item.is_file()]

    def test_restore_an_hour_with_both_fixed_and_role_event_codes(self):
        self.add(
            RECORD,
            dict(RECORD, phase="feed", code="paper_reference_wait"),
            dict(RECORD, phase="feed", code="missing_subscription_boundary"),
            dict(RECORD, phase="feed", code="published"),
        )
        original = self.path.read_bytes()
        self.assertEqual(logs.cycle(self.conf, NOW)["published"], 1)
        (receipt,) = logs.receipts(self.conf)
        restored = self.base / "mixed.jsonl"
        result = archive.restore(self.conf, receipt["object"], self.identity, restored)
        self.assertEqual(result["events"], 4)
        self.assertEqual(restored.read_bytes(), original)
        self.assertEqual(self.path.read_bytes(), original)
        self.assertEqual(list(logs.receipts(self.conf)), [receipt])

    def test_check_active_hour_retained_ciphertext_only_idempotence_and_verified_restore(
        self,
    ):
        self.assertTrue(logs.check(self.conf)["encrypted_remote"])
        self.assertFalse(self.remote.exists())
        self.put(self.directory / "raw.log", b"never uploaded")
        self.assertEqual(logs.cycle(self.conf, AT)["published"], 0)
        self.assertFalse(self.remote.exists())
        result = logs.cycle(self.conf, NOW)
        self.assertEqual(result["published"], 1, result)
        self.assertEqual(result["last_verified_ms"], NOW)
        self.assertEqual(result["pending"], 0)
        (cipher,) = self.files()
        self.assertTrue(cipher.read_bytes().startswith(archive.AGE_HEADER))
        self.assertNotIn(TRIAL.encode(), cipher.read_bytes())
        self.assertEqual(cipher.name, archive.sha(cipher))
        self.assertEqual(logs.cycle(self.conf, NOW + 5000)["published"], 0)
        self.assertEqual(self.files(), [cipher])
        (receipt,) = logs.receipts(self.conf)
        key = receipt["object"]
        restored = self.base / "restored.jsonl"
        self.assertEqual(archive.restore(self.conf, key, self.identity, restored)["events"], 1)
        self.assertEqual(restored.read_bytes(), self.path.read_bytes())
        self.assertEqual(restored.stat().st_mode & 0o777, 0o600)
        self.assertRaises(
            events.EvidenceError,
            archive.restore,
            self.conf,
            key,
            self.identity,
            restored,
        )
        self.assertRaises(
            events.EvidenceError,
            archive.restore,
            self.conf,
            "../" + key,
            self.identity,
            self.base / "bad",
        )
        old = logs.cycle(replace(self.conf, retention=1), NOW + 24 * HOUR)
        self.assertEqual(old["expired"], 1)
        self.assertFalse(self.path.exists())
        self.assertEqual(list(logs.receipts(self.conf)), [receipt])

    def test_ambiguous_upload_recovers_from_pending_digest_without_second_copy(self):
        original = BackupRemote.upload

        def upload(*args):
            original(*args)
            raise OSError("never display this message")

        with patch.object(BackupRemote, "upload", upload):
            status = logs.cycle(self.conf, NOW)
        self.assertEqual(status["errors"], 1)
        self.assertEqual(status["pending"], 1)
        self.assertNotIn("never display", str(status))
        self.assertFalse(list(logs.receipts(self.conf)))
        self.assertFalse(logs.health(self.conf, NOW))
        with patch.object(BackupRemote, "upload", side_effect=AssertionError):
            self.assertEqual(logs.cycle(self.conf, NOW + 100)["published"], 1)
        self.assertEqual(len(self.files()), 1)
        self.assertTrue(logs.health(self.conf, NOW + 100))

    def test_invalid_changes_unsafe_inputs_or_missing_recipient_never_leak_or_fallback(
        self,
    ):
        self.public.chmod(0o644)
        self.assertEqual(logs.cycle(self.conf, NOW)["errors"], 1)
        self.public.chmod(0o600)
        self.add(dict(RECORD, private="blocked"))
        self.assertEqual(logs.cycle(self.conf, NOW)["code"], "invalid_record")
        self.add(RECORD)
        with patch.object(AgeCipher, "encrypt", side_effect=CryptError("encryption", "failed")):
            self.assertEqual(logs.cycle(self.conf, NOW)["code"], "encryption")
        os.link(self.path, self.base / "link")
        self.assertEqual(logs.cycle(self.conf, NOW)["errors"], 1)
        self.assertEqual(self.files(), [])
        self.assertEqual(logs.cycle(replace(self.conf, remote="other:/local"), NOW)["errors"], 1)
        self.assertEqual(
            logs.cycle(replace(self.conf, remote="test:" + str(self.base / "alternate")), NOW)[
                "code"
            ],
            "destination_changed",
        )

    def test_wrong_key_tampering_and_failed_retention_never_replace_saved_data(self):
        self.assertEqual(logs.cycle(self.conf, NOW)["published"], 1)
        key = next(logs.receipts(self.conf))["object"]
        target = self.base / "bad"
        other, _ = self.key("other")
        self.assertRaises(CryptError, archive.restore, self.conf, key, other, target)
        self.assertFalse(target.exists())
        self.assertRaises(
            events.EvidenceError, archive.restore, self.conf, key, self.public, target
        )
        (cipher,) = self.files()
        damaged = cipher.read_bytes()[:-1] + bytes([cipher.read_bytes()[-1] ^ 1])
        cipher.write_bytes(damaged)
        self.assertRaises(
            events.EvidenceError, archive.restore, self.conf, key, self.identity, target
        )
        self.assertFalse(target.exists())
        status = logs.cycle(replace(self.conf, retention=1), NOW + 24 * HOUR)
        self.assertEqual(status["errors"], 1)
        self.assertTrue(self.path.exists())
        self.assertEqual(cipher.read_bytes(), damaged)

    def test_cipher_scope_rejects_redirect_and_does_not_retire_unsent_after_disabling(
        self,
    ):
        with patch.object(BackupRemote, "upload", side_effect=OSError):
            self.assertEqual(logs.cycle(self.conf, NOW)["pending"], 1)
        config = replace(self.conf, remote="", retention=1)
        self.assertEqual(logs.cycle(config, NOW + 48 * HOUR)["pending"], 1)
        self.assertTrue(self.path.exists())
        self.assertEqual(logs.cycle(self.conf, NOW + 48 * HOUR)["published"], 1)
        self.add(RECORD, dict(RECORD, at_ms=AT + 1))
        self.assertEqual(logs.cycle(self.conf, NOW + 48 * HOUR + 1)["published"], 1)
        self.assertEqual(len(self.files()), 2)

    def test_missing_source_does_not_hide_failed_upload_or_destroy_last_receipt(self):
        self.assertEqual(logs.cycle(self.conf, NOW)["published"], 1)
        verified = list(logs.receipts(self.conf))
        self.add(RECORD, dict(RECORD, at_ms=AT + 2))
        with patch.object(BackupRemote, "upload", side_effect=OSError):
            self.assertEqual(logs.cycle(self.conf, NOW + 1000)["pending"], 1)
        self.assertEqual(list(logs.receipts(self.conf)), verified)
        self.path.unlink()
        for offset in (2000, 60000):
            status = logs.cycle(self.conf, NOW + offset)
            self.assertEqual(
                (status["pending"], status["errors"], status["code"]),
                (1, 1, "source_missing"),
            )
            self.assertFalse(logs.health(self.conf, NOW + offset))
        self.assertEqual(list(logs.receipts(self.conf)), verified)
        self.add(RECORD, dict(RECORD, at_ms=AT + 2))
        result = logs.cycle(self.conf, NOW + 65000)
        self.assertEqual((result["pending"], result["published"]), (0, 1))
        self.assertEqual(next(logs.receipts(self.conf))["events"], 2)

    def test_recover_lost_reply_after_source_disappears(self):
        original = BackupRemote.upload

        def ambiguous(*args):
            original(*args)
            raise OSError

        with patch.object(BackupRemote, "upload", ambiguous):
            self.assertEqual(logs.cycle(self.conf, NOW)["pending"], 1)
        self.path.unlink()
        with patch.object(BackupRemote, "upload", side_effect=AssertionError):
            result = logs.cycle(self.conf, NOW + 1)
        self.assertEqual((result["pending"], result["published"]), (0, 1))
        self.assertEqual(next(logs.receipts(self.conf))["events"], 1)
        self.assertTrue(logs.health(self.conf, NOW + 1))

    def test_periodic_audit_detects_missing_ciphertext_before_expiry(self):
        self.assertEqual(logs.cycle(self.conf, NOW)["published"], 1)
        (cipher,) = self.files()
        content = cipher.read_bytes()
        cipher.unlink()
        for instant in (NOW + HOUR, NOW + HOUR + 100):
            self.assertEqual(logs.cycle(self.conf, instant)["errors"], 1)
            self.assertFalse(logs.health(self.conf, instant))
            self.assertTrue(self.path.exists())
        cipher.write_bytes(content)
        result = logs.cycle(self.conf, NOW + HOUR + 200)
        self.assertEqual((result["errors"], result["last_verified_ms"]), (0, NOW + HOUR + 200))

    def test_failed_recheck_stays_visible_when_newer_hours_arrive(self):
        for i in range(3):
            self.put(
                self.directory / f"finance-{500000 + i}.jsonl",
                events.encoded(dict(RECORD, at_ms=AT + i * HOUR)),
            )
        now = NOW + 2 * HOUR
        self.assertEqual(logs.cycle(self.conf, now)["published"], 3)
        late = next(f for f in self.files() if f.parent.name == "500002")
        data = late.read_bytes()
        late.unlink()
        self.assertEqual(logs.cycle(self.conf, now + HOUR)["errors"], 1)
        self.put(
            self.directory / "finance-500003.jsonl",
            events.encoded(dict(RECORD, at_ms=AT + 3 * HOUR)),
        )
        second = logs.cycle(self.conf, now + HOUR + 1000)
        self.assertEqual((second["published"], second["errors"]), (1, 1))
        self.assertFalse(logs.health(self.conf, now + HOUR + 1000))
        self.assertEqual(
            logs.cycle(replace(self.conf, mode="observation"), now + HOUR + 2000)["errors"],
            1,
        )
        late.write_bytes(data)
        self.assertEqual(logs.cycle(self.conf, now + HOUR + 3000)["errors"], 0)

    def test_remote_only_heartbeat_emits_without_healthwatch(self):
        conf = replace(self.conf, mode="normal")
        for instant in [AT, AT + 10000, AT + 300000]:
            self.assertEqual(logs.cycle(conf, instant, heartbeat=True)["errors"], 0)
        with events.secure_open(self.directory / "system-500000.jsonl") as stream:
            entries = list(events.records(stream, "system", 500000))
        self.assertEqual([r["probe"] for r in entries], ["diagnostics:heartbeat"] * 2)
        self.assertEqual(logs.cycle(conf, NOW, heartbeat=True)["published"], 2)
        self.assertTrue(logs.health(conf, NOW))

    def test_cli_redacts_transport_errors(self):
        with (
            patch.object(logs, "load", return_value=self.conf),
            patch.object(logs, "transport", side_effect=OSError("must not leak")),
            redirect_stdout(io.StringIO()) as stream,
        ):
            code = logs.main(["check"])
        self.assertEqual(code, 2)
        self.assertNotIn("must not leak", stream.getvalue())


if __name__ == "__main__":
    unittest.main()
