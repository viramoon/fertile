"""Local research service boundaries. All examples use isolated synthetic state."""

from contextlib import closing
import json
import os
from pathlib import Path
import shutil
import sqlite3
import subprocess
import sys
import tempfile
import time
import unittest
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "scripts"))
import research
import research_bridge
import research_cycle as cycle
import research_recovery as recovery
import research_service as service
from research_service_config import Blocked, ROLES, initialize, load, locked, record, save
from research_signals import observe
from release_identity import digest, fingerprint, tree_digest


class Boundary(unittest.TestCase):
    def setUp(self):
        previous = os.umask(0o077)
        self.addCleanup(os.umask, previous)
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.base = Path(temp.name).resolve()
        self.ids = ["syntheticInput", "syntheticOutput"]
        self.key = "a" * 64
        self.binary = self.base / "rclone"
        self.binary.write_text("#!/bin/sh\nexit 27\n")
        self.binary.chmod(0o700)
        self.release = self.base / "release"
        for item in ("bin", "runtime/venv/bin", "finance/python"):
            (self.release / item).mkdir(parents=True)
        module = self.release / "finance/python/fertile_finance/runtime/research/distributed.py"
        module.parent.mkdir(parents=True)
        module.touch()
        (self.release / "bin/finance-api").write_text("simulation")
        (self.release / "runtime/venv/bin/python").symlink_to(sys.executable)
        (self.release / "fertile/scripts").mkdir(parents=True)
        for path in (ROOT / "scripts").glob("research*.py"):
            shutil.copyfile(path, self.release / "fertile/scripts" / path.name)
        manifest = {
            "format": 2,
            "python_binary_sha256": digest(Path(sys.executable)),
            "sha256": {
                name: tree_digest(self.release / name) for name in ("finance", "bin", "fertile")
            },
        }
        save(self.release / "manifest.json", {**manifest, "release_id": fingerprint(manifest)})
        self.backups = self.mkdir("backups")
        self.anchor = self.mkdir("seals") / "latest"
        env = patch.dict(os.environ, {"PATH": os.defpath}, clear=True)
        env.start()
        self.addCleanup(env.stop)

    def mkdir(self, name):
        path = self.base / name
        path.mkdir(parents=True, exist_ok=True)
        return path

    def config(self, role):
        lines = []
        for name, folder in zip(("research-in", "research-out"), self.ids):
            lines.extend(
                [
                    f"[{name}]",
                    "type=drive",
                    "root_folder_id=" + folder,
                    "scope=" + ("drive" if name in role.writes() else "drive.readonly"),
                    "token="
                    + json.dumps(dict.fromkeys(["access_token", "refresh_token"], "fixture")),
                ]
            )
        role.drive.write_text("\n".join(lines))

    def grant(self, role, key=None, **change):
        key = key or self.key
        path = role.grants / (key + ".json")
        save(
            path,
            {
                "schema": "study-grant.v2",
                "request": key,
                "snapshot": "c" * 64,
                "expires_at": int(time.time()) + 3600,
                "input": self.ids[0],
                "output": self.ids[1],
                "purposes": sorted(ROLES[role.role]),
                "derive_non_display": True,
                "retain_outputs": True,
                "cross_device": True,
                "redistribute": False,
                "cohort": "1" * 64,
                "sole_evaluator": role.role == "evaluator",
                **change,
            },
        )
        return path

    def args(self, role, label, extra=()):
        home = self.base / label
        return service.arguments().parse_args(
            [
                "init",
                "--home",
                str(home),
                "--role",
                role,
                "--rclone",
                str(self.binary),
                "--release",
                str(self.release),
                *extra,
            ]
        )

    def make(self, role="worker", label="node"):
        extra = [] if role == "observer" else ["--signals", str(self.base / label / "signals.json")]
        if role in ("publisher", "evaluator"):
            inbox = self.mkdir(label + "-inbox/research-v2")
            extra.extend(
                ["--registry", str(inbox.parent), "--source", str(self.mkdir(label + "-source"))]
            )
        args = self.args(role, label, extra)
        initialize(args)
        initialize(args)
        node = load(args.home)
        self.config(node)
        self.grant(node)
        return node

    def test_scoped_cli_requires_an_explicit_phase_and_verify_is_not_a_stop(self):
        args = ["--release", str(self.release)]
        for invalid in (
            ["worker", "--phase", "both"],
            ["worker", "--phase", "candidate"],
            ["worker", "--phase", "holdout", "--request", self.key],
            ["worker", "--phase", "candidate", "--request", self.key, "--source", "/private"],
            ["worker", "--phase", "holdout", "--request", "unknown"],
            ["sync", "--verify-existing", "--verify"],
            ["sync", "--verify-existing", "--request", self.key],
            ["sync", "--verify", "--stops-only"],
            ["sync", "--observe-only", "--stops-only"],
        ):
            with self.assertRaises(ValueError):
                research.command(args + invalid)
        argv, env = research.command(
            [*args, "sync", "--request", self.key, "--verify-existing", "--verify"]
        )
        self.assertNotIn("FERTILE_DATA_ROOT", env)
        self.assertIn("--verify-existing", argv)

    def test_legacy_engine_negotiation_must_fail_before_transport(self):
        role = self.make()

        class Legacy:
            @staticmethod
            def parser():
                class Parser:
                    def parse_args(self, _):
                        raise SystemExit(2)

                return Parser()

        with (
            patch.object(research_bridge, "research", return_value=Legacy),
            patch.object(research_bridge.subprocess, "check_output") as call,
        ):
            with self.assertRaisesRegex(Blocked, "incompatible_runtime"):
                research_bridge.check_runtime(role)
            call.assert_not_called()

    def test_empty_configuration_does_not_start_and_fails_closed(self):
        role = self.make()
        self.assertEqual(service.report(role)["status"], "disabled")
        self.assertEqual(cycle.cycle(role), {"status": "disabled"})
        self.assertEqual(role.transport(), self.ids)
        self.assertEqual(role.approvals(), [self.key])
        (role.root / ".role-volume").unlink()
        with self.assertRaises(FileNotFoundError):
            role.locations()
        self.binary.write_text("changed")
        with self.assertRaisesRegex(Blocked, "installation_changed"):
            load(role.home)

    def test_separate_inputs_and_roles(self):
        for role, extra in (
            ("worker", ["--offline-host", "--source", str(self.base / "private")]),
            ("worker", ["--offline-host", "--registry", str(self.base / "inbox")]),
            ("observer", ["--offline-host"]),
            ("evaluator", ["--offline-host", "--replica"]),
            ("publisher", ["--offline-host"]),
            ("worker", ["--offline-host", "--observe-only"]),
            ("worker", ["--signals", str(self.base / "alerts"), "--offline-host"]),
        ):
            with self.assertRaisesRegex(Blocked, "role_scope"):
                initialize(self.args(role, "blocked", extra))
        for path in (self.base / "node/state", self.base / "node", self.base):
            with self.assertRaises(Blocked):
                initialize(self.args("worker", "node", ["--offline-host", "--grants", str(path)]))
        node = self.make()
        with self.assertRaisesRegex(Blocked, "state_not_empty"):
            initialize(self.args("worker", "alias", ["--offline-host", "--root", str(node.root)]))

    def test_only_valid_owner_only_grants_on_matching_distinct_roots(self):
        node = self.make()
        for change, why in (
            ({"input": "different"}, "grant_binding"),
            ({"request": "b" * 64}, "grant_binding"),
            ({"sole_evaluator": True}, "grant_scope"),
            ({"purposes": ["research", "holdout"]}, "grant_scope"),
            ({"cross_device": False}, "grant_scope"),
            ({"derive_non_display": 1}, "grant_scope"),
            ({"redistribute": True}, "grant_scope"),
            ({"expires_at": 1}, "grant_expired"),
        ):
            self.grant(node, **change)
            with self.assertRaisesRegex(Blocked, why):
                node.approve(self.key, self.ids)
        file = self.grant(node)
        file.chmod(0o644)
        with self.assertRaisesRegex(Blocked, "permissions"):
            node.approve(self.key, self.ids)
        file.chmod(0o600)
        file.write_text('{"request":0,"request":1}')
        with self.assertRaisesRegex(Blocked, "duplicate"):
            node.approve(self.key, self.ids)
        config = node.drive.read_text()
        for previous, new in (
            ("drive.readonly", "drive"),
            ("research-in", "setup"),
            (self.ids[0], self.ids[1]),
        ):
            node.drive.write_text(config.replace(previous, new))
            with self.assertRaises(Blocked):
                node.transport()

    def test_freshness_veto_and_authority(self):
        role = self.make()
        now = int(time.time())
        feed = {
            "schema": "research-signals.v1",
            "observed": now - 3,
            "user_active": True,
            "fresh": False,
            "protected": True,
            "authorized": False,
            "clock_error": 0,
            "backlog": 0,
            "decision_ms": 2,
            "feed_age_ms": 12,
        }
        save(role.signals, feed)
        supplied = record(observe(role, self.key, self.ids))
        self.assertGreaterEqual(supplied["feed_age_ms"], 3012)
        self.assertTrue(supplied["user_active"] and supplied["protected"])
        self.assertFalse(supplied["fresh"] or supplied["authorized"])
        self.assertEqual(supplied["observed"], now - 3)
        for change in ({"observed": now - 1000}, {"observed": now + 60}, {"cpu_bps": 0}):
            save(role.signals, {**feed, **change})
            with self.assertRaises(Blocked):
                observe(role, self.key, self.ids)

    def test_two_plans_rotate_after_interruption_and_bad_grant(self):
        role = self.make()
        self.grant(role, key="b" * 64)
        self.grant(role, key="c" * 64, purposes=["report"])
        state = {}
        attempts = []

        def try_one(_, key, *args):
            attempts.append(key)
            if len(attempts) == 1:
                raise Blocked("offline")
            return "accepted"

        with patch.object(cycle, "turn", side_effect=try_one):
            with self.assertRaisesRegex(Blocked, "offline"):
                cycle.select(role, self.ids, state, lambda: False)
            self.assertEqual(cycle.select(role, self.ids, state, lambda: False), "accepted")
            self.assertEqual(cycle.select(role, self.ids, state, lambda: False), "waiting")
        self.assertEqual(attempts, [self.key, "b" * 64])
        self.assertEqual(state["denied"], {"grant_scope": 1})

    def test_stops_before_invalid_policy_and_missing_authorization(self):
        role = self.make("publisher")
        (role.registry / "research-v2/requests.sqlite").touch()
        role.policy.unlink()
        (role.grants / (self.key + ".json")).unlink()
        save(
            role.home / "enabled.json",
            {"enabled": True, "exchange": cycle.connection(role, self.ids)},
        )
        calls = []

        def capture(_, op, *args, **kwargs):
            calls.append([op, *args])
            if op == "list":
                return {"items": []}
            return {"stops": "synchronized"}

        with patch.object(cycle, "finance", side_effect=capture):
            state = cycle.cycle(role)
        self.assertEqual(calls[0], ["sync", "--registry", role.registry, "--stops-only"])
        self.assertEqual(state["status"], "blocked")
        self.assertIn("last_controls", state)

    def test_missing_final_receipt_cannot_be_verified(self):
        role = self.make("evaluator")
        (role.root / "sample.json").write_text(
            json.dumps(
                dict(authorized=True, protected=False, user_active=False, fresh=True, clock_error=0)
            )
        )
        with (
            patch.object(cycle, "observe", return_value=role.signals),
            patch.object(cycle, "bridge", return_value={"action": "accept"}),
            patch.object(
                cycle,
                "finance",
                return_value={"outcomes": {"idle": 1}, "waiting": {"candidate": 1}},
            ) as cmd,
            patch.object(cycle, "publication") as verify,
        ):
            status = cycle.turn(
                role, self.key, role.grants / (self.key + ".json"), self.ids, lambda: False
            )
            self.assertEqual(status, "idle")
            self.assertIn("holdout", cmd.call_args.args)
            self.assertIn(role.source, cmd.call_args.args)
            verify.assert_not_called()

    def test_duplicate_cycle_user_units_and_uninstall_preserve_state(self):
        role = self.make()
        with locked(role.home):
            with self.assertRaisesRegex(Blocked, "busy"):
                cycle.cycle(role)
        units = service.unit_files(role)
        self.assertIn("NoNewPrivileges=yes", next(iter(units.values())))
        self.assertIn("OnUnitInactiveSec=", list(units.values())[1])
        fake_home = self.mkdir("user")
        with (
            patch.object(Path, "home", return_value=fake_home),
            patch.object(service, "systemctl") as control,
            patch.object(service, "qualify"),
        ):
            service.enable(role, False)
            self.assertTrue(cycle.connected(role))
            service.stop(role, remove=True)
            self.assertFalse(cycle.connected(role))
            self.assertTrue((role.root / ".role-volume").is_file())
            self.assertTrue((role.home / "profile.json").is_file())
            self.assertFalse(any((fake_home / ".config/systemd/user").iterdir()))
            self.assertIn("enable", [call.args[0] for call in control.call_args_list])

    def test_explicit_stop_during_connect_and_mixed_release(self):
        role = self.make()
        with patch.object(service, "qualify", side_effect=lambda *a, **k: service.stop(role)):
            with self.assertRaisesRegex(Blocked, "stopping"):
                service.enable(role, True)
        self.assertFalse(cycle.connected(role))
        (self.release / "bin/finance-api").write_text("different")
        with self.assertRaisesRegex(Blocked, "release_identity"):
            initialize(self.args("worker", "another", ["--offline-host"]))

    def test_checkpointed_history_backup_restores_only_to_an_empty_role(self):
        role = self.make("evaluator")
        for path, table in (
            (role.root / "charges.sqlite", "reveals"),
            (role.registry / "research-v2/requests.sqlite", "controls"),
        ):
            with closing(sqlite3.connect(path)) as db, db:
                db.execute(f"CREATE TABLE {table}(id TEXT)")
                db.execute(f"INSERT INTO {table} VALUES('synthetic')")
        (role.root / "observations").write_text("synthetic")
        (role.root / "part-ignored.bin").write_bytes(b"excluded")
        first = self.backups / "first"
        recovery.archive(role, "backup", first, self.anchor)
        second = self.backups / "second"
        recovery.archive(role, "backup", second, self.anchor)
        copied = set(record(second / "history.json")["files"])
        self.assertEqual(
            copied, {"state/charges.sqlite", "state/observations", "inbox/requests.sqlite"}
        )
        target = self.make("evaluator", "replacement")
        with self.assertRaisesRegex(Blocked, "checkpoint_mismatch"):
            recovery.archive(target, "restore", first, self.anchor)
        with self.assertRaisesRegex(Blocked, "fresh_role"):
            recovery.archive(role, "restore", second, self.anchor)
        recovery.archive(target, "restore", second, self.anchor)
        for path, table in (
            (target.root / "charges.sqlite", "reveals"),
            (target.registry / "research-v2/requests.sqlite", "controls"),
        ):
            with closing(sqlite3.connect(path)) as db:
                self.assertEqual(db.execute(f"SELECT id FROM {table}").fetchone(), ("synthetic",))
        with self.assertRaisesRegex(Blocked, "reconciliation"):
            service.enable(target, True)
        with patch.object(recovery, "bridge", side_effect=Blocked("exposure_conflict")):
            with self.assertRaisesRegex(Blocked, "exposure"):
                recovery.reconcile(target)
        self.assertTrue((target.home / "recovery.json").exists())
        with patch.object(recovery, "bridge", return_value={"status": "reconciled"}):
            recovery.reconcile(target)
        self.assertFalse((target.home / "recovery.json").exists())
        (second / "state/observations").write_text("changed")
        with self.assertRaisesRegex(Blocked, "archive_integrity"):
            recovery.archive(target, "restore", second, self.anchor)

    def test_cli_never_echoes_inputs(self):
        marker = "RESEARCH_UNTRUSTED_ARG"
        result = subprocess.run(
            [
                sys.executable,
                "-I",
                "-B",
                ROOT / "scripts/research_service.py",
                "init",
                "--home",
                self.base,
                "--role",
                marker,
            ],
            capture_output=True,
            timeout=10,
        )
        self.assertEqual(result.returncode, 2)
        self.assertNotIn(marker.encode(), result.stdout + result.stderr)


if __name__ == "__main__":
    unittest.main()
