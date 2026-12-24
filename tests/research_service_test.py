"""Local research service boundaries. All examples use isolated synthetic state."""

from contextlib import closing, contextmanager, nullcontext
from dataclasses import asdict, replace
from datetime import datetime, timezone
import errno
import hashlib
import json
import multiprocessing
import os
import signal
from pathlib import Path
import runpy
import shutil
import sqlite3
import subprocess
import sys
import tempfile
import time
import unittest
from types import SimpleNamespace
from unittest.mock import Mock, patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "scripts"))
import research
import research_bridge
import research_account as accounting
import research_process as process
import research_service_config as config
import research_signal_export as exporter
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

    def test_service_acceptance_keeps_only_bounded_exit_codes(self):
        checks = runpy.run_path(str(ROOT / "tests/research_service_acceptance.py"))
        receipt = b'{"reason": "drive_probe", "status": "blocked"}\n'
        self.assertEqual(
            checks["exit_summary"](2, receipt, b""),
            "rc=2 stdout_bytes=47 stderr_bytes=0 status=blocked reason=drive_probe",
        )
        self.assertEqual(
            checks["checked_reply"]("worker", "start", 2, receipt, b"", 2),
            {"status": "blocked", "reason": "drive_probe"},
        )
        for data, marker in (
            (b"", "response=empty"),
            (b"synthetic-private", "response=invalid"),
            (b"synthetic-private" * 5000, "response=oversized"),
            (
                b'{"reason":["synthetic-private"],"status":"private"}',
                "status=unknown reason=unknown",
            ),
            (
                b'{"status":"blocked","reason":"drive_probe","extra":"private"}',
                "reason=drive_probe",
            ),
        ):
            with self.subTest(marker=marker):
                with self.assertRaises(AssertionError) as failure:
                    checks["checked_reply"]("worker", "start", 2, data, b"synthetic-private")
                message = str(failure.exception)
                self.assertIn("worker start rc=2", message)
                self.assertIn(marker, message)
                self.assertNotIn("private", message)
                self.assertLess(len(message), 160)

    def test_synthetic_copy_is_invisible_until_complete_and_never_replaces_a_winner(self):
        root = self.mkdir("synthetic")
        (root / "synthetic-only").touch()
        folder = self.mkdir("synthetic/exampleOutput")
        binary = root / "rclone"
        shutil.copyfile(ROOT / "tests/research_test_remote.py", binary)
        binary.chmod(0o700)
        config = self.mkdir("worker-one") / "rclone.conf"
        config.touch()
        flags = [
            "--config",
            config,
            "--drive-root-folder-id",
            folder.name,
            "--drive-skip-shortcuts",
        ]
        remote = "research-out:"
        target = folder / ("research-access-" + "4" * 32 + ".json")
        dest = self.base / "download"

        def copy(source):
            return [
                binary,
                "copyto",
                source,
                remote + target.name,
                "--immutable",
                "--ignore-existing",
                *flags,
            ]

        def listing():
            return json.loads(
                subprocess.check_output(
                    [binary, "lsjson", remote, "--include", "/*", *flags], timeout=10
                )
            )

        def download(identity):
            return subprocess.run(
                [binary, "backend", "copyid", remote, identity, dest, *flags],
                capture_output=True,
                timeout=10,
            ).returncode

        @contextmanager
        def held(label):
            fifo = self.base / label
            os.mkfifo(fifo, 0o600)
            with subprocess.Popen(copy(fifo)) as child:
                try:
                    # Wait for the reader's actual open, then keep it short of EOF.
                    until = time.monotonic() + 10
                    while True:
                        try:
                            fd = os.open(fifo, os.O_WRONLY | os.O_NONBLOCK)
                            break
                        except OSError as exc:
                            if exc.errno != errno.ENXIO or time.monotonic() >= until:
                                raise
                            self.assertIsNone(child.poll())
                            time.sleep(0.01)
                    with os.fdopen(fd, "wb", buffering=0) as pipe:
                        pipe.write(b"partial")
                        yield child, pipe
                finally:
                    if child.poll() is None:
                        child.kill()

        absent = self.base / "absent"
        failed = subprocess.run(copy(absent), timeout=10, capture_output=True)
        self.assertNotEqual(failed.returncode, 0)
        self.assertFalse(target.exists())
        self.assertFalse(list(root.glob(".upload-*")))
        with held("interrupted") as (child, _):
            (stage,) = root.glob(".upload-*")
            self.assertEqual(stage.stat().st_mode & 0o777, 0o600)
            identity = hashlib.sha256(str(stage.stat().st_ino).encode()).hexdigest()
            self.assertFalse(target.exists())
            self.assertEqual(listing(), [])
            self.assertNotEqual(download(identity), 0)
            self.assertFalse(dest.exists())
            child.kill()
            self.assertEqual(child.wait(timeout=10), -signal.SIGKILL)
        self.assertEqual(listing(), [])
        self.assertNotEqual(download(identity), 0)
        self.assertFalse(dest.exists())

        # The first retry and a competing transfer both reach the read before
        # either sees a destination. The later link must preserve bytes and ID.
        with held("first") as (first, one), held("second") as (second, two):
            self.assertEqual(listing(), [])
            one.write(b"-complete")
            one.close()
            self.assertEqual(first.wait(timeout=10), 0)
            (winner,) = listing()
            self.assertEqual(winner["Path"], target.name)
            self.assertEqual(target.read_bytes(), b"partial-complete")
            two.write(b"-different")
            two.close()
            self.assertEqual(second.wait(timeout=10), 0)
        subprocess.run(copy(absent), timeout=10, check=True)
        self.assertEqual(listing(), [winner])
        self.assertEqual(download(winner["ID"]), 0)
        self.assertEqual(dest.read_bytes(), b"partial-complete")
        self.assertEqual(target.read_bytes(), dest.read_bytes())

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

    def make(self, role="worker", label="node", *, ready=True):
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
        if node.signals and ready:
            self.allow(node)
        return node

    def local_exchange(self, node):
        sys.path.insert(0, str(ROOT / "finance/python"))
        self.addCleanup(sys.path.pop, 0)
        from fertile_finance.runtime.research.exchange import Exchange
        from fertile_finance.runtime.research.storage import Local

        return Exchange.connect(Local(node.root), None, self.base / "isolated-exchange")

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

    def test_research_mode_is_private_to_the_selected_home_and_has_no_ambient_access(self):
        home = self.base / "study"
        selection = ["init", "--mode", "research", "--home", str(home)]
        ambient = {
            "FERTILE_PROFILE": "production",
            "FERTILE_DATA_ROOT": str(self.base / "unavailable-production"),
            "FERTILE_RESEARCH_ROOT": str(self.base / "unavailable-inbox"),
            "FINANCE_RESEARCH_DRIVE_CONFIG": str(self.base / "unavailable-drive"),
            "RCLONE_CONFIG": str(self.base / "unavailable-rclone"),
            "IB_ACCOUNT_MODE": "forbidden",
            "PATH": str(self.base),
        }

        def cli(*options):
            return service.execute(service.arguments().parse_args(list(options)))

        with patch.dict(os.environ, ambient), patch.object(service, "systemctl") as controller:
            for extra in (
                [],
                ["--offline-host", "--role", "worker"],
                ["--offline-host", "--role", "evaluator"],
                ["--offline-host", "--signals", str(self.base / "signals.json")],
                ["--offline-host", "--source", str(self.base / "inputs")],
                ["--offline-host", "--registry", str(self.base / "inbox")],
                ["--offline-host", "--coordination", str(self.base)],
                ["--offline-host", "--replica"],
                ["--offline-host", "--observe-only"],
            ):
                with self.assertRaisesRegex(Blocked, "arguments|role_scope"):
                    cli(*selection, *extra)
                self.assertFalse(home.exists())
            with self.assertRaisesRegex(Blocked, "arguments"):
                cli("init", "--mode", "production", "--offline-host", "--home", str(home))
            self.assertEqual(cli(*selection, "--offline-host")["role"], "worker")
            self.assertEqual(cli(*selection, "--offline-host")["role"], "worker")
            node = load(home)
            self.assertTrue(node.offline_host)
            self.assertIsNone(node.registry)
            self.assertIsNone(node.source)
            self.assertIsNone(node.projection)
            self.assertEqual(node.drive, home / "rclone.conf")
            self.assertFalse(node.drive.exists())
            self.assertEqual(node.approvals(), [])
            self.assertFalse(cli("status", "--home", str(home))["enabled"])
            with self.assertRaises(FileNotFoundError):
                cli("start", "--home", str(home))
            self.assertEqual(cli("stop", "--home", str(home))["status"], "stopped")
            controller.assert_not_called()
            self.config(node)
            for use in (["publish"], ["research", "holdout"], ["report"]):
                self.grant(node, purposes=use)
                with self.assertRaisesRegex(Blocked, "grant_scope"):
                    node.approve(self.key, self.ids)
            self.grant(node)
            with patch.object(cycle, "invoke", return_value={}) as invoke:
                cycle.bridge(node, "runtime")
            _, env = invoke.call_args.args[1]
            self.assertFalse((ambient.keys() - {"PATH"}) & env.keys())

    def test_research_mode_on_shared_host_requires_current_approved_signals(self):
        shared = self.mkdir("monitor")
        shared.chmod(0o2750)
        signal = shared / "signals.json"
        home = self.base / "study"

        def command(op, *options):
            args = [op, "--home", str(home), *options]
            return service.execute(service.arguments().parse_args(args))

        command(
            "init",
            "--mode",
            "research",
            "--rclone",
            str(self.binary),
            "--signals",
            str(signal),
            "--signals-owner",
            str(os.getuid()),
        )
        node = load(home)
        self.config(node)
        self.grant(node)
        self.assertFalse(node.offline_host)
        self.assertEqual(node.signals_owner, os.getuid())
        self.assertEqual(node.writes(), {"research-out"})
        producer = replace(node, signals=self.base / "producer.json")
        self.allow(producer, schema="research-signals.v2")
        sample = record(producer.signals)
        with patch.object(cycle, "bridge") as bridge, patch.object(service, "user_units") as units:
            with self.assertRaisesRegex(Blocked, "signals_missing"):
                command("start")
            exporter.publish(shared, exporter.veto("permission"))
            with self.assertRaisesRegex(Blocked, "permission"):
                command("start")
            exporter.publish(shared, {**sample, "valid_until": int(time.time())})
            with self.assertRaisesRegex(Blocked, "signals_stale"):
                command("start")
            units.assert_not_called()
            self.assertNotIn("connect", [call.args[1] for call in bridge.call_args_list])
            exporter.publish(shared, {**sample, "valid_until": int(time.time()) + 30})
            self.assertEqual(command("start")["status"], "timer_enabled")
            self.assertTrue(command("status")["enabled"])
            self.assertEqual(command("stop")["status"], "stopped")
            self.assertFalse(command("status")["enabled"])
            self.assertEqual(
                [call.args[1] for call in units.call_args_list], ["install", "enable", "stop"]
            )
            rendered = service.unit_files(node)
            self.assertEqual(len(rendered), 2)
            self.assertTrue(all(name.startswith("fertile-research-") for name in rendered))
            self.assertIn("tick --home " + str(home), next(iter(rendered.values())))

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

    def test_only_global_stop_scan_accepts_a_typed_partial_receipt_with_exit_one(self):
        node = self.make("publisher")
        scan = ("--registry", node.registry, "--stops-only")
        complete = '{"stops":"synchronized"}'
        partial = '{"stops":"requires_publication","pending":2}'

        def invoke(output, status, args=scan, role=node):
            command = [
                sys.executable,
                "-I",
                "-B",
                "-c",
                f"import sys; sys.stdout.write({output!r}); raise SystemExit({status})",
            ]
            with patch.object(research, "command", return_value=(command, {})):
                return cycle.finance(role, "sync", *args, stop=lambda: False)

        self.assertEqual(invoke(complete, 0), json.loads(complete))
        self.assertEqual(invoke(partial + "\n", 1), json.loads(partial))
        for output, status in (
            (partial, 0),
            (partial, 2),
            (complete, 1),
            (complete, 2),
            ('{"stops":"synchronized","pending":1}', 0),
            ('{"stops":"requires_publication"}', 1),
            ('{"stops":"requires_publication","pending":1,"pending":1}', 1),
            ('{"stops":"requires_publication","pending":1,"other":"private"}', 1),
            ('{"stops":"untrusted-text","pending":1}', 1),
            ("", 1),
            ("", 2),
            (partial + "\n" + complete, 1),
            *(
                (partial.replace("2", bad), 1)
                for bad in ("0", "-1", "true", "1.0", '"1"', "[]", "null")
            ),
        ):
            with (
                self.subTest(output=output, status=status),
                self.assertRaises((Blocked, ValueError)),
            ):
                invoke(output, status)
        with self.assertRaisesRegex(Blocked, "^stop_unconfirmed$"):
            invoke(partial, 1, scan[:-1])
        with self.assertRaisesRegex(Blocked, "^stop_unconfirmed$"):
            invoke(partial, 1, role=replace(node, role="observer"))
        with (
            patch.object(cycle, "authorization", return_value=int(time.time()) + 60),
            self.assertRaisesRegex(Blocked, "^stop_unconfirmed$"),
        ):
            invoke(partial, 1, (*scan, "--request", self.key))

    def test_mixed_controls_keep_approvals_monitor_retry_and_last_full_confirmation(self):
        node = self.make("publisher")
        other = "b" * 64
        (node.registry / "research-v2/requests.sqlite").touch()
        now = int(time.time())
        confirmed = now - 60
        save(node.home / "status.json", {"last_controls": confirmed})
        save(
            node.home / "enabled.json",
            {"enabled": True, "exchange": cycle.connection(node, self.ids)},
        )
        save(node.root / "sample.json", {})
        spec = json.dumps({"snapshot": "c" * 64, "expires_at": now + 600})
        plans = [{"plan": {"digest": key, "canonical": spec}} for key in (self.key, other)]
        path = node.grants / (self.key + ".json")
        path.unlink()
        self.grant(node, other)
        publications = []
        scans = []

        def command(_, op, *args, **kwargs):
            if op == "list":
                return {"items": plans}
            if op == "measure":
                return {}
            self.assertEqual(op, "sync")
            if "--stops-only" in args:
                self.assertEqual(args, ("--registry", node.registry, "--stops-only"))
                scans.append(now)
                if self.key in publications:
                    return {"stops": "synchronized"}
                return {"stops": "requires_publication", "pending": 1}
            key = args[args.index("--request") + 1]
            self.assertEqual(args[args.index("--grant") + 1], node.grants / (key + ".json"))
            self.assertEqual(args[args.index("--health") + 1], node.root / "sample.json")
            self.assertEqual(args[args.index("--policy") + 1], node.policy)
            self.assertTrue(callable(kwargs["heartbeat"]))
            publications.append(key)
            return {"studies": {key: "paused" if key == other else "queued"}}

        with (
            patch.object(cycle, "finance", side_effect=command),
            patch.object(cycle, "observe", return_value=node.signals),
            patch.object(cycle, "admission", return_value=None) as admit,
            patch.object(cycle, "bridge", return_value={"action": "accept"}),
            patch.object(time, "time", side_effect=lambda: now),
        ):
            state = cycle.cycle(node)
            self.assertEqual(state["status"], "paused")
            self.assertEqual(state["denied"], {"missing_grant": 1})
            self.assertEqual(state["last_controls"], confirmed)
            self.assertEqual(service.report(node)["pending_controls"], 1)
            self.assertEqual(publications, [other])
            self.grant(node)
            now += 15
            admit.return_value = "permission"
            state = cycle.cycle(node)
            self.assertEqual((state["status"], state["reason"]), ("blocked", "permission"))
            self.assertEqual((state["pending_controls"], state["last_controls"]), (1, confirmed))
            self.assertEqual(state["retry_after"], now + 15)
            admit.return_value = None
            now += 14
            self.assertEqual(cycle.cycle(node)["status"], "blocked")
            self.assertEqual(len(scans), 2)
            self.assertEqual(publications, [other])
            now += 1
            state = cycle.cycle(node)
            self.assertEqual(publications, [other, self.key])
            self.assertEqual(state["status"], "queued")
            self.assertEqual((state["pending_controls"], state["last_controls"]), (1, confirmed))
            now += 15
            state = cycle.cycle(node)
            self.assertEqual((state["pending_controls"], state["last_controls"]), (0, now))
            self.assertEqual(len(scans), 4)

    def test_pending_count_cannot_exceed_registered_plans(self):
        node = self.make("publisher")
        (node.registry / "research-v2/requests.sqlite").touch()
        state = {}
        with (
            patch.object(
                cycle,
                "finance",
                side_effect=[
                    {"stops": "requires_publication", "pending": 2},
                    {"items": [{"plan": {"digest": self.key}}]},
                ],
            ),
            patch.object(cycle, "turn") as dispatch,
            self.assertRaisesRegex(Blocked, "^stop_unconfirmed$"),
        ):
            cycle.select(node, self.ids, state, lambda: False)
        self.assertNotIn("last_controls", state)
        dispatch.assert_not_called()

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

    def test_enabled_evaluator_yields_on_one_busy_turn_then_retries_publication(self):
        node = replace(self.make("evaluator"), coordination=self.mkdir("common"))
        enabled = {"enabled": True, "exchange": cycle.connection(node, self.ids)}
        save(node.home / "enabled.json", enabled)
        save(node.root / "sample.json", {})
        now = int(time.time())
        commands = []

        def command(_, op, *args, **kwargs):
            commands.append(op)
            if op == "worker":
                return {"outcomes": {"idle": 1}, "waiting": {"complete": 1}}
            if op == "sync":
                self.assertIn("--verify-existing", args)
                return {"studies": {self.key: "complete"}}
            self.assertEqual(op, "measure")
            return {}

        with (
            patch.object(cycle, "finance", side_effect=command),
            patch.object(cycle, "observe", return_value=node.signals),
            patch.object(cycle, "admission", return_value=None),
            patch.object(cycle, "bridge", return_value={"action": "accept"}),
            patch.object(time, "time", side_effect=lambda: now),
        ):
            with locked(node.coordination):
                denied = cycle.cycle(node)
            self.assertEqual(
                (denied["status"], denied["reason"], denied["retry_after"]),
                ("blocked", "busy", now + 15),
            )
            self.assertEqual(cycle.connected(node), enabled)
            self.assertNotIn("sync", commands)
            before = commands.copy()
            now += 14
            self.assertEqual(cycle.cycle(node), denied)
            self.assertEqual(commands, before)
            now += 1
            result = cycle.cycle(node)
            self.assertEqual((result["status"], result["failures"]), ("complete", 0))
            self.assertIsNone(result["reason"])
            self.assertEqual(commands.count("sync"), 1)
            self.assertEqual(cycle.connected(node), enabled)

    def test_worker_reasons_preserve_retry_and_never_publish_failed_work(self):
        node = self.make("evaluator")
        save(
            node.home / "enabled.json",
            {"enabled": True, "exchange": cycle.connection(node, self.ids)},
        )
        now = int(time.time())
        response = {}

        def command(_, op, *args, **kwargs):
            self.assertIn(op, {"worker", "measure"})
            return response if op == "worker" else {}

        with (
            patch.object(cycle, "finance", side_effect=command),
            patch.object(cycle, "observe", return_value=node.signals),
            patch.object(cycle, "admission", return_value=None),
            patch.object(cycle, "bridge", return_value={"action": "accept"}),
            patch.object(cycle, "publication") as verify,
            patch.object(time, "time", side_effect=lambda: now),
        ):
            save(node.root / "sample.json", {})
            for attempt, (outcome, waiting) in enumerate(
                (
                    ("idle", "restart_required"),
                    ("failed", "restart_required"),
                    ("pending", "restart_required"),
                    ("failed", "unresolved_mean"),
                    ("pending", "unresolved_mean"),
                    ("idle", "permission"),
                    ("failed", "untrusted-text"),
                    ("idle", "untrusted-text"),
                )
            ):
                response = {"outcomes": {outcome: 1}, "waiting": {waiting: 1}}
                state = cycle.cycle(node)
                reason = (
                    "worker_interrupted" if waiting == "untrusted-text" else waiting
                )
                self.assertEqual(
                    (state["status"], state["reason"]), ("blocked", reason)
                )
                self.assertNotIn("last_success", state)
                self.assertNotIn(
                    "untrusted-text", (node.home / "status.json").read_text()
                )
                self.assertEqual(state["retry_after"], now + min(900, 15 * 2**attempt))
                now = state["retry_after"]
            verify.assert_not_called()
            response = {"outcomes": {"idle": 1}, "waiting": {"cancelled": 1}}
            recovered = cycle.cycle(node)
            self.assertEqual((recovered["status"], recovered["failures"]), ("idle", 0))
            self.assertIsNone(recovered["reason"])
            verify.assert_not_called()

    def test_bounded_worker_and_sync_diagnostics(self):
        for reply in (
            {"outcomes": {"failed": 1}, "waiting": {"unresolved_mean": 0}},
            {"outcomes": {"idle": True}, "waiting": {"restart_required": 1}},
            {
                "outcomes": {"idle": 1},
                "waiting": {"restart_required": 1, "complete": 1},
            },
            {"outcomes": {"accepted": 1}, "waiting": {"restart_required": 1}},
            {"outcomes": {"pending": 1}},
        ):
            with self.assertRaisesRegex(Blocked, "^worker_interrupted$"):
                cycle.worker_outcome(reply)
        self.assertEqual(
            cycle.worker_outcome({"outcomes": {"accepted": 1}}), "accepted"
        )
        for role in ("publisher", "evaluator"):
            node = self.make(role, label=role)
            with patch.object(cycle, "finance") as command:

                def publish(result):
                    command.return_value = {"studies": {self.key: result}}
                    return cycle.publication(node, self.key, (), lambda: False, None)

                for code in (
                    "restart_required",
                    "permission",
                    "conflict",
                    "verification_deferred",
                ):
                    with self.assertRaisesRegex(Blocked, f"^{code}$"):
                        publish(code)
                with self.assertRaisesRegex(Blocked, "^runtime_contract$"):
                    publish("untrusted-text")
                self.assertEqual(publish("complete"), "complete")
                if role == "publisher":
                    self.assertEqual(publish("cancelled"), "cancelled")

    def test_projection_bridge_forwards_only_bounded_reason_codes(self):
        node = self.make()
        for reason, expected in (
            ("restart_required", "restart_required"),
            ("audit_conflict", "audit_conflict"),
            ("untrusted-text", "transport_or_inputs"),
        ):
            reply = json.dumps({"blocked": reason})
            command = [
                sys.executable,
                "-I",
                "-B",
                "-c",
                f"print({reply!r}); raise SystemExit(2)",
            ]
            with self.assertRaisesRegex(Blocked, f"^{expected}$"):
                cycle.invoke(node, (command, {}), timeout=5, stop=lambda: False)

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

    def test_user_timer_interrupted_install_and_uninstall_remain_recoverable(self):
        for point, visible in (
            ("intent", 0),
            ("service", 1),
            ("reload", 2),
            ("enable", 2),
            ("remove", 1),
        ):
            with self.subTest(point=point):
                role = self.make(label="role-" + point)
                user = self.mkdir("user-" + point)
                directory = self.mkdir("user-" + point + "/.config/systemd/user")
                unrelated = directory / "unrelated.service"
                unrelated.write_text("untouched")
                marker = role.home / "units.json"
                profile = (role.home / "profile.json").read_bytes()
                publish, unlink = service.publish_unit, Path.unlink

                def child():
                    def saving(path, data):
                        save(path, data)
                        if path == marker and data["files"] and point == "intent":
                            os._exit(79)

                    def publishing(*args):
                        publish(*args)
                        if point == "service":
                            os._exit(79)

                    def manager(operation, *args):
                        if (operation, point) in (
                            ("daemon-reload", "reload"),
                            ("enable", "enable"),
                        ):
                            os._exit(79)

                    def removing(path, *args, **kwargs):
                        unlink(path, *args, **kwargs)
                        if point == "remove" and path.parent == directory:
                            os._exit(79)

                    with (
                        patch.object(service, "save", side_effect=saving),
                        patch.object(service, "publish_unit", side_effect=publishing),
                        patch.object(service, "systemctl", side_effect=manager),
                        patch.object(Path, "unlink", removing),
                    ):
                        service.enable(role, False)
                        service.stop(role, remove=True)

                with (
                    patch.object(Path, "home", return_value=user),
                    patch.object(service, "qualify"),
                ):
                    job = multiprocessing.get_context("fork").Process(target=child)
                    job.start()
                    job.join(timeout=10)
                    self.assertEqual(job.exitcode, 79)
                    self.assertFalse(cycle.connected(role))
                    self.assertEqual(len(list(directory.iterdir())), visible + 1)
                    with self.assertRaisesRegex(Blocked, "uninstall_timer_first"):
                        service.enable(role, True)
                    with patch.object(
                        service, "systemctl", side_effect=Blocked("user_systemd_unavailable")
                    ):
                        with self.assertRaisesRegex(Blocked, "user_systemd_unavailable"):
                            service.stop(role, remove=True)
                    self.assertTrue(marker.exists())
                    self.assertFalse(cycle.connected(role))
                    with patch.object(service, "systemctl") as manager:
                        self.assertEqual(service.stop(role, remove=True)["status"], "uninstalled")
                        self.assertEqual(manager.call_args.args, ("daemon-reload",))
                        manager.reset_mock()
                        service.stop(role, remove=True)
                        manager.assert_not_called()
                    self.assertFalse(marker.exists())
                    self.assertEqual(list(directory.iterdir()), [unrelated])
                    self.assertEqual(unrelated.read_text(), "untouched")
                    self.assertEqual((role.home / "profile.json").read_bytes(), profile)

    def test_user_timer_does_not_adopt_preexisting_or_replaced_files(self):
        role = self.make(label="timer")
        other = self.make(label="other")
        user = self.mkdir("user")
        units = self.mkdir("user/.config/systemd/user")
        files = service.unit_files(role)
        unit, timer = [units / name for name in files]
        unit.write_text(files[unit.name])
        with (
            patch.object(Path, "home", return_value=user),
            patch.object(service, "qualify"),
            patch.object(service, "systemctl") as manager,
        ):
            with self.assertRaisesRegex(Blocked, "unit_conflict"):
                service.enable(role, False)
            service.stop(role, remove=True)
            manager.assert_not_called()
            self.assertEqual(unit.read_text(), files[unit.name])
            unit.unlink()
            service.enable(other, False)
            service.enable(role, False)
            original = timer.rename(self.base / "original")
            timer.write_bytes(original.read_bytes())
            manager.reset_mock()
            with self.assertRaisesRegex(Blocked, "unit_conflict"):
                service.stop(role, remove=True)
            self.assertFalse(cycle.connected(role))
            manager.assert_not_called()
            self.assertEqual(timer.read_bytes(), original.read_bytes())
            original.replace(timer)

            def modified(operation, *args):
                if operation == "disable":
                    timer.write_text("operator change")

            manager.side_effect = modified
            with self.assertRaisesRegex(Blocked, "unit_conflict"):
                service.stop(role, remove=True)
            self.assertEqual(timer.read_text(), "operator change")
            self.assertTrue(unit.exists())
            self.assertTrue(cycle.connected(other))
            for name, contents in service.unit_files(other).items():
                self.assertEqual((units / name).read_text(), contents)

    def test_user_manager_reload_failure_leaves_only_a_disabled_installation(self):
        role = self.make()
        user = self.mkdir("user")
        with (
            patch.object(Path, "home", return_value=user),
            patch.object(service, "qualify"),
            patch.object(service, "systemctl") as control,
        ):
            control.side_effect = Blocked("user_systemd_unavailable")
            with self.assertRaisesRegex(Blocked, "user_systemd_unavailable"):
                service.enable(role, False)
            self.assertFalse(cycle.connected(role))
            control.side_effect = None
            service.stop(role, remove=True)
            self.assertEqual(
                [call.args for call in control.call_args_list], [("daemon-reload",)] * 2
            )
            self.assertFalse(any((user / ".config/systemd/user").iterdir()))
            service.enable(role, False)
            service.stop(role)
            service.enable(role, False)
            service.stop(role, remove=True)
            self.assertEqual(
                [call.args[0] for call in control.call_args_list[2:]],
                ["daemon-reload", "enable", "disable", "stop"] * 2 + ["daemon-reload"],
            )
            self.assertFalse(cycle.connected(role))

    def test_explicit_stop_during_connect_and_mixed_release(self):
        role = self.make()
        with patch.object(service, "qualify", side_effect=lambda *a, **k: service.stop(role)):
            with self.assertRaisesRegex(Blocked, "stopping"):
                service.enable(role, True)
        self.assertFalse(cycle.connected(role))
        (self.release / "bin/finance-api").write_text("different")
        with self.assertRaisesRegex(Blocked, "release_identity"):
            initialize(self.args("worker", "another", ["--offline-host"]))

    def test_losing_both_exchange_markers_cannot_displace_a_trusted_checkpoint(self):
        node = self.bound_worker("original")
        original = self.backups / "trusted"
        damaged = self.backups / "damaged"
        recovery.archive(node, "backup", original, self.anchor)
        binding = node.home / "checkpoint.json"
        seal = self.anchor.read_bytes(), binding.read_bytes()
        for name in ("exchange.id", "witness"):
            (node.root / name).rename(self.base / name)
        with self.assertRaisesRegex(Blocked, "witness_incomplete"):
            recovery.archive(node, "backup", damaged, self.anchor)
        self.assertEqual((self.anchor.read_bytes(), binding.read_bytes()), seal)
        self.assertFalse(damaged.exists() or (node.home / "backup.json").exists())
        self.assertFalse((node.root / "exchange.id").exists() or (node.root / "witness").exists())
        target = self.make(label="spare")
        result = recovery.archive(target, "restore", original, self.anchor)
        self.assertEqual(result["status"], "reconciliation_required")
        self.assertEqual(
            (target.root / "exchange.id").read_bytes(), (self.base / "exchange.id").read_bytes()
        )
        with closing(sqlite3.connect(target.root / "charges.sqlite")) as db:
            self.assertEqual(db.execute("SELECT transferred FROM inputs").fetchall(), [(5,)])
        self.assertFalse(cycle.connected(target))

    def test_sealed_originals_must_survive_restart_or_replacement_backup(self):
        node = self.bound_worker("sealed")
        snapshot, next_copy = self.backups / "trusted", self.backups / "next"
        cache = node.root / "witness"
        control = cache / f"v2-control-{self.key}-{'b' * 64}.json"
        stamp = control.with_name(control.name + ".seen")
        intent = cache / f"v2-intent-{self.key}-1.json"
        report = node.root / f"report-{self.key}.json"
        exchange = node.root / "exchange.id"
        files = {
            control: b'{"action":"pause"}',
            stamp: b"original-id",
            intent: b"approved",
            report: b"sealed-report",
            exchange: exchange.read_bytes(),
        }
        for path, raw in files.items():
            path.write_bytes(raw)
        recovery.archive(node, "backup", snapshot, self.anchor)
        binding = node.home / "checkpoint.json"
        manifest = node.home / accounting.CHECKPOINT_HISTORY
        files[manifest] = (snapshot / "history.json").read_bytes()
        self.assertEqual(manifest.read_bytes(), files[manifest])
        self.assertEqual(manifest.stat().st_mode & 0o777, 0o600)
        original = self.anchor.read_bytes(), binding.read_bytes()

        def protected(reason="sealed_history_changed"):
            with patch.object(service, "qualify") as qualify:
                with self.assertRaisesRegex(Blocked, reason):
                    service.enable(node, True)
                qualify.assert_not_called()
            with self.assertRaisesRegex(Blocked, reason):
                recovery.resume(node, commit=True)
            with self.assertRaisesRegex(Blocked, reason):
                recovery.archive(node, "backup", next_copy, self.anchor)
            self.assertEqual((self.anchor.read_bytes(), binding.read_bytes()), original)
            self.assertFalse(cycle.connected(node))
            self.assertFalse(next_copy.exists() or (node.home / "backup.json").exists())

        for path in files:
            with self.subTest(original=path.name):
                path.write_bytes(b"!" * len(files[path]))
                protected("checkpoint_mismatch" if path == manifest else "sealed_history_changed")
                path.write_bytes(files[path])
        manifest.unlink()
        protected("checkpoint_mismatch")
        manifest.write_bytes(files[manifest])
        control.write_bytes(files[control][:-1])
        protected()
        control.unlink()
        stamp.unlink()
        protected()
        other = cache / "v2-control-another.json"
        other.write_bytes(files[control])
        other_stamp = other.with_name(other.name + ".seen")
        other_stamp.write_bytes(files[stamp])
        protected()  # Same count and content, different names.
        other.unlink()
        other_stamp.unlink()
        intent.unlink()
        protected()  # A readable, empty directory cannot replace a sealed set.
        target = self.make(label="replacement")
        recovery.archive(target, "restore", snapshot, self.anchor)
        for path in (control, stamp, intent):
            self.assertEqual((target.root / "witness" / path.name).read_bytes(), files[path])
        self.assertFalse(cycle.connected(target))

    def test_known_witnesses_survive_reconciliation_activation_and_new_seals(self):
        node = self.bound_worker("source")
        other = self.make(label="recovered")
        first, second, third = (self.backups / name for name in ("first", "second", "third"))
        name = f"v2-intent-{self.key}-1.json"
        cache = node.root / "witness"
        (cache / name).write_bytes(b"original")
        (node.root / "observations").write_text("first")
        recovery.archive(node, "backup", first, self.anchor)
        first.rename(self.backups / "offline")
        (cache / "v2-control-direct.json").write_bytes(b"verified without a stamp")
        (node.root / "observations").write_text("more")
        recovery.archive(node, "backup", second, self.anchor)
        recovery.archive(other, "restore", second, self.anchor)
        with patch.object(recovery, "bridge", return_value={"status": "reconciled"}):
            recovery.reconcile(other)
        evidence = other.root / "witness" / name
        sealed = self.anchor.read_bytes()
        with patch.object(service, "qualify", side_effect=lambda *a, **kw: evidence.unlink()):
            with self.assertRaisesRegex(Blocked, "restored_history_changed"):
                service.enable(other, True)
        self.assertEqual(self.anchor.read_bytes(), sealed)
        evidence.write_bytes(b"original")
        with patch.object(service, "qualify"):
            service.enable(other, True)
        service.stop(other)
        active = self.anchor.read_bytes()
        self.assertNotEqual(active, sealed)
        second.rename(self.backups / "also-offline")
        evidence.unlink()
        with self.assertRaisesRegex(Blocked, "sealed_history_changed"):
            recovery.resume(other, commit=True)
        with self.assertRaisesRegex(Blocked, "sealed_history_changed"):
            recovery.archive(other, "backup", third, self.anchor)
        self.assertEqual(self.anchor.read_bytes(), active)
        with self.assertRaisesRegex(Blocked, "checkpoint_mismatch"):
            recovery.resume(node, commit=True)
        evidence.write_bytes(b"original")
        fresh = other.root / "witness/v2-control-new.json"
        fresh.write_bytes(b"next revision")
        (other.root / "observations").write_text("later")
        recovery.resume(other)
        recovery.archive(other, "backup", third, self.anchor)
        fresh.unlink()
        with self.assertRaisesRegex(Blocked, "sealed_history_changed"):
            recovery.resume(other)

    def test_checkpoint_inventory_install_can_resume_only_under_the_original_intent(self):
        node, other = self.make(), self.make(label="restored")
        (node.root / "observations").write_text("original")
        snapshot = self.backups / "verified"
        transfer = recovery.transfer

        def interrupt(src, dest):
            transfer(src, dest)
            if src.name == "history.json":
                raise OSError("interrupted")

        for role, command, pending in (
            (node, "backup", "backup.json"),
            (other, "restore", "recovery.json"),
        ):
            with patch.object(recovery, "transfer", side_effect=interrupt):
                with self.assertRaises(OSError):
                    recovery.archive(role, command, snapshot, self.anchor)
            self.assertTrue((role.home / pending).exists())
            self.assertFalse((role.home / accounting.CHECKPOINT_HISTORY).exists())
            with self.assertRaises(Blocked):
                service.enable(role, True)
            recovery.archive(role, command, snapshot, self.anchor)
            self.assertEqual(
                (role.home / accounting.CHECKPOINT_HISTORY).read_bytes(),
                (snapshot / "history.json").read_bytes(),
            )
        self.assertFalse(cycle.connected(other))

    def test_unbound_ledger_sidecars_and_review_history_block_backup_and_old_manifests(self):
        node, target = self.make(), self.make(label="other")
        snapshot = self.backups / "new"
        (node.root / "observations").write_bytes(b"preflight")
        prior = self.backups / "prior"
        recovery.archive(node, "backup", prior, self.anchor)
        history = record(prior / "history.json")
        trusted = self.anchor.read_bytes()
        for name in (
            "charges.sqlite",
            "charges.sqlite-wal",
            "charges.sqlite-shm",
            "charges.sqlite-journal",
            f"verified-{self.key}.json",
            f"replayed-{self.key}.json",
            f"report-{self.key}.json",
        ):
            with self.subTest(name=name):
                artifact = node.root / name
                artifact.write_bytes(b"synthetic")
                with self.assertRaisesRegex(Blocked, "witness_incomplete"):
                    recovery.archive(node, "backup", snapshot, self.anchor)
                self.assertFalse(snapshot.exists() or (node.home / "backup.json").exists())
                self.assertEqual(self.anchor.read_bytes(), trusted)
                # Construct a separately sealed legacy fixture. A valid digest
                # does not turn an unbound ledger into a pristine root.
                legacy = self.mkdir(f"old/{name}/snapshot")
                shutil.copytree(prior / "state", legacy / "state")
                member = legacy / "state" / name
                artifact.rename(member)
                data = {
                    **history,
                    "files": {**history["files"], f"state/{name}": recovery.fingerprint(member)},
                }
                manifest = legacy / "history.json"
                anchor = self.anchor.with_name(f"old-{name}")
                for with_count in (True, False):
                    if not with_count:
                        del data["witness_files"]
                    save(manifest, data)
                    save(anchor, {"latest": recovery.fingerprint(manifest)[1]})
                    with self.assertRaisesRegex(Blocked, "witness_incomplete"):
                        recovery.archive(target, "restore", legacy, anchor)
                    self.assertFalse((target.home / "recovery.json").exists())
                    self.assertFalse((target.root / "observations").exists())

    def test_unbound_initial_measurement_week_input_and_inbox_need_no_exchange(self):
        for role in ("worker", "publisher"):
            node = self.make(role, f"original-{role}")
            target = self.make(role, f"other-{role}")
            snapshot = self.backups / role
            anchor = self.anchor.with_name(role)
            if role == "worker":
                (node.root / "witness").mkdir()
                (node.root / f"part-{self.key}.bin").write_bytes(b"synthetic input")
                with self.assertRaisesRegex(Blocked, "no_history"):
                    recovery.archive(node, "backup", snapshot, anchor)
                (node.root / "observations").write_bytes(b"measurement")
                (node.root / f"week-{self.key}.json").write_bytes(b"{}")
                expected = {"state/observations", f"state/week-{self.key}.json"}
            else:
                inbox = node.registry / "research-v2/requests.sqlite"
                with closing(sqlite3.connect(inbox)) as db, db:
                    db.execute("CREATE TABLE requests(digest TEXT)")
                expected = {"inbox/requests.sqlite"}
            recovery.archive(node, "backup", snapshot, anchor)
            history = record(snapshot / "history.json")
            self.assertEqual(set(history["files"]), expected)
            self.assertIsNone(history["witness_files"])
            recovery.archive(target, "restore", snapshot, anchor)
            self.assertFalse((target.root / "witness").exists())
            self.assertFalse((target.root / "exchange.id").exists())
            self.local_exchange(node)
            self.assertTrue((node.root / "exchange.id").is_file())

    def test_cold_backup_never_seals_a_missing_or_incomplete_witness_set(self):
        node = self.make()
        snapshot = self.backups / "history"
        cache = node.root / "witness"
        (node.root / "exchange.id").write_bytes(b"e" * 64)

        def refused(reason):
            with self.assertRaisesRegex(Blocked, reason):
                recovery.archive(node, "backup", snapshot, self.anchor)
            self.assertFalse(snapshot.exists())
            self.assertFalse(self.anchor.exists())
            self.assertFalse((node.home / "backup.json").exists())

        refused("witness_unavailable")
        self.assertFalse(cache.exists())
        cache.symlink_to(node.root / "missing")
        refused("external_real_path_required")
        cache.unlink()
        cache.mkdir()
        cache.chmod(0o300)
        try:
            refused("witness_unavailable")
        finally:
            cache.chmod(0o700)
        original = os.listdir

        def fail_listing(path):
            if path == cache:
                raise OSError("synthetic enumeration failure")
            return original(path)

        with patch.object(os, "listdir", side_effect=fail_listing):
            refused("witness_unavailable")
        for name in ("unknown", "v2-control-absent.json.seen"):
            (cache / name).write_bytes(b"no original")
            refused("witness_incomplete")
            (cache / name).unlink()
        with patch.object(recovery, "commit_backup", side_effect=OSError("interrupted")):
            with self.assertRaises(OSError):
                recovery.archive(node, "backup", snapshot, self.anchor)
        cache.rmdir()
        with self.assertRaisesRegex(Blocked, "witness_unavailable"):
            recovery.archive(node, "backup", snapshot, self.anchor)
        self.assertTrue(service.report(node)["backup_in_progress"])
        self.assertFalse(self.anchor.exists())
        self.assertFalse(snapshot.exists())
        cache.mkdir()
        recovery.archive(node, "backup", snapshot, self.anchor)

    def test_only_a_sealed_empty_witness_set_can_restore_an_empty_directory(self):
        node, other = self.make(), self.make(label="other")
        snapshot = self.backups / "history"
        (node.root / "exchange.id").write_bytes(b"e" * 64)
        (node.root / "witness").mkdir()
        recovery.archive(node, "backup", snapshot, self.anchor)
        manifest = snapshot / "history.json"
        history = record(manifest)
        self.assertEqual(history["witness_files"], 0)
        restored = other.root / "witness"
        pending = other.home / "recovery.json"

        def restore():
            return recovery.archive(other, "restore", snapshot, self.anchor)

        # An old manifest cannot prove an empty directory. Even a trusted
        # digest must not authenticate a malformed count or missing evidence.
        old = dict(history)
        del old["witness_files"]
        for data in (old, *({**old, "witness_files": n} for n in (True, False, 1, -1, "0", None))):
            save(manifest, data)
            save(self.anchor, {"latest": recovery.fingerprint(manifest)[1]})
            with self.assertRaisesRegex(Blocked, "witness_incomplete"):
                restore()
            self.assertFalse(restored.exists() or pending.exists())
        save(manifest, history)
        with self.assertRaisesRegex(Blocked, "checkpoint_mismatch"):
            restore()
        self.assertFalse(restored.exists() or pending.exists())
        save(self.anchor, {"latest": recovery.fingerprint(manifest)[1]})
        existing = other.root / "observations"
        existing.write_text("already used")
        with self.assertRaisesRegex(Blocked, "restore_requires_fresh_role"):
            restore()
        self.assertFalse(restored.exists() or pending.exists())
        existing.unlink()
        with patch.object(recovery, "linked", side_effect=OSError("interrupted")):
            with self.assertRaises(OSError):
                restore()
        self.assertIs(record(pending)["ready"], False)
        with self.assertRaisesRegex(Blocked, "recovery_incomplete"):
            recovery.reconcile(other)
        restored.rmdir()
        self.assertEqual(restore()["status"], "reconciliation_required")
        self.assertEqual(restored.stat().st_mode & 0o777, 0o700)
        self.assertEqual(list(restored.iterdir()), [])
        self.assertFalse(cycle.connected(other))
        restored.rmdir()
        with patch.object(recovery, "bridge", return_value={"status": "reconciled"}) as bridge:
            with self.assertRaisesRegex(Blocked, "witness_unavailable"):
                recovery.reconcile(other)
            bridge.assert_not_called()
            self.assertFalse(restored.exists())
            binding = other.home / "checkpoint.json"
            previous = record(binding)
            save(binding, {**previous, "latest": "d" * 64})
            with self.assertRaisesRegex(Blocked, "checkpoint_mismatch"):
                restore()
            self.assertFalse(restored.exists())
            save(binding, previous)
            restore()
            recovery.reconcile(other)
            self.assertFalse(cycle.connected(other))
            restored.rmdir()
            with self.assertRaisesRegex(Blocked, "witness_unavailable"):
                service.enable(other, True)
            self.assertFalse(restored.exists() or cycle.connected(other))

    def test_control_intent_raw_original_and_listing_stamp_survive_interrupted_restore(self):
        change = {
            "digest": self.key,
            "revision": 1,
            "action": "pause",
            "created": 1,
            "value": 0,
            "observed": [],
        }
        raw = config.encode(change)
        sha = config.digest(raw)
        control = f"v2-control-{self.key}-{sha}.json"
        stamp = control + ".seen"
        intent = f"v2-intent-{self.key}-1.json"
        items = {
            intent: config.encode({"exchange": "e" * 64, "record": change, "sha256": sha}),
            control: raw,
            stamp: b"b" * 64,
        }
        for i, selected in enumerate(
            ((intent,), (control,), (intent, control), (intent, control, stamp))
        ):
            node, other = self.make(label=f"source-{i}"), self.make(label=f"copy-{i}")
            snapshot = self.backups / f"history-{i}"
            anchor = self.anchor.with_name(f"point-{i}")
            (node.root / "exchange.id").write_bytes(b"e" * 64)
            cache = node.root / "witness"
            cache.mkdir()
            for name in selected:
                (cache / name).write_bytes(items[name])
            cache.chmod(0o500)
            try:
                recovery.archive(node, "backup", snapshot, anchor)
            finally:
                cache.chmod(0o700)
            manifest = snapshot / "history.json"
            data = record(manifest)
            self.assertEqual(data["witness_files"], len(selected))
            if selected == (control,):
                # An older checkpoint still authenticates its named originals.
                del data["witness_files"]
                save(manifest, data)
                save(anchor, {"latest": recovery.fingerprint(manifest)[1]})
            member = snapshot / "state/witness" / selected[-1]
            member.write_bytes(b"changed")
            with self.assertRaisesRegex(Blocked, "archive_integrity"):
                recovery.archive(other, "restore", snapshot, anchor)
            self.assertFalse((other.root / "exchange.id").exists())
            self.assertFalse((other.home / "recovery.json").exists())
            member.write_bytes(items[member.name])
            original = recovery.transfer

            def interrupt(src, dest):
                if src == member:
                    raise OSError("interrupted")
                original(src, dest)

            with patch.object(recovery, "transfer", side_effect=interrupt):
                with self.assertRaises(OSError):
                    recovery.archive(other, "restore", snapshot, anchor)
            self.assertIs(record(other.home / "recovery.json")["ready"], False)
            with self.assertRaisesRegex(Blocked, "reconciliation_required"):
                service.enable(other, True)
            recovery.archive(other, "restore", snapshot, anchor)
            restored = other.root / "witness"
            self.assertEqual(
                {p.name: p.read_bytes() for p in restored.iterdir()},
                {name: items[name] for name in selected},
            )
            (restored / member.name).unlink()
            with patch.object(recovery, "bridge") as bridge:
                with self.assertRaisesRegex(Blocked, "restored_history_changed"):
                    recovery.reconcile(other)
                bridge.assert_not_called()
            self.assertTrue((other.home / "recovery.json").exists())

    def primary_history(self, node, journal="delete"):
        path = node.projection / "research-v2/requests.sqlite"
        with closing(sqlite3.connect(path)) as db, db:
            self.assertEqual(
                db.execute("PRAGMA journal_mode=" + journal).fetchone(), (journal,)
            )
            db.executescript((ROOT / "finance/sql/research-requests.sql").read_text())
            db.execute(
                "INSERT INTO requests VALUES(?, 'study', 1, 'synthetic-plan', 10)",
                (self.key,),
            )
            db.execute("INSERT INTO controls VALUES(?, 1, 'pause', 0, 11)", (self.key,))
            db.execute("INSERT INTO summaries VALUES(?, 1, 'progress')", (self.key,))
        return path

    def sealed_rejects(self, node, anchor, *, reason="sealed_history_changed"):
        frozen = (
            anchor,
            node.home / "checkpoint.json",
            node.home / accounting.CHECKPOINT_HISTORY,
        )
        before = [p.read_bytes() for p in frozen]
        next_target = self.backups / "never"
        with patch.object(service, "qualify") as qualify:
            with self.assertRaisesRegex(Blocked, reason):
                service.enable(node, True)
            qualify.assert_not_called()
        with self.assertRaisesRegex(Blocked, reason):
            recovery.resume(node, commit=True)
        with self.assertRaisesRegex(Blocked, reason):
            recovery.archive(node, "backup", next_target, anchor)
        self.assertFalse(next_target.exists())
        self.assertFalse((node.home / "backup.json").exists())
        self.assertFalse(cycle.connected(node))
        self.assertEqual([p.read_bytes() for p in frozen], before)

    def test_sealed_registry_rejects_rollback_and_accepts_appends_and_summary_refresh(
        self,
    ):
        for journal in ("delete", "wal"):
            node = self.make("publisher", journal)
            path = self.primary_history(node, journal)
            anchor = self.anchor.with_name(journal)
            cold = self.backups / journal
            recovery.archive(node, "backup", cold, anchor)
            self.assertNotIn(b"synthetic-plan", (cold / "history.json").read_bytes())
            with (
                closing(sqlite3.connect(path)) as db,
                closing(sqlite3.connect(":memory:")) as saved,
            ):
                db.backup(saved)
                for mutation in (
                    "DELETE FROM controls",
                    "UPDATE controls SET action='cancel'",
                    "UPDATE controls SET created=12",
                    "UPDATE requests SET canonical='changed-plan'",
                    "UPDATE requests SET research_id='other'",
                    "DELETE FROM controls; DELETE FROM summaries; DELETE FROM requests",
                    "INSERT INTO controls SELECT digest,3,'cancel',0,12 FROM requests",
                    "INSERT INTO controls SELECT digest,3,'cancel',0,13 FROM requests; "
                    "INSERT INTO controls SELECT digest,2,'resume',0,12 FROM requests",
                    "INSERT INTO controls SELECT digest,2,'resume',0,10 FROM requests",
                    "INSERT INTO controls SELECT digest,2,'cancel',0,12 FROM requests; "
                    "INSERT INTO controls SELECT digest,3,'resume',0,13 FROM requests",
                    "INSERT INTO controls VALUES('unknown',1,'cancel',0,12)",
                ):
                    with self.subTest(journal=journal, mutation=mutation), db:
                        db.executescript(mutation)
                        self.sealed_rejects(node, anchor)
                    saved.backup(db)
                with db:
                    db.execute("UPDATE summaries SET snapshot='refreshed'")
                recovery.archive(
                    node, "backup", self.backups / (journal + "-refreshed"), anchor
                )
                with db:
                    db.execute(
                        "INSERT INTO controls VALUES(?, 2, 'resume', 0, 12)",
                        (self.key,),
                    )
                    db.execute(
                        "INSERT INTO requests VALUES(?, 'study', 2, 'new', 13)",
                        ("b" * 64,),
                    )
                    db.execute("UPDATE summaries SET revision=2,snapshot='updated'")
                if journal == "wal":
                    self.assertEqual(
                        db.execute("PRAGMA wal_checkpoint(TRUNCATE)").fetchone()[0], 0
                    )
                recovery.archive(
                    node, "backup", self.backups / (journal + "-new"), anchor
                )
                saved.backup(db)
                self.sealed_rejects(node, anchor)

    def test_active_or_coordinated_role_rechecks_history_before_checkpoint_claim(self):
        node = replace(self.make("publisher"), coordination=self.mkdir("sync"))
        path = self.primary_history(node)
        cold = self.backups / "bound"
        recovery.archive(node, "backup", cold, self.anchor)
        sealed = record(self.anchor)
        with locked(node.coordination):
            with self.assertRaisesRegex(Blocked, "busy"):
                recovery.resume(node, commit=True)
            with self.assertRaisesRegex(Blocked, "busy"):
                recovery.archive(node, "backup", self.backups / "busy", self.anchor)
        with closing(sqlite3.connect(path)) as peer:
            peer.execute("BEGIN IMMEDIATE")
            with self.assertRaisesRegex(Blocked, "history_unavailable"):
                recovery.resume(node, commit=True)
            peer.rollback()

            def changed(*args, **kwargs):
                with peer:
                    peer.execute("DELETE FROM controls")

            with patch.object(service, "qualify", side_effect=changed):
                with self.assertRaisesRegex(Blocked, "sealed_history_changed"):
                    service.enable(node, True)
            self.assertFalse(cycle.connected(node))
            self.assertEqual(record(self.anchor), sealed)
            with peer:
                peer.execute(
                    "INSERT INTO controls VALUES(?,1,'pause',0,11)", (self.key,)
                )
            recovery.resume(node, commit=True)
            self.assertIn("active", record(self.anchor))
            changed()
            self.sealed_rejects(node, self.anchor)

    def test_sealed_account_and_ledger_cannot_revert_together(self):
        for role in ("worker", "evaluator"):
            node = self.make(role, role)
            ex = self.local_exchange(node)
            from fertile_finance.runtime.research.ledger import Ledger

            with closing(Ledger(ex, None)):
                pass
            if role == "evaluator":
                inbox = self.primary_history(node)
            anchor = self.anchor.with_name(role)
            marker = node.home / "account.json"
            path = node.root / "charges.sqlite"
            with (
                closing(sqlite3.connect(path)) as db,
                closing(sqlite3.connect(":memory:")) as old,
                closing(sqlite3.connect(":memory:")) as new,
            ):
                node.account(bind=True, runtime=True)
                empty = record(marker)
                db.backup(old)
                with db:
                    db.execute("INSERT INTO inputs VALUES(1, 20, 1, 19)")
                    db.execute("INSERT INTO seen VALUES('key',1)")
                    db.execute("INSERT INTO checks VALUES(1,'key',1,2,'ok')")
                    for attempt, check_id in ((None, 1), ("id", None)):
                        proof = accounting.digest(accounting.encode([attempt, check_id, "key", 1, "cpu", 30]))
                        db.execute("INSERT INTO reservations VALUES(?,?,30,?)", (attempt, check_id, proof))
                    db.execute(
                        "INSERT INTO charges VALUES('id','key',1,'cpu',10,'pending_acceptance',0,'e',10,0)"
                    )
                    db.execute(
                        "INSERT INTO outbox VALUES(1,'key','pending',x'1234','hash',0,0,0,'research')"
                    )
                    if role == "evaluator":
                        db.execute("INSERT INTO reveals VALUES('r','c','test','1','2')")
                node.account(bind=True, runtime=True)
                latest = record(marker)
                db.backup(new)
                recovery.archive(node, "backup", self.backups / role, anchor)
                old.backup(db)
                self.sealed_rejects(node, anchor, reason="account_changed")
                save(marker, empty)
                node.account(runtime=True, strict=True)
                self.sealed_rejects(node, anchor)
                new.backup(db)
                save(marker, latest)
                # A matching local marker still cannot replace any immutable record.
                for table in accounting.HISTORY:
                    if table == "reveals" and role != "evaluator":
                        continue
                    with self.subTest(role=role, table=table):
                        with db:
                            db.execute(f"DELETE FROM {table}")
                        save(marker, empty)
                        node.account(bind=True, runtime=True)
                        self.sealed_rejects(node, anchor)
                        new.backup(db)
                        save(marker, latest)
                if role == "evaluator":
                    with closing(sqlite3.connect(inbox)) as registry, registry:
                        registry.execute("DELETE FROM controls")
                    self.sealed_rejects(node, anchor)
                    with closing(sqlite3.connect(inbox)) as registry, registry:
                        registry.execute(
                            "INSERT INTO controls VALUES(?,1,'pause',0,11)", (self.key,)
                        )
                # Legitimate retry and settlement need no additional cost or reveal.
                for step, update in (
                    ("retry", "UPDATE outbox SET failures=1,after=14"),
                    (
                        "settled",
                        "UPDATE outbox SET sent=1; UPDATE charges SET state='accepted'",
                    ),
                ):
                    with db:
                        db.executescript(update)
                    progress = accounting.validate(
                        path, record(marker), runtime=True, writing=True
                    )
                    save(marker, {**record(marker), **progress})
                    recovery.archive(
                        node, "backup", self.backups / (role + step), anchor
                    )
                    self.assertEqual(
                        db.execute("SELECT count(*) FROM charges").fetchone(), (1,)
                    )
                new.backup(db)
                save(marker, latest)
                self.sealed_rejects(node, anchor)

    def test_checkpoint_lock_survives_seal_and_legacy_history_does_not_self_upgrade(
        self,
    ):
        node = self.make("publisher")
        path = self.primary_history(node, "wal")
        cold = self.backups / "first"
        target = self.make("publisher", "other")
        attempts = []

        def check_locked(name, value):
            if name == self.anchor:
                with closing(sqlite3.connect(path, timeout=0)) as writer:
                    with self.assertRaisesRegex(sqlite3.OperationalError, "locked"):
                        writer.execute("BEGIN IMMEDIATE")
                attempts.append("seal")
                if len(attempts) == 1:
                    raise InterruptedError
            save(name, value)

        with patch.object(recovery, "save", side_effect=check_locked):
            with self.assertRaises(InterruptedError):
                recovery.archive(node, "backup", cold, self.anchor)
            self.assertTrue((node.home / "backup.json").exists())
            self.assertFalse(self.anchor.exists())
            with self.assertRaisesRegex(Blocked, "backup_in_progress"):
                recovery.resume(node, commit=True)
            recovery.archive(node, "backup", cold, self.anchor)
            recovery.resume(node, commit=True)
        self.assertEqual(len(attempts), 3)
        newest = self.backups / "new"
        recovery.archive(node, "backup", newest, self.anchor)
        manifest = newest / "history.json"
        history = record(manifest)
        del history["database_history"]
        save(manifest, history)
        legacy = {"latest": recovery.fingerprint(manifest)[1]}
        save(self.anchor, legacy)
        save(node.home / accounting.CHECKPOINT_HISTORY, history)
        save(
            node.home / "checkpoint.json",
            {**record(node.home / "checkpoint.json"), **legacy},
        )
        self.sealed_rejects(node, self.anchor, reason="checkpoint_history_required")
        with self.assertRaisesRegex(Blocked, "checkpoint_history_required"):
            recovery.archive(target, "restore", newest, self.anchor)
        self.assertFalse((target.home / "recovery.json").exists())
        self.assertFalse((target.projection / "research-v2/requests.sqlite").exists())

    def test_sealed_history_survives_an_unclean_exit_with_committed_wal(self):
        node = self.make("publisher")
        path = self.primary_history(node, "wal")
        old = self.backups / "first"
        recovery.archive(node, "backup", old, self.anchor)
        saved = record(self.anchor)
        subprocess.run(
            [
                sys.executable,
                "-I",
                "-B",
                "-c",
                "import os, sqlite3, sys\n"
                "with sqlite3.connect(sys.argv[1]) as db:\n"
                "    db.execute(\"INSERT INTO controls SELECT digest,2,'cancel',0,12 FROM requests\")\n"
                "os._exit(0)",
                path,
            ],
            check=True,
        )
        wal = path.with_name(path.name + "-wal")
        self.assertGreater(wal.stat().st_size, 0)
        raw = (path.read_bytes(), wal.read_bytes())
        latest = self.backups / "latest"

        def interrupted(name, value):
            if name == self.anchor:
                raise InterruptedError
            save(name, value)

        with (
            patch.object(recovery, "save", side_effect=interrupted),
            self.assertRaises(InterruptedError),
        ):
            recovery.archive(node, "backup", latest, self.anchor)
        self.assertEqual(record(self.anchor), saved)
        self.assertEqual((path.read_bytes(), wal.read_bytes()), raw)
        recovery.archive(node, "backup", latest, self.anchor)
        self.assertNotEqual(record(self.anchor), saved)
        target = self.make("publisher", "recovered")
        recovery.archive(target, "restore", latest, self.anchor)
        with closing(
            sqlite3.connect(target.projection / "research-v2/requests.sqlite")
        ) as restored:
            self.assertEqual(
                restored.execute(
                    "SELECT revision,action FROM controls ORDER BY revision"
                ).fetchall(),
                [(1, "pause"), (2, "cancel")],
            )

    def test_coordinated_roles_can_stop_but_not_claim_or_restore_during_seal(self):
        ctx = multiprocessing.get_context("fork")
        common = self.mkdir("common-seal")
        owner = replace(self.make("publisher", "owner"), coordination=common)
        evaluator = replace(self.replica("original"), coordination=common)
        replacement = replace(self.replica("replacement"), coordination=common)
        self.primary_history(owner)
        self.primary_history(evaluator)
        anchor = self.mkdir("independent-seal") / "latest"
        cold = self.backups / "evaluator"
        recovery.archive(evaluator, "backup", cold, anchor)
        sealed = anchor.read_bytes()
        blocked, release = ctx.Event(), ctx.Event()

        def publishing():
            def pause(path, value):
                if path == self.anchor:
                    blocked.set()
                    if not release.wait(timeout=12):
                        os._exit(81)
                save(path, value)

            with patch.object(recovery, "save", side_effect=pause):
                recovery.archive(owner, "backup", self.backups / "owner", self.anchor)

        child = ctx.Process(target=publishing)
        child.start()
        try:
            self.assertTrue(blocked.wait(timeout=6))
            self.assertEqual(service.stop(evaluator)["status"], "stopped")
            with self.assertRaisesRegex(Blocked, "busy"):
                recovery.resume(evaluator, commit=True)
            with self.assertRaisesRegex(Blocked, "busy"):
                recovery.archive(replacement, "restore", cold, anchor)
            self.assertFalse((replacement.home / "recovery.json").exists())
            self.assertFalse(
                (replacement.projection / "research-v2/requests.sqlite").exists()
            )
            self.assertEqual(anchor.read_bytes(), sealed)
        finally:
            release.set()
            child.join(timeout=12)
        self.assertEqual(child.exitcode, 0)
        recovery.archive(replacement, "restore", cold, anchor)
        self.assertTrue((replacement.home / "recovery.json").exists())
        self.assertFalse(cycle.connected(replacement))

    def test_unbound_observer_check_never_creates_accounts_or_permissions(self):
        node = self.make("observer")
        (node.root / "observations").write_bytes(b"observation")
        for grant in node.grants.iterdir():
            grant.unlink()
        recovery.archive(node, "backup", self.backups / "observations", self.anchor)
        original = self.anchor.read_bytes()
        recovery.resume(node)
        self.assertEqual(self.anchor.read_bytes(), original)
        self.assertEqual(list(node.grants.iterdir()), [])
        self.assertFalse(cycle.connected(node))
        for path in (
            node.home / "account.json",
            node.root / ".account",
            node.root / "exchange.id",
            node.root / "charges.sqlite",
        ):
            self.assertFalse(path.exists())

    def crash_database(self, path, statement, *, commit=False):
        # Spill dirty pages in DELETE mode, or leave committed WAL frames.
        subprocess.run(
            [
                sys.executable,
                "-I",
                "-B",
                "-c",
                "import os,sqlite3,sys\n"
                "db=sqlite3.connect(sys.argv[1])\n"
                "db.execute('PRAGMA cache_size=2')\n"
                "db.execute('BEGIN IMMEDIATE')\n"
                "db.execute(sys.argv[2])\n"
                "if sys.argv[3]=='commit': db.commit()\n"
                "os._exit(0)",
                path,
                statement,
                "commit" if commit else "abandon",
            ],
            check=True,
        )

    def test_hot_delete_journal_is_recovered_before_first_inbox_or_account_seal(self):
        for worker in (False, True):
            with self.subTest(worker=worker):
                if worker:
                    role = self.bound_worker("bound")
                    path = role.root / "charges.sqlite"
                    statement = "INSERT INTO development_cache VALUES(printf('%.*c',180000,'x'),3,4)"
                    query = "SELECT count(*) FROM development_cache"
                else:
                    role = self.make("publisher")
                    path = self.primary_history(role)
                    statement = (
                        "UPDATE summaries SET snapshot=printf('%.*c',180000,'x')"
                    )
                    query = "SELECT snapshot FROM summaries"
                with closing(sqlite3.connect(path)) as db:
                    self.assertEqual(
                        db.execute("PRAGMA journal_mode=DELETE").fetchone(), ("delete",)
                    )
                    expected = db.execute(query).fetchall()
                self.crash_database(path, statement)
                journal = path.with_name(path.name + "-journal")
                self.assertGreater(journal.stat().st_size, 512)
                self.assertNotEqual(journal.read_bytes()[:8], bytes(8))
                destination = self.backups / role.role
                result = recovery.archive(
                    role, "backup", destination, self.anchor.with_name(role.role)
                )
                self.assertEqual(result["status"], "backed_up")
                self.assertFalse((role.home / "backup.json").exists())
                self.assertFalse(journal.exists())
                with closing(sqlite3.connect(path)) as db:
                    self.assertEqual(db.execute(query).fetchall(), expected)
                if worker:
                    role.account(runtime=True, strict=True)

    def interrupted_seal(self, node, latest, anchor):
        def crash(name, value):
            if name == anchor:
                raise InterruptedError
            save(name, value)

        saved = anchor.read_bytes()
        with (
            patch.object(recovery, "save", side_effect=crash),
            self.assertRaises(InterruptedError),
        ):
            recovery.archive(node, "backup", latest, anchor)
        self.assertEqual(anchor.read_bytes(), saved)
        self.assertTrue((node.home / "backup.json").exists())

    def test_retry_compares_rows_after_query_checkpoint_or_mode_change(self):
        for operation in ("select", "truncate", "delete"):
            with self.subTest(operation=operation):
                node = self.make("publisher", operation)
                path = self.primary_history(node, "wal")
                anchor = self.anchor.with_name(operation)
                current = self.backups / operation
                recovery.archive(
                    node, "backup", self.backups / (operation + "-old"), anchor
                )
                self.crash_database(
                    path,
                    "INSERT INTO controls SELECT digest,2,'cancel',0,12 FROM requests",
                    commit=True,
                )
                self.assertGreater(path.with_name(path.name + "-wal").stat().st_size, 0)
                self.interrupted_seal(node, current, anchor)
                saved = anchor.read_bytes()
                with closing(sqlite3.connect(path)) as db:
                    self.assertEqual(
                        db.execute("SELECT count(*) FROM controls").fetchone(), (2,)
                    )
                    if operation == "truncate":
                        self.assertEqual(
                            db.execute("PRAGMA wal_checkpoint(TRUNCATE)").fetchone()[0],
                            0,
                        )
                    if operation == "delete":
                        self.assertEqual(
                            db.execute("PRAGMA journal_mode=DELETE").fetchone(),
                            ("delete",),
                        )
                result = recovery.archive(node, "backup", current, anchor)
                self.assertEqual(result["status"], "backed_up")
                self.assertNotEqual(anchor.read_bytes(), saved)
                self.assertFalse((node.home / "backup.json").exists())

    def test_retry_needs_the_original_files_and_all_committed_state(self):
        node = self.make("publisher")
        path = self.primary_history(node)
        with closing(sqlite3.connect(path)) as db:
            db.executescript("""
                CREATE TABLE tracking(id INTEGER PRIMARY KEY AUTOINCREMENT, value);
                CREATE TABLE extra(k TEXT PRIMARY KEY, tag BLOB) WITHOUT ROWID;
            """)
            with db:
                db.execute("INSERT INTO tracking(value) VALUES(?)", (1,))
                db.execute(
                    "INSERT INTO extra VALUES(?,?)", ("synthetic", bytes((0, 18)))
                )
                db.execute("ANALYZE")
        recovery.archive(node, "backup", self.backups / "first", self.anchor)
        saved = self.anchor.read_bytes()
        latest = self.backups / "latest"
        self.interrupted_seal(node, latest, self.anchor)
        pending = node.home / "backup.json"
        original = record(pending)

        def refused(reason="backup_source_changed"):
            intent = pending.read_bytes()
            with self.assertRaisesRegex(Blocked, reason):
                recovery.archive(node, "backup", latest, self.anchor)
            self.assertEqual(self.anchor.read_bytes(), saved)
            self.assertEqual(pending.read_bytes(), intent)
            self.assertFalse(cycle.connected(node))

        with (
            closing(sqlite3.connect(path)) as db,
            closing(sqlite3.connect(":memory:")) as baseline,
        ):
            db.backup(baseline)
            for mutation in (
                "INSERT INTO controls SELECT digest,2,'cancel',0,12 FROM requests",
                "UPDATE summaries SET snapshot='progress2'",
                "DELETE FROM summaries",
                "INSERT INTO tracking(value) VALUES(1); DELETE FROM tracking WHERE id=2",
                "UPDATE tracking SET value=1.0",
                "UPDATE sqlite_stat1 SET stat=stat || ' unordered'",
                "UPDATE extra SET tag=x'0013'",
                "ALTER TABLE extra ADD COLUMN another TEXT",
                "PRAGMA user_version=42",
            ):
                with self.subTest(mutation=mutation):
                    db.executescript(mutation)
                    refused()
                    baseline.backup(db)
        kept = path.with_name("kept.sqlite")
        path.rename(kept)
        refused()
        shutil.copy2(kept, path)
        self.assertNotEqual(path.stat().st_ino, kept.stat().st_ino)
        self.assertEqual(path.read_bytes(), kept.read_bytes())
        refused()
        kept.replace(path)
        save(pending, {**original, "source": "f" * 64})
        refused("backup_history_required")
        save(pending, original)
        copy = latest / "inbox/requests.sqlite"
        exact = copy.read_bytes()
        copy.write_bytes(exact + bytes(1))
        refused("archive_integrity")
        copy.write_bytes(exact)
        self.assertEqual(
            recovery.archive(node, "backup", latest, self.anchor)["status"], "backed_up"
        )

    def test_same_bytes_at_a_new_inode_cannot_enter_the_backup_intent(self):
        node = self.make("publisher")
        path = self.primary_history(node)
        original = path.with_name("original")
        recovery.archive(node, "backup", self.backups / "prior", self.anchor)
        saved = self.anchor.read_bytes()
        latest = self.backups / "latest"
        copy = recovery.database

        def swap(*args):
            result = copy(*args)
            path.rename(original)
            subprocess.run(
                [
                    sys.executable,
                    "-I",
                    "-B",
                    "-c",
                    "import shutil,sys;shutil.copy2(sys.argv[1],sys.argv[2])",
                    original,
                    path,
                ],
                check=True,
            )
            return result

        with patch.object(recovery, "database", side_effect=swap):
            with self.assertRaisesRegex(Blocked, "backup_source_changed"):
                recovery.archive(node, "backup", latest, self.anchor)
        self.assertEqual(path.read_bytes(), original.read_bytes())
        self.assertNotEqual(path.stat().st_ino, original.stat().st_ino)
        self.assertEqual(saved, self.anchor.read_bytes())
        self.assertFalse((node.home / "backup.json").exists())
        self.assertFalse(latest.exists())
        original.replace(path)
        recovery.archive(node, "backup", latest, self.anchor)

    def test_retry_reserves_both_databases_and_checks_cache_and_account_changes(self):
        node = self.make("evaluator")
        inbox = self.primary_history(node)
        exchange = self.local_exchange(node)
        from fertile_finance.runtime.research.ledger import Ledger

        ledger = node.root / "charges.sqlite"
        with closing(Ledger(exchange, None)) as instance, instance.db:
            instance.db.execute("INSERT INTO inputs VALUES(1,20,1,19)")
        node.account(bind=True, runtime=True)
        first, latest = self.backups / "old", self.backups / "next"
        recovery.archive(node, "backup", first, self.anchor)
        prior = self.anchor.read_bytes()
        events = []

        def write(name, value):
            if name in {node.home / "backup.json", self.anchor}:
                # A different process avoids SQLite's in-process mutexes.
                for path in (inbox, ledger):
                    subprocess.run(
                        [
                            sys.executable,
                            "-I",
                            "-B",
                            "-c",
                            "import sqlite3,sys\n"
                            "db=sqlite3.connect(sys.argv[1],timeout=0)\n"
                            "try: db.execute('BEGIN IMMEDIATE')\n"
                            "except sqlite3.OperationalError as e:\n"
                            "    assert e.sqlite_errorcode==sqlite3.SQLITE_BUSY\n"
                            "else: raise AssertionError\n"
                            "finally: db.close()",
                            path,
                        ],
                        check=True,
                    )
                events.append(name)
                if name == self.anchor and len(events) == 2:
                    raise InterruptedError
            save(name, value)

        with patch.object(recovery, "save", side_effect=write):
            with self.assertRaises(InterruptedError):
                recovery.archive(node, "backup", latest, self.anchor)
            with closing(sqlite3.connect(ledger)) as db:
                for addition, undo in (
                    (
                        "INSERT INTO development_cache VALUES('temporary',5,2)",
                        "DELETE FROM development_cache",
                    ),
                    (
                        "INSERT INTO inputs VALUES(2,10,3,4)",
                        "DELETE FROM inputs WHERE id=2",
                    ),
                ):
                    with db:
                        db.execute(addition)
                    with self.assertRaisesRegex(Blocked, "backup_source_changed"):
                        recovery.archive(node, "backup", latest, self.anchor)
                    self.assertTrue((node.home / "backup.json").exists())
                    self.assertEqual(prior, self.anchor.read_bytes())
                    with db:
                        db.execute(undo)
            self.assertEqual(
                recovery.archive(node, "backup", latest, self.anchor)["status"],
                "backed_up",
            )
        self.assertEqual(events, [node.home / "backup.json", self.anchor, self.anchor])

    def test_checkpointed_history_backup_restores_only_to_an_empty_role(self):
        role = self.make("evaluator")
        self.local_exchange(role)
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
            copied,
            {
                "state/charges.sqlite",
                "state/exchange.id",
                "state/observations",
                "inbox/requests.sqlite",
            },
        )
        target = self.make("evaluator", "replacement")
        with self.assertRaisesRegex(Blocked, "checkpoint_mismatch"):
            recovery.archive(target, "restore", first, self.anchor)
        with self.assertRaisesRegex(Blocked, "fresh_role"):
            recovery.archive(role, "restore", second, self.anchor)
        recovery.archive(target, "restore", second, self.anchor)
        self.assertTrue((target.root / "witness").is_dir())
        self.assertEqual(list((target.root / "witness").iterdir()), [])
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

    def allow(self, node, **extra):
        save(
            node.signals,
            {
                "schema": "research-signals.v1",
                "observed": int(time.time()),
                "clock_error": 0,
                "user_active": False,
                "protected": False,
                "fresh": True,
                "authorized": True,
                "backlog": 0,
                "decision_ms": 0,
                "feed_age_ms": 0,
                **extra,
            },
        )

    def test_timer_revocation_disarms_without_claiming_checkpoint(self):
        node = self.bound_worker("armed")
        recovery.archive(node, "backup", self.backups / "timer", self.anchor)
        before = self.anchor.read_bytes()
        calls = []

        def manager(action, *args):
            calls.append(action)
            if action == "enable":
                self.allow(node, authorized=False)

        with (
            patch.object(Path, "home", return_value=self.mkdir("timer-user")),
            patch.object(service, "systemctl", side_effect=manager),
            patch.object(cycle, "bridge"),
            self.assertRaisesRegex(Blocked, "permission"),
        ):
            service.enable(node, False)
        self.assertEqual(calls, ["daemon-reload", "enable", "disable", "stop"])
        self.assertFalse(cycle.connected(node))
        self.assertEqual(self.anchor.read_bytes(), before)

    def test_revocation_during_activation_preserves_cold_point(self):
        for stage in ("connect", "history", "grant"):
            with self.subTest(stage=stage):
                node = self.bound_worker(stage)
                anchor = self.anchor.with_name(stage)
                recovery.archive(node, "backup", self.backups / stage, anchor)
                cold = anchor.read_bytes()
                verify = recovery.verify_history
                connected = False

                def probe(role, operation, *args, **kwargs):
                    nonlocal connected
                    if operation == "connect":
                        connected = True
                        if stage == "connect":
                            self.allow(role, authorized=False)
                        if stage == "grant":
                            (role.grants / (self.key + ".json")).unlink()

                def scan(*args, **kwargs):
                    result = verify(*args, **kwargs)
                    if connected and stage == "history":
                        self.allow(node, authorized=False)
                    return result

                with (
                    patch.object(cycle, "bridge", side_effect=probe),
                    patch.object(recovery, "verify_history", side_effect=scan),
                    self.assertRaisesRegex(Blocked, "missing_grant|permission"),
                ):
                    service.enable(node, True)
                self.assertTrue(connected)
                self.assertFalse(cycle.connected(node))
                self.assertEqual(anchor.read_bytes(), cold)

    def test_cold_wal_receipt_uses_rollback_mode_before_spending(self):
        self.check_delivery_retry("wal")

    def test_no_reconciliation_from_checkpoint_time_alone(self):
        node = self.bound_worker("legacy")
        accounting.begin(node, self.key)
        path = node.root / "charges.sqlite"
        pending = node.home / "accounting.json"
        intent = accounting.interrupted(node)
        with closing(sqlite3.connect(path)) as db:
            self.assertEqual(db.execute("PRAGMA journal_mode=WAL").fetchone(), ("wal",))
            with db:
                db.execute("INSERT INTO inputs(reserved,started) VALUES(1,1)")
        with self.assertRaisesRegex(Blocked, "account_changed"):
            accounting.audit(node, intent)
        save(pending, {**intent, "schema": "research-accounting.v2"})
        with closing(sqlite3.connect(path)) as db:
            self.assertEqual(db.execute("PRAGMA journal_mode=DELETE").fetchone(), ("delete",))
        with self.assertRaisesRegex(Blocked, "account_unsealed"):
            accounting.audit(node, accounting.interrupted(node))
        self.assertTrue(pending.exists())

    def test_unmetered_check_retains_first_limit_across_backup(self):
        node = self.bound_worker("budget")
        from fertile_finance.runtime.research.ledger import Ledger, reservation_usage

        from fertile_finance.runtime.research.exchange import Exchange
        from fertile_finance.runtime.research.storage import Local

        ex = Exchange.connect(Local(node.root), node.drive, None)
        with closing(Ledger(ex, None)) as ledger, ledger.db:
            ledger.start_check(self.key, 31)
        node.account(bind=True, runtime=True)
        destination = self.backups / "verified"
        recovery.archive(node, "backup", destination, self.anchor)
        with accounting.readonly(destination / "state/charges.sqlite") as db:
            self.assertEqual(reservation_usage(db, require_all=True), (31000, 0))
        recovery.resume(node, commit=True)
        accounting.begin(node, self.key)
        with closing(sqlite3.connect(node.root / "charges.sqlite")) as db, db:
            db.execute("UPDATE reservations SET seconds=5")
        with self.assertRaisesRegex(Blocked, "account_changed"):
            accounting.audit(node, accounting.interrupted(node))
        self.assertTrue((node.home / "accounting.json").exists())

    def test_flush_deadline_follows_real_first_failure_and_clock_changes(self):
        node, ex, manifest, job = self.queued_exchange("cross-second")
        from fertile_finance.runtime.research.events import Event
        from fertile_finance.runtime.research.ledger import Ledger

        now = int(time.time())
        with closing(Ledger(ex, None)) as ledger:
            ledger.event(self.key, Event.claim(job, "b" * 32, 0, now, 30, "cpu"))
            while int(time.time()) == now:
                time.sleep(0.01)
            with patch.object(ex.outputs, "put", side_effect=OSError("offline")):
                self.assertFalse(ledger.flush(manifest, now))
            due = ledger.db.execute("SELECT after FROM outbox").fetchone()[0]
            self.assertGreaterEqual(due, now + 3)
            for clock in (now - 1, due - 1):
                with patch.object(time, "time", return_value=clock):
                    self.assertFalse(ledger.flush(manifest, now))
            with patch.object(time, "time", return_value=due):
                self.assertTrue(ledger.flush(manifest, now))

    def test_startup_interruption_does_not_commit_activation(self):
        node = self.make()
        with patch.object(service, "qualify"):
            with self.assertRaisesRegex(Blocked, "stopping"):
                service.enable(node, True, interrupted=lambda: True)
        self.assertFalse(cycle.connected(node))

    def test_business_denial_stops_even_the_write_challenge(self):
        node = self.make()
        self.allow(node, authorized=False)
        with patch.object(cycle, "bridge") as bridge:
            for action in (
                lambda: cycle.qualify(node, online=True),
                lambda: service.enable(node, True),
            ):
                with self.assertRaisesRegex(Blocked, "permission"):
                    action()
            self.assertEqual(
                [call.args[1] for call in bridge.call_args_list], ["runtime", "runtime"]
            )
            self.assertFalse(cycle.connected(node))
            self.allow(node, user_active=True)
            self.assertEqual(cycle.qualify(node)["work_deferred"], "user_active")

    def test_health_warmup_is_independent_of_backoff(self):
        # Use Finance's real persisted observation gate with synthetic time.
        sys.path.insert(0, str(ROOT / "finance/python"))
        self.addCleanup(sys.path.pop, 0)
        from fertile_finance.runtime.research.resources import (
            Monitor,
            fixture_policy,
            fixture_sample,
            record as record_sample,
        )
        from fertile_finance.runtime.research.storage import Local

        node = self.make(ready=False)
        now = int(time.time())
        self.grant(node, expires_at=now + 86400)
        save(node.policy, asdict(replace(fixture_policy(), healthy_samples=2, max_sample_age=60)))
        save(
            node.home / "enabled.json",
            {"enabled": True, "exchange": cycle.connection(node, self.ids)},
        )
        state = Local(node.root)

        def command(role, op, *args, **kwargs):
            if op == "measure":
                latest = fixture_sample(now)
                save(role.root / "sample.json", asdict(latest))
                record_sample(state, latest)
                return {"status": "observed"}
            self.assertEqual(op, "worker")
            return {"outcomes": {"accepted": 1}}

        def gate(role, op, *args, **kwargs):
            self.assertEqual(op, "gate")
            return asdict(
                Monitor(state, role.policy, role.root / "sample.json", isolated=False).check()
            )

        with (
            patch.object(cycle, "bridge", side_effect=gate),
            patch.object(cycle, "finance", side_effect=command),
            patch.object(time, "time", side_effect=lambda: now),
        ):
            for delay in (15, 30, 60):
                status = cycle.cycle(node)
                self.assertEqual(status["reason"], "signals_missing")
                self.assertEqual(status["next_attempt"], now + delay)
                now += delay
            self.allow(node)
            warm = cycle.cycle(node)
            self.assertEqual(
                (warm["status"], warm["failures"], warm["next_attempt"]), ("warming", 0, now + 15)
            )
            self.assertEqual(record(node.home / "queue.json")["pending"][self.key]["failures"], 0)
            now += 15
            self.allow(node)
            self.assertEqual(cycle.cycle(load(node.home))["status"], "accepted")
            # A fresh, stricter window cannot span two 15-second timer turns.
            now += 120
            save(
                node.policy, asdict(replace(fixture_policy(), healthy_samples=2, max_sample_age=5))
            )
            self.allow(node)

            def advance(_):
                nonlocal now
                now += 1
                self.allow(node)

            with patch.object(time, "sleep", side_effect=advance):
                self.assertEqual(cycle.cycle(node)["status"], "accepted")

    def test_status_includes_early_installation_failure_but_stop_still_works(self):
        node = self.make()
        save(
            node.home / "enabled.json",
            {"enabled": True, "mode": "foreground", "exchange": cycle.connection(node, self.ids)},
        )
        save(node.home / "status.json", {"status": "accepted", "reason": None, "last_success": 123})
        self.binary.write_text("different")
        for action in ("tick", "status"):
            result = subprocess.run(
                [sys.executable, "-I", "-B", service.__file__, action, "--home", node.home],
                capture_output=True,
                timeout=10,
            )
            self.assertEqual(result.returncode, 2)
            self.assertEqual(json.loads(result.stdout)["reason"], "installation_changed")
        self.assertEqual(service.report(node)["last_success"], 123)
        self.binary.unlink()
        self.binary.symlink_to(sys.executable)
        self.assertEqual(
            service.execute(service.arguments().parse_args(["stop", "--home", str(node.home)]))[
                "status"
            ],
            "stopped",
        )

    def test_grandchild_cannot_upload_after_controller_death(self):
        node = self.make()
        save(node.home / "enabled.json", {"enabled": True, "mode": "foreground"})
        # Synthetic transfer ignores SIGTERM. The guardian must still reap it
        # before stop returns, even after its scheduler is killed.
        transfer = """
import os, signal, time
from pathlib import Path
signal.signal(signal.SIGTERM, signal.SIG_IGN)
Path('starting').write_text(str(os.getpid()))
Path('starting').rename('started')
for _ in range(500):
    if Path('resume').exists():
        Path('uploaded').touch()
        break
    time.sleep(0.02)
"""
        engine = """
import subprocess, sys
subprocess.run([sys.executable, '-I', '-B', '-c', sys.argv[1]],check=True)
"""
        controller = """
import os, sys
from pathlib import Path
from types import SimpleNamespace
sys.path.insert(0,sys.argv[1])
from research_cycle import invoke
invoke(SimpleNamespace(home=Path.cwd()),([sys.executable, '-I', '-B', '-c', *sys.argv[2:]],{'PATH':os.defpath}),timeout=20,stop=lambda:False)
"""
        with subprocess.Popen(
            [sys.executable, "-I", "-B", "-c", controller, str(ROOT / "scripts"), engine, transfer],
            cwd=node.home,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        ) as parent:
            ready = node.home / "started"
            try:
                until = time.monotonic() + 7
                while not ready.exists() and time.monotonic() < until:
                    time.sleep(0.05)
                self.assertTrue(ready.exists())
                pid = int(ready.read_text())
            finally:
                parent.kill()
                parent.wait(timeout=4)
        self.assertEqual(service.stop(node)["status"], "stopped")
        (node.home / "resume").touch()
        with self.assertRaises(ProcessLookupError):
            os.kill(pid, 0)
        self.assertFalse((node.home / "uploaded").exists())
        with locked(node.home / "active"):
            self.assertFalse(cycle.connected(node))

    def test_slow_summary_cannot_block_stops(self):
        node = replace(self.make("publisher"), coordination=self.mkdir("common"))
        (node.registry / "research-v2/requests.sqlite").touch()
        with (
            locked(node.coordination),
            patch.object(
                cycle, "finance", side_effect=[{"stops": "synchronized"}, {"items": []}]
            ) as commands,
        ):
            state = {}
            self.assertIsNone(cycle.select(node, self.ids, state, lambda: False))
            self.assertIn("--stops-only", commands.call_args_list[0].args)
            self.assertIn("last_controls", state)

    def test_spent_checkpoint_cannot_refund_local_charges_or_fork(self):
        original, restored = self.make(), self.make(label="restored")
        self.local_exchange(original)
        db = original.root / "charges.sqlite"
        with closing(sqlite3.connect(db)) as handle, handle:
            handle.execute("CREATE TABLE charges(id INTEGER)")
            handle.execute("INSERT INTO charges VALUES (1)")
        original.account(bind=True)
        old, newest = self.backups / "first", self.backups / "latest"
        recovery.archive(original, "backup", old, self.anchor)
        recovery.archive(restored, "restore", old, self.anchor)
        moved = original.home / "checkpoint.json"
        moved.rename(original.home / "missing")
        with self.assertRaisesRegex(Blocked, "checkpoint_mismatch"):
            service.enable(original, True)
        (original.home / "missing").rename(moved)
        with patch.object(service, "qualify"):
            service.enable(original, True)
        with closing(sqlite3.connect(db)) as handle, handle:
            handle.execute("INSERT INTO charges VALUES (2)")
        service.stop(original)
        with self.assertRaisesRegex(Blocked, "checkpoint_mismatch"):
            recovery.reconcile(restored)
        another = self.make(label="replacement")
        with self.assertRaisesRegex(Blocked, "checkpoint_mismatch"):
            recovery.archive(another, "restore", old, self.anchor)
        recovery.archive(original, "backup", newest, self.anchor)
        recovery.archive(another, "restore", newest, self.anchor)
        with patch.object(recovery, "bridge", return_value={"status": "reconciled"}):
            recovery.reconcile(another)
        with closing(sqlite3.connect(another.root / "charges.sqlite")) as handle:
            self.assertEqual(handle.execute("SELECT count(*) FROM charges").fetchone()[0], 2)
        with patch.object(service, "qualify"):
            service.enable(another, True)
            with self.assertRaisesRegex(Blocked, "checkpoint_mismatch"):
                service.enable(original, True)

    def test_lost_or_altered_recovered_ledger_stays_blocked(self):
        original, restored = self.make(), self.make(label="replacement")
        self.local_exchange(original)
        db = original.root / "charges.sqlite"
        with closing(sqlite3.connect(db)) as handle, handle:
            handle.execute("CREATE TABLE charges(id INTEGER)")
            handle.execute("INSERT INTO charges VALUES (1)")
        snapshot = self.backups / "case"
        recovery.archive(original, "backup", snapshot, self.anchor)
        recovery.archive(restored, "restore", snapshot, self.anchor)
        ledger = restored.root / "charges.sqlite"
        pending = restored.home / "recovery.json"
        pending.rename(restored.home / "missing")
        with self.assertRaisesRegex(Blocked, "reconciliation_required"):
            service.enable(restored, True)
        (restored.home / "missing").rename(pending)
        actual = ledger.read_bytes()
        with patch.object(recovery, "bridge", return_value={"status": "reconciled"}) as bridge:
            ledger.unlink()
            with self.assertRaisesRegex(Blocked, "restored_history_changed"):
                recovery.reconcile(restored)
            self.assertTrue((restored.home / "recovery.json").exists())
            recovery.archive(restored, "restore", snapshot, self.anchor)
            ledger.write_bytes(b"replacement")
            with self.assertRaisesRegex(Blocked, "restored_history_changed"):
                recovery.reconcile(restored)
            ledger.write_bytes(actual)
            sidecar = ledger.with_name("charges.sqlite-wal")
            sidecar.touch()
            with self.assertRaisesRegex(Blocked, "restored_history_changed"):
                recovery.reconcile(restored)
            bridge.assert_not_called()
            sidecar.unlink()
            recovery.reconcile(restored)
            ledger.rename(restored.root / "lost.sqlite")
            with self.assertRaisesRegex(Blocked, "account_missing"):
                restored.locations()
            with self.assertRaisesRegex(Blocked, "restored_history_changed"):
                service.enable(restored, True)

    def test_monitor_refresh_preserves_producer_age_and_revocation(self):
        node = self.make()
        shared = self.mkdir("export")
        shared.chmod(0o2750)
        node = replace(node, signals=shared / "signals.json", signals_owner=os.getuid())
        auth = self.base / "approval.json"
        journal = self.base / "samples.jsonl"
        now = int(time.time())
        authority = {
            "schema": "research-monitor.v1",
            "profile": "development",
            "authorized": True,
            "expires_at": now + 300,
            "max_age": 60,
            "max_feed_age_ms": 90000,
        }
        save(auth, authority)
        checks = {
            key: {"state": "ok"}
            for key in (
                "healthwatch:runtime",
                "supervisor:process",
                "service:finance-api:ready",
                "service:finance-collector:ready",
            )
        }
        for name in ("finance-live-decision", "ib-gateway", "finance-accounts"):
            checks["service:" + name + ":process"] = {"state": "skipped", "detail": "disabled"}
        checks["market:fresh"] = {
            "state": "ok",
            "instrument_count": 1,
            "stale_count": 0,
            "max_age_seconds": 1,
        }
        checks["unrelated"] = {"detail": "private-synthetic-marker"}

        def observed(stamp):
            report = {
                "timestamp": datetime.fromtimestamp(stamp, timezone.utc)
                .isoformat()
                .replace("+00:00", "Z"),
                "checks": checks,
                "interval_seconds": 30,
            }
            with journal.open("a") as stream:
                stream.write(json.dumps(report) + "\n")

        with (
            patch.object(exporter, "active", return_value=False),
            patch.object(exporter, "clock_error", return_value=0),
        ):
            observed(now - 3)
            self.assertTrue(exporter.refresh(shared, auth, journal))
            first = record(observe(node, self.key, self.ids))
            self.assertEqual(first["observed"], now - 3)
            self.assertGreaterEqual(first["feed_age_ms"], 4000)
            self.assertNotIn("private-synthetic-marker", node.signals.read_text())
            observed(now)
            self.assertTrue(exporter.refresh(shared, auth, journal))
            self.assertEqual(record(observe(node, self.key, self.ids))["observed"], now)
            with patch.object(time, "time", return_value=now + 61):
                with self.assertRaisesRegex(Blocked, "signals_stale"):
                    observe(node, self.key, self.ids)
            with self.assertRaisesRegex(Blocked, "monitor_permissions"):
                observe(replace(node, signals_owner=os.getuid() + 1), self.key, self.ids)
            checks["service:finance-live-decision:process"]["state"] = "ok"
            observed(now)
            self.assertFalse(exporter.refresh(shared, auth, journal))
            with self.assertRaisesRegex(Blocked, "protection"):
                observe(node, self.key, self.ids)
            save(auth, {**authority, "authorized": False})
            self.assertFalse(exporter.refresh(shared, auth, journal))
            with self.assertRaisesRegex(Blocked, "permission"):
                observe(node, self.key, self.ids)
            node.signals.chmod(0o660)
            with self.assertRaisesRegex(Blocked, "monitor_permissions"):
                observe(node, self.key, self.ids)

    def test_same_inode_ledger_rollback_and_missing_tables_never_reopen_for_writes(
        self,
    ):
        node = self.make()
        self.allow(node)
        sys.path.insert(0, str(ROOT / "finance/python"))
        self.addCleanup(sys.path.pop, 0)
        from fertile_finance.runtime.research.ledger import Ledger
        from fertile_finance.runtime.research.exchange import Exchange
        from fertile_finance.runtime.research.storage import Local

        ledger = node.root / "charges.sqlite"
        with closing(Ledger(Exchange.connect(Local(node.root), node.drive, None), None)) as account:
            before = ledger.read_bytes()
            with account.db:
                account.db.execute(
                    "INSERT INTO charges VALUES(?,?,?,?,NULL,?,NULL,?,NULL,NULL)",
                    ("a" * 64, self.key, int(time.time()), "cpu", "claimed", "e" * 64),
                )
        node.account(bind=True)
        accepted = ledger.read_bytes()
        inode = ledger.stat().st_ino
        damaged = [b"", before]
        for statement in (
            "DROP TABLE checks",
            "UPDATE charges SET started=0",
            "UPDATE charges SET state='accepted'",
        ):
            with closing(sqlite3.connect(ledger)) as db, db:
                db.execute(statement)
            damaged.append(ledger.read_bytes())
            ledger.write_bytes(accepted)
        for image in damaged:
            ledger.write_bytes(image)
            self.assertEqual(ledger.stat().st_ino, inode)
            with self.assertRaisesRegex(Blocked, "account_changed"):
                service.enable(node, True)
            with self.assertRaisesRegex(Blocked, "account_changed"):
                research_bridge.launch(node.home, "gate", "")
            with self.assertRaisesRegex(Blocked, "account_changed"):
                recovery.archive(node, "backup", self.backups / "lost", self.anchor)
            self.assertEqual(ledger.read_bytes(), image)
            self.assertFalse(cycle.connected(node))
        ledger.write_bytes(accepted)
        node.locations()
        (node.home / "account.json").rename(node.home / "lost")
        with self.assertRaisesRegex(Blocked, "account_missing"):
            node.locations()

    def test_guardian_loss_reaps_transfers_before_stop_and_restart(self):
        self.check_supervisor_loss("guardian")

    def test_outer_supervisor_loss_still_waits_for_the_inner_guardian(self):
        self.check_supervisor_loss("outer")

    def check_supervisor_loss(self, target):
        node = self.make()
        save(node.home / "enabled.json", {"enabled": True, "mode": "foreground"})
        transfer = """
from pathlib import Path
import os, signal, time
signal.signal(signal.SIGTERM, signal.SIG_IGN)
Path("transfer").write_text(str(os.getpid()))
for _ in range(500):
    if Path("resume").exists():
        Path("uploaded").touch()
        break
    time.sleep(0.02)
"""
        engine = """
from pathlib import Path
import os, subprocess, sys
Path("guardian").write_text(str(os.getppid()))
subprocess.run([sys.executable, "-I", "-B", "-c", sys.argv[1]], check=True)
"""
        controller = """
import os, sys
from pathlib import Path
from types import SimpleNamespace
sys.path.insert(0, sys.argv[1])
from research_cycle import invoke, subprocess
start = subprocess.Popen
def capture(*args, **kwargs):
    child = start(*args, **kwargs)
    Path("starting").write_text(str(child.pid))
    Path("starting").rename("outer")
    return child
subprocess.Popen = capture
invoke(SimpleNamespace(home=Path.cwd()), ([sys.executable, "-I", "-B", "-c", *sys.argv[2:]], {"PATH":os.defpath}), timeout=20, stop=lambda: False)
"""
        with subprocess.Popen(
            [
                sys.executable,
                "-I",
                "-B",
                "-c",
                controller,
                str(ROOT / "scripts"),
                engine,
                transfer,
            ],
            cwd=node.home,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        ) as parent:
            ready = node.home / "transfer"
            try:
                limit = time.monotonic() + 7
                while (
                    not ready.exists() or not ready.read_text() or not (node.home / target).exists()
                ) and time.monotonic() < limit:
                    time.sleep(0.02)
                self.assertTrue(ready.exists())
                pid = int(ready.read_text())
                guardian = int((node.home / target).read_text())
                self.assertEqual(os.getpgid(guardian), guardian)
                self.assertNotIn(guardian, (os.getpid(), parent.pid))
                os.kill(guardian, signal.SIGKILL)
                parent.wait(timeout=4)
            finally:
                if parent.poll() is None:
                    parent.kill()
        self.assertEqual(service.stop(node)["status"], "stopped")
        (node.home / "resume").touch()
        with self.assertRaises(ProcessLookupError):
            os.kill(pid, 0)
        self.assertFalse((node.home / "uploaded").exists())
        with patch.object(service, "qualify"):
            service.enable(node, True)
        self.assertEqual(service.stop(node)["status"], "stopped")

    def test_deadline_precedes_heartbeat_and_allows_real_renewal(self):
        node = self.make()
        task = """
from pathlib import Path
import sys, time
Path("executing").touch()
time.sleep(float(sys.argv[1]))
Path("result").touch()
print("{}")
"""

        def run(deadline, seconds):
            return cycle.invoke(
                node,
                (
                    [sys.executable, "-I", "-B", "-c", task, str(seconds)],
                    {"PATH": os.defpath},
                ),
                timeout=8,
                stop=lambda: False,
                interval=10,
                authorize=deadline,
            )

        until = int(time.time()) + 2
        with self.assertRaisesRegex(Blocked, "signals_stale"):
            run(lambda: until, 3)
        self.assertTrue((node.home / "executing").exists())
        self.assertFalse((node.home / "result").exists())
        self.assertEqual(run(lambda: int(time.time()) + 3, 3.2), {})
        self.assertTrue((node.home / "result").exists())

    def test_reconciliation_requires_approval_before_read_and_again_before_commit(self):
        node, restored = self.make(), self.make(label="restored")
        (node.root / "observations").write_bytes(b"test")
        snapshot = self.backups / "snapshot"
        recovery.archive(node, "backup", snapshot, self.anchor)
        recovery.archive(restored, "restore", snapshot, self.anchor)
        self.allow(restored, authorized=False)
        pending = restored.home / "recovery.json"
        with patch.object(cycle, "invoke", return_value={"status": "compatible"}) as invoke:
            with self.assertRaisesRegex(Blocked, "permission"):
                recovery.reconcile(restored)
            self.assertEqual(invoke.call_count, 1)
            self.assertIn("runtime", invoke.call_args.args[1][0])
            self.assertTrue(pending.exists())

        self.allow(restored)

        def revoke(_, cmd, **options):
            if "reconcile" in cmd[0]:
                self.allow(restored, authorized=False)
            return {"status": "reconciled"}

        with patch.object(cycle, "invoke", side_effect=revoke):
            with self.assertRaisesRegex(Blocked, "permission"):
                recovery.reconcile(restored)
            self.assertTrue(pending.exists())
        self.allow(restored)
        with patch.object(cycle, "invoke", return_value={"status": "reconciled"}):
            recovery.reconcile(restored)
        self.assertFalse(pending.exists())
        self.assertFalse(cycle.connected(restored))

    def test_cold_backup_replays_each_interrupted_commit_boundary(self):
        ctx = multiprocessing.get_context("fork")
        for i, phase in enumerate(("prepared", "volume", "binding", "seal", "committed")):
            node = self.make(label=f"origin-{i}")
            other = self.make(label=f"other-{i}")
            history = node.root / "observations"
            history.write_text("synthetic")
            snapshot = self.backups / f"snapshot-{i}"
            anchor = self.anchor.with_name(f"latest-{i}")
            stop_at = {
                "prepared": node.home / "backup.json",
                "volume": node.root / ".checkpoint",
                "binding": node.home / "checkpoint.json",
                "seal": anchor,
                "committed": anchor,
            }[phase]

            def crash():
                def partial(path, value):
                    if path == stop_at and phase not in {"prepared", "committed"}:
                        os._exit(77)
                    save(path, value)
                    if path == stop_at:
                        os._exit(77)

                with patch.object(recovery, "save", side_effect=partial):
                    recovery.archive(node, "backup", snapshot, anchor)

            process = ctx.Process(target=crash)
            process.start()
            process.join(timeout=10)
            self.assertEqual(process.exitcode, 77)
            self.assertTrue(service.report(node)["backup_in_progress"])
            with self.assertRaisesRegex(Blocked, "backup_in_progress"):
                service.enable(node, True)
            with self.assertRaisesRegex(Blocked, "backup_in_progress"):
                recovery.archive(node, "backup", self.backups / "different", anchor)
            history.write_text("altered")
            with self.assertRaisesRegex(Blocked, "backup_source_changed"):
                recovery.archive(node, "backup", snapshot, anchor)
            history.write_text("synthetic")
            result = recovery.archive(node, "backup", snapshot, anchor)
            self.assertEqual(result["status"], "backed_up")
            self.assertFalse(service.report(node)["backup_in_progress"])
            recovery.archive(other, "restore", snapshot, anchor)
            self.assertEqual((other.root / "observations").read_text(), "synthetic")
            recovery.resume(node, commit=True)
            with self.assertRaisesRegex(Blocked, "checkpoint_mismatch"):
                recovery.archive(other, "restore", snapshot, anchor)

    def test_closed_wal_database_can_be_backed_up_and_restored(self):
        node, other = self.make(), self.make(label="other")
        self.local_exchange(node)
        with closing(sqlite3.connect(node.root / "charges.sqlite")) as db, db:
            self.assertEqual(db.execute("PRAGMA journal_mode=WAL").fetchone(), ("wal",))
            db.execute("CREATE TABLE charges(id INTEGER)")
            db.execute("INSERT INTO charges VALUES(1)")
        snapshot = self.backups / "closed"
        recovery.archive(node, "backup", snapshot, self.anchor)
        recovery.archive(other, "restore", snapshot, self.anchor)
        with closing(sqlite3.connect(other.root / "charges.sqlite")) as db:
            self.assertEqual(db.execute("SELECT * FROM charges").fetchall(), [(1,)])

    def test_interrupted_rebackup_never_resurrects_consumed_checkpoint(self):
        node, other = self.make(), self.make(label="other")
        history = node.root / "observations"
        history.write_text("first")
        old, latest = self.backups / "old", self.backups / "new"
        recovery.archive(node, "backup", old, self.anchor)
        recovery.resume(node, commit=True)
        history.write_text("more")

        def fail(path, value):
            if path == self.anchor:
                raise OSError("interrupted")
            save(path, value)

        with patch.object(recovery, "save", side_effect=fail):
            with self.assertRaises(OSError):
                recovery.archive(node, "backup", latest, self.anchor)
        for snap in (old, latest):
            with self.assertRaisesRegex(Blocked, "checkpoint_mismatch"):
                recovery.archive(other, "restore", snap, self.anchor)
        recovery.archive(node, "backup", latest, self.anchor)
        with self.assertRaisesRegex(Blocked, "checkpoint_mismatch"):
            recovery.archive(other, "restore", old, self.anchor)
        recovery.archive(other, "restore", latest, self.anchor)
        self.assertEqual((other.root / "observations").read_text(), "more")

    def test_external_volume_single_owner_and_interrupted_initialization(self):
        ctx = multiprocessing.get_context("fork")
        shared = self.mkdir("shared")
        args = ["--offline-host", "--root", str(shared)]
        first = self.args("worker", "first", args)
        other = self.args("worker", "other", args)
        checked, release = ctx.Event(), ctx.Event()

        def slow():
            def pause(path, value):
                if path == shared / ".role-volume":
                    checked.set()
                    if not release.wait(timeout=10):
                        os._exit(78)
                save(path, value)

            with patch.object(config, "save", side_effect=pause):
                initialize(first)

        process = ctx.Process(target=slow)
        process.start()
        try:
            self.assertTrue(checked.wait(timeout=6))
            with self.assertRaisesRegex(Blocked, "busy"):
                initialize(other)
        finally:
            release.set()
            process.join(timeout=10)
        self.assertEqual(process.exitcode, 0)
        (shared / "observations").write_text("owner")
        with self.assertRaisesRegex(Blocked, "state_not_empty"):
            initialize(other)
        self.assertFalse(any(other.home.iterdir()))
        load(first.home).locations()
        self.assertEqual((shared / "observations").read_text(), "owner")

        alternate = self.mkdir("other-state")
        second = self.args("worker", "other", ["--offline-host", "--root", str(alternate)])

        def interrupted(path, value):
            if path == second.home / "profile.json":
                raise OSError("interrupted")
            save(path, value)

        with patch.object(config, "save", side_effect=interrupted):
            with self.assertRaises(OSError):
                initialize(second)
        initialize(second)
        load(second.home).locations()

    def test_simultaneous_external_volume_initialization_has_one_winner(self):
        ctx = multiprocessing.get_context("fork")
        shared = self.mkdir("shared")
        barrier = ctx.Barrier(2)

        def start(label):
            args = self.args("worker", label, ["--offline-host", "--root", str(shared)])
            barrier.wait(timeout=10)
            try:
                initialize(args)
            except Blocked as exc:
                if str(exc) not in {"busy", "state_not_empty"}:
                    raise
                os._exit(33)

        jobs = [ctx.Process(target=start, args=(label,)) for label in ("first", "second")]
        for job in jobs:
            job.start()
        for job in jobs:
            job.join(timeout=10)
        self.assertCountEqual([job.exitcode for job in jobs], [0, 33])
        winner = "first" if jobs[0].exitcode == 0 else "second"
        load(self.base / winner).locations()

    def bound_worker(self, label, *, pristine=False):
        node = self.make(label=label)
        self.allow(node)
        sys.path.insert(0, str(ROOT / "finance/python"))
        self.addCleanup(sys.path.pop, 0)
        from fertile_finance.runtime.research.ledger import Ledger
        from fertile_finance.runtime.research.exchange import Exchange
        from fertile_finance.runtime.research.storage import Local

        with (
            closing(Ledger(Exchange.connect(Local(node.root), node.drive, None), None)) as ledger,
            ledger.db,
        ):
            # The pre-integration gitlink lacks this cache. It still fails
            # the CLI capability test. Only the local ledger is used here.
            ledger.db.execute(
                "CREATE TABLE IF NOT EXISTS development_cache(sha256 TEXT PRIMARY KEY, bytes INTEGER, touched INTEGER)"
            )
            if pristine:
                return node
            ledger.db.execute("INSERT INTO inputs(reserved,started,transferred) VALUES(10,1,5)")
        node.account(bind=True, runtime=True)
        return node

    def test_interrupted_first_account_binding_only_finishes_for_an_empty_ledger(self):
        node = self.bound_worker("first", pristine=True)
        marker, witness = node.home / "account.json", node.root / ".account"

        def crash():
            def saving(path, value):
                if path == witness:
                    os._exit(77)
                save(path, value)

            with locked(node.root), patch.object(config, "save", side_effect=saving):
                node.account(bind=True, runtime=True, initial=True)

        child = multiprocessing.get_context("fork").Process(target=crash)
        child.start()
        child.join(timeout=8)
        self.assertEqual(child.exitcode, 77)
        self.assertTrue(marker.exists())
        self.assertFalse(witness.exists())
        before = record(marker)
        with locked(node.root):
            self.assertEqual(node.account(bind=True, runtime=True, initial=True), before)
        self.assertEqual(record(witness), before["identity"])
        self.assertEqual(node.account(runtime=True, strict=True), before)
        spent = self.bound_worker("spent")
        original = record(spent.home / "account.json")
        (spent.root / ".account").unlink()
        with self.assertRaisesRegex(Blocked, "account_missing"):
            spent.account(bind=True, runtime=True, initial=True)
        self.assertFalse((spent.root / ".account").exists())
        self.assertEqual(record(spent.home / "account.json"), original)

    def interrupted_ledger(self, label, *, sealed=False, commit=False):
        node = self.bound_worker(label)
        if sealed:
            anchor = self.anchor.with_name(label)
            recovery.archive(node, "backup", self.backups / label, anchor)
            recovery.resume(node, commit=True)
        with locked(node.root):
            accounting.begin(node, self.key)
        path = node.root / "charges.sqlite"
        with closing(sqlite3.connect(path)) as db:
            self.assertEqual(db.execute("PRAGMA journal_mode").fetchone(), ("delete",))
            if commit:
                with db:
                    db.execute("INSERT INTO inputs(reserved,started) VALUES(8,2)")
        self.crash_database(
            path,
            "INSERT INTO development_cache VALUES(printf('%.*c',180000,'x'),3,4)",
        )
        journal = node.root / "charges.sqlite-journal"
        self.assertGreater(journal.stat().st_size, 512)
        self.assertNotEqual(journal.read_bytes()[:8], bytes(8))
        return node

    def test_pending_hot_ledger_recovers_on_service_and_stopped_paths(self):
        for sealed in (False, True):
            for operation in ("backup", "doctor", "start", "tick", "reconcile"):
                with self.subTest(sealed=sealed, operation=operation):
                    label = f"{operation}-{int(sealed)}"
                    node = self.interrupted_ledger(label, sealed=sealed)
                    original = record(node.home / "account.json")
                    with (
                        patch.object(cycle, "bridge"),
                        patch.object(cycle, "select", return_value="idle"),
                        patch.object(
                            recovery, "bridge", return_value={"status": "reconciled"}
                        ),
                    ):
                        if operation == "backup":
                            result = recovery.archive(
                                node,
                                operation,
                                self.backups / (label + "-new"),
                                self.anchor.with_name(label),
                            )
                            self.assertEqual(result["status"], "backed_up")
                        elif operation == "doctor":
                            self.assertEqual(cycle.qualify(node)["status"], "ready")
                        elif operation == "start":
                            service.enable(node, True)
                            self.assertTrue(cycle.connected(node))
                            service.stop(node)
                        elif operation == "tick":
                            save(
                                node.home / "enabled.json",
                                {
                                    "enabled": True,
                                    "mode": "foreground",
                                    "exchange": cycle.connection(node, self.ids),
                                },
                            )
                            self.assertEqual(cycle.cycle(node)["status"], "idle")
                            service.stop(node)
                        else:
                            self.assertEqual(
                                recovery.reconcile(node)["status"], "reconciled"
                            )
                    self.assertFalse(cycle.connected(node))
                    self.assertFalse((node.root / "charges.sqlite-journal").exists())
                    self.assertFalse((node.home / "accounting.json").exists())
                    self.assertEqual(node.account(runtime=True, strict=True), original)
                    self.assertEqual(record(node.home / "account.json"), original)

    def test_journal_recovery_requires_intent_identity_locks_and_authority(self):
        node = self.interrupted_ledger("held", sealed=True)
        pending = node.home / "accounting.json"
        account = node.home / "account.json"
        anchor = self.anchor.with_name("held")
        ledger = node.root / "charges.sqlite"
        journal = node.root / "charges.sqlite-journal"
        original = record(pending)
        files = [pending, account, anchor, ledger, journal]
        prior = [p.read_bytes() for p in files]

        def unchanged():
            self.assertEqual([p.read_bytes() for p in files], prior)
            self.assertFalse(cycle.connected(node))

        self.assertTrue(service.report(node)["accounting_pending"])
        with self.assertRaisesRegex(Blocked, "account_changed"):
            node.account(runtime=True)
        unchanged()
        for held in (node.home, node.home / "active", node.root, anchor.parent):
            with locked(held), self.assertRaisesRegex(Blocked, "busy"):
                accounting.recover_confirmed(node)
            unchanged()
        for cutoff in (False, True, 0, -1, "1", 3.5, original["deadline"] + 1):
            save(pending, {**original, "rollback_through": cutoff})
            reason = (
                "unsupported_number" if type(cutoff) is float else "account_unsealed"
            )
            with self.assertRaisesRegex(Blocked, reason):
                accounting.recover_confirmed(node)
            save(pending, original)
            unchanged()
        active = record(anchor)
        save(anchor, {"latest": active["latest"]})
        with self.assertRaisesRegex(Blocked, "checkpoint_mismatch"):
            accounting.recover_confirmed(node)
        save(anchor, active)
        unchanged()
        other = ledger.with_name("copy.sqlite")
        ledger.rename(other)
        shutil.copy2(other, ledger)
        with self.assertRaisesRegex(Blocked, "account_changed"):
            accounting.recover_confirmed(node)
        other.replace(ledger)
        unchanged()
        self.allow(node, authorized=False)
        with self.assertRaisesRegex(Blocked, "permission"):
            recovery.reconcile(node)
        unchanged()
        self.allow(node)
        with patch.object(accounting, "save", return_value=None):
            with self.assertRaisesRegex(Blocked, "account_unsealed"):
                accounting.recover_confirmed(node)
        unchanged()
        accounting.recover_confirmed(node)
        self.assertFalse(pending.exists())

    def test_hot_ledger_crashes_keep_the_original_time_limit_across_recovery(self):
        node = self.interrupted_ledger("cutoff", sealed=True)
        pending, ledger = node.home / "accounting.json", node.root / "charges.sqlite"
        journal = node.root / "charges.sqlite-journal"
        original = record(pending)
        prior = record(node.home / "account.json")
        limit = original["started"]
        os.utime(ledger, (limit, limit))
        ctx = multiprocessing.get_context("fork")

        def interrupt(point):
            def save_then_exit(path, value):
                save(path, value)
                if path == pending and (point == "before" or "after" in value):
                    os._exit(77)

            def recover():
                if point == "recovered":
                    with patch.object(
                        accounting, "commit", side_effect=lambda *_: os._exit(77)
                    ):
                        accounting.recover_confirmed(node)
                with patch.object(accounting, "save", side_effect=save_then_exit):
                    accounting.recover_confirmed(node)

            proc = ctx.Process(target=recover)
            proc.start()
            proc.join(timeout=10)
            self.assertEqual(proc.exitcode, 77)

        interrupt("before")
        self.assertEqual(record(pending), {**original, "rollback_through": limit})
        self.assertTrue(journal.exists())
        # A crash after sealing the limit must never give a delayed replay
        # more evidence, even when the source mtime also advanced.
        later = original["deadline"] + 100
        os.utime(ledger, (later, later))
        with patch.object(time, "time", return_value=later):
            interrupt("recovered")
            self.assertFalse(journal.exists())
            self.assertEqual(record(pending), {**original, "rollback_through": limit})
            self.assertEqual(record(node.home / "account.json"), prior)
            interrupt("after")
            self.assertFalse(journal.exists())
            sealed = accounting.interrupted(node)
            self.assertEqual(sealed["rollback_through"], limit)
            self.assertEqual(sealed["after"], original["before"])
            os.utime(ledger, (later, later))
            self.assertEqual(accounting.written_by(ledger, sealed), limit)
            accounting.recover_confirmed(node)
        self.assertFalse(pending.exists())
        self.assertEqual(node.account(runtime=True, strict=True), prior)

    def test_live_ledger_writer_keeps_its_intent_and_rollback_journal(self):
        node = self.bound_worker("live")
        with locked(node.root):
            accounting.begin(node, self.key)
        ledger = node.root / "charges.sqlite"
        pending = node.home / "accounting.json"
        original = pending.read_bytes()
        with closing(sqlite3.connect(ledger)) as writer:
            writer.execute("BEGIN IMMEDIATE")
            writer.execute("UPDATE inputs SET transferred=4")
            journal = node.root / "charges.sqlite-journal"
            before = journal.read_bytes()
            with self.assertRaisesRegex(Blocked, "history_unavailable"):
                accounting.recover_confirmed(node)
            self.assertEqual(journal.read_bytes(), before)
            self.assertEqual(pending.read_bytes(), original)
            self.assertFalse(cycle.connected(node))
            writer.rollback()
        accounting.recover_confirmed(node)
        self.assertFalse(pending.exists())

    def test_rollback_cannot_make_an_early_delivery_retry_valid(self):
        node, ex, manifest, job = self.queued_exchange("early-hot")
        from fertile_finance.runtime.research.events import Event
        from fertile_finance.runtime.research.ledger import Ledger

        now = int(time.time())
        with (
            patch.object(time, "time", return_value=now),
            closing(Ledger(ex, None)) as ledger,
            patch.object(ex.outputs, "put", side_effect=OSError("offline")),
        ):
            ledger.event(self.key, Event.claim(job, "b" * 32, 0, now, 30, "cpu"))
            self.assertFalse(ledger.flush(manifest, now))
        node.account(bind=True, runtime=True)
        prior = record(node.home / "account.json")
        with locked(node.root), patch.object(time, "time", return_value=now):
            accounting.begin(node, self.key)
        path = node.root / "charges.sqlite"
        with closing(sqlite3.connect(path)) as writer, writer:
            writer.execute(
                "UPDATE outbox SET failures=2,after=? WHERE id=1", (now + 6,)
            )
        self.crash_database(
            path,
            "INSERT INTO development_cache VALUES(printf('%.*c',180000,'x'),3,4)",
        )
        os.utime(path, (now, now))
        later = now + 10
        with patch.object(time, "time", return_value=later):
            with self.assertRaisesRegex(Blocked, "account_unsealed"):
                accounting.recover_confirmed(node)
            intent = accounting.interrupted(node)
            self.assertEqual(intent["rollback_through"], now)
            # A later file timestamp alone would accept the alleged retry.
            os.utime(path, (later, later))
            with accounting.readonly(path) as db:
                self.assertEqual(
                    accounting.deliveries(db, prior["history"], intent, later), {}
                )
            with patch.object(recovery, "bridge") as bridge:
                with self.assertRaisesRegex(Blocked, "account_changed"):
                    recovery.reconcile(node)
                bridge.assert_not_called()
        self.assertEqual(accounting.interrupted(node), intent)
        self.assertEqual(record(node.home / "account.json"), prior)
        self.assertFalse(cycle.connected(node))

    def test_hot_ledger_committed_cost_still_requires_independent_reconciliation(self):
        node = self.interrupted_ledger("changed", sealed=True, commit=True)
        pending, account = node.home / "accounting.json", node.home / "account.json"
        anchor = self.anchor.with_name("changed")
        known = account.read_bytes(), anchor.read_bytes()
        prior = record(pending)
        for _ in range(2):
            with self.assertRaisesRegex(Blocked, "account_unsealed"):
                recovery.archive(node, "backup", self.backups / "next", anchor)
            self.assertTrue(pending.exists())
            self.assertFalse((self.backups / "next").exists())
            self.assertEqual((account.read_bytes(), anchor.read_bytes()), known)
        self.assertFalse((node.root / "charges.sqlite-journal").exists())
        intent = record(pending)
        self.assertGreater(intent.pop("rollback_through"), 0)
        self.assertEqual(intent, prior)
        with patch.object(recovery, "bridge", side_effect=Blocked("audit_conflict")):
            with self.assertRaisesRegex(Blocked, "audit_conflict"):
                recovery.reconcile(node)
        self.assertTrue(pending.exists())
        self.assertEqual((account.read_bytes(), anchor.read_bytes()), known)
        with patch.object(recovery, "bridge", return_value={"status": "reconciled"}):
            self.assertEqual(recovery.reconcile(node)["status"], "reconciled")
        self.assertFalse(pending.exists())
        self.assertEqual(record(account)["history"]["inputs"][0], 2)
        self.assertFalse(cycle.connected(node))

    def test_exact_accounting_crash_replays_under_all_custody_locks(self):
        ctx = multiprocessing.get_context("fork")
        for phase in ("before_launch", "after_outcome", "after_summary", "before_unlink"):
            node = self.bound_worker(phase)
            target, anchor = self.backups / phase, self.anchor.with_name(phase)
            recovery.archive(node, "backup", target, anchor)
            recovery.resume(node, commit=True)
            pending = node.home / "accounting.json"
            confirmed = node.home / "account.json"
            db = node.root / "charges.sqlite"

            def crash():
                os.chdir(node.home)
                process.accounting(begin=True, key=self.key)
                if phase == "before_launch":
                    os._exit(77)
                with closing(sqlite3.connect(db)) as handle, handle:
                    handle.execute(
                        "INSERT INTO inputs(reserved,started,transferred) VALUES(10,2,6)"
                    )
                original = Path.unlink

                def saving(path, value):
                    save(path, value)
                    if (phase == "after_outcome" and path == pending) or (
                        phase == "after_summary" and path == confirmed
                    ):
                        os._exit(77)

                def removing(path, *args, **kwargs):
                    if path == pending:
                        os._exit(77)
                    return original(path, *args, **kwargs)

                with (
                    patch.object(accounting, "save", side_effect=saving),
                    patch.object(Path, "unlink", removing),
                ):
                    process.accounting()

            worker = ctx.Process(target=crash)
            worker.start()
            worker.join(timeout=8)
            self.assertEqual(worker.exitcode, 77)
            self.assertTrue(service.report(node)["accounting_pending"])
            prior, ledger = record(anchor), db.read_bytes()
            for held in (node.home, node.home / "active", node.root, anchor.parent):
                with locked(held), self.assertRaisesRegex(Blocked, "busy"):
                    accounting.recover_confirmed(node)
            save(anchor, {"latest": prior["latest"]})
            with self.assertRaisesRegex(Blocked, "checkpoint_mismatch"):
                accounting.recover_confirmed(node)
            save(anchor, prior)
            if phase == "before_launch":
                save(
                    node.home / "enabled.json",
                    {
                        "enabled": True,
                        "mode": "foreground",
                        "exchange": cycle.connection(node, self.ids),
                    },
                )
                with patch.object(cycle, "select", return_value="idle"):
                    self.assertEqual(cycle.cycle(load(node.home))["status"], "idle")
                service.stop(node)
            elif phase == "after_outcome":
                with patch.object(cycle, "bridge"):
                    self.assertEqual(service.qualify(load(node.home))["status"], "ready")
            elif phase == "after_summary":
                with patch.object(cycle, "bridge"):
                    service.enable(load(node.home), True)
                service.stop(node)
            else:
                recovery.archive(load(node.home), "backup", self.backups / "next", anchor)
            self.assertEqual(ledger, db.read_bytes())
            self.assertFalse(pending.exists())
            self.assertEqual(
                record(confirmed)["history"]["inputs"][0], 1 if phase == "before_launch" else 2
            )
            accounting.recover_confirmed(node)

    def test_unconfirmed_costs_require_stopped_reconciliation_and_previous_history(self):
        node = self.bound_worker("worker")
        witness = node.root / "witness/v2-control-pause.json"
        witness.write_bytes(b"confirmed")
        snapshot = self.backups / "snapshot"
        recovery.archive(node, "backup", snapshot, self.anchor)
        recovery.resume(node, commit=True)
        accounting.begin(node, self.key)
        pending = node.home / "accounting.json"
        db = node.root / "charges.sqlite"
        with closing(sqlite3.connect(db)) as handle, handle:
            handle.execute("INSERT INTO inputs(reserved,started) VALUES(8,2)")
        with self.assertRaisesRegex(Blocked, "account_unsealed"):
            service.enable(node, True)
        save(node.home / "enabled.json", {"enabled": True, "mode": "foreground"})
        with self.assertRaisesRegex(Blocked, "recovery_incomplete"):
            recovery.reconcile(node)
        service.stop(node)
        self.allow(node, authorized=False)
        with patch.object(recovery, "bridge") as bridge:
            with self.assertRaisesRegex(Blocked, "permission"):
                recovery.reconcile(node)
            bridge.assert_not_called()
        self.allow(node)
        witness.unlink()
        with patch.object(recovery, "bridge") as bridge:
            with self.assertRaisesRegex(Blocked, "sealed_history_changed"):
                recovery.reconcile(node)
            bridge.assert_not_called()
        self.assertTrue(pending.exists())
        witness.write_bytes(b"confirmed")
        with patch.object(recovery, "bridge", side_effect=Blocked("audit_conflict")):
            with self.assertRaisesRegex(Blocked, "audit_conflict"):
                recovery.reconcile(node)
        correct = db.read_bytes()
        with closing(sqlite3.connect(db)) as handle, handle:
            handle.execute("UPDATE inputs SET transferred=0 WHERE id=1")
        with self.assertRaisesRegex(Blocked, "account_changed"):
            recovery.reconcile(node)
        self.assertTrue(pending.exists())
        db.write_bytes(correct)
        known = record(node.home / "account.json")
        with patch.object(recovery, "bridge", return_value={"status": "reconciled"}):

            def fail(path, value):
                if path == node.home / "account.json":
                    raise OSError("interrupted")
                save(path, value)

            with patch.object(accounting, "save", side_effect=fail):
                with self.assertRaises(OSError):
                    recovery.reconcile(node)
            self.assertEqual(record(node.home / "account.json"), known)
            self.assertTrue(pending.exists())
            recovery.reconcile(node)
        self.assertFalse(pending.exists())
        self.assertFalse(cycle.connected(node))
        self.assertEqual(db.read_bytes(), correct)
        self.assertEqual(record(node.home / "account.json")["history"]["inputs"][0], 2)
        with self.assertRaisesRegex(Blocked, "checkpoint_mismatch"):
            recovery.archive(self.make(label="cold"), "restore", snapshot, self.anchor)

    def test_reconciliation_pairs_actual_claims_with_spend_and_delivery(self):
        node = self.bound_worker("interrupted")
        from fertile_finance.runtime.research.events import Event, Job, View
        from fertile_finance.runtime.research.exchange import Exchange
        from fertile_finance.runtime.research.ledger import Ledger
        from fertile_finance.runtime.research.storage import Local

        accounting.begin(node, self.key)
        job = Job("e" * 64, 1, "d" * 64, 2, "candidate", "f" * 64)
        event = Event.claim(job, "b" * 32, 0, int(time.time()), 30, "cpu")
        with closing(Ledger(Exchange.connect(Local(node.root), node.drive, None), None)) as ledger:
            ledger.event(self.key, event)
        db = node.root / "charges.sqlite"
        before = db.read_bytes()
        marker = node.home / "account.json"
        original = marker.read_bytes()
        ex = Mock()
        ex.authorized.return_value = nullcontext()
        ex.outputs.get.return_value = None
        ex.manifests.return_value = {
            self.key: SimpleNamespace(
                key=job.release,
                request=SimpleNamespace(snapshot="c" * 64),
                plan=SimpleNamespace(attempt_seconds=30),
            )
        }

        def operation(role, name):
            return research_bridge.reconcile(role, ex) if name == "reconcile" else {}

        with (
            patch.object(View, "read", return_value=SimpleNamespace(status="queued")),
            patch.object(recovery, "bridge", side_effect=operation),
        ):
            for mutation in (
                "DELETE FROM outbox",
                "DELETE FROM charges",
                "UPDATE charges SET elapsed_ms=-1",
                "UPDATE charges SET started=0",
                "UPDATE outbox SET sent=1",
            ):
                with closing(sqlite3.connect(db)) as handle, handle:
                    handle.execute(mutation)
                with self.assertRaisesRegex(Blocked, "audit_conflict"):
                    recovery.reconcile(node)
                self.assertEqual(marker.read_bytes(), original)
                self.assertTrue(service.report(node)["accounting_pending"])
                db.write_bytes(before)
            self.assertEqual(recovery.reconcile(node)["status"], "reconciled")
        self.assertEqual(db.read_bytes(), before)
        self.assertEqual(record(marker)["history"]["charges"][0], 1)
        self.assertFalse(cycle.connected(node))
        ex.outputs.put.assert_not_called()

    def test_ledger_delivery_retry_survives_power_loss_only_with_matching_receipt(self):
        for point in ("before_summary", "after_summary", "acceptance"):
            with self.subTest(point=point):
                self.check_delivery_retry(point)

    def test_old_receipt_cannot_settle_before_the_persisted_retry_time(self):
        for hot in (False, True):
            for count in (1, 2):
                for offset in (-2, -1, 0, 1):
                    with self.subTest(hot=hot, count=count, offset=offset):
                        self.check_old_receipt_time(hot, count, offset)
            with self.subTest(hot=hot, missing=True):
                self.check_old_receipt_time(hot, 1, 0, missing=True)

    def check_old_receipt_time(self, hot, count, offset, *, missing=False):
        node, ex, manifest, job = self.queued_exchange(
            f"sent-{int(hot)}-{count}-{offset}-{int(missing)}"
        )
        from fertile_finance.runtime.research.events import Event, View
        from fertile_finance.runtime.research.ledger import Ledger

        stamp = int(time.time()) - 10
        claim = Event.claim(job, "b" * 32, 0, stamp, 30, "cpu")
        path = node.root / "charges.sqlite"
        account = node.home / "account.json"
        pending = node.home / "accounting.json"
        remote = ex.outputs
        put = remote.put

        def lost(name, payload):
            put(name, payload)
            raise OSError("reply lost")

        with locked(node.root), patch.object(time, "time", return_value=stamp):
            accounting.begin(node, self.key)
            with closing(Ledger(ex, None)) as ledger:
                ledger.event(self.key, claim)
                with patch.object(remote, "put", side_effect=lost):
                    self.assertFalse(ledger.flush(manifest, stamp))
                if count == 2:
                    ledger.event(self.key, claim.step("yielded", stamp))
            accounting.commit(
                node, accounting.interrupted(node), node.account(runtime=True)
            )
        before = account.read_bytes()
        due = stamp + 2
        through = due + offset
        early = through < due
        start = min(through, due - 1)
        with locked(node.root), patch.object(time, "time", return_value=start):
            accounting.begin(node, self.key)
            self.assertEqual(accounting.interrupted(node)["pending"], [1, 1, due])
            with closing(Ledger(ex, None)) as ledger:
                self.assertFalse(ledger.flush(manifest, start))
                self.assertEqual(ledger.pending(self.key), count)
        if early:
            # Simulate an unsupported local success while the real original
            # is already visible. No envelope, retry count or deadline changes.
            with closing(sqlite3.connect(path)) as db, db:
                self.assertEqual(
                    db.execute("UPDATE outbox SET sent=1 WHERE id=1").rowcount, 1
                )
        else:
            with (
                patch.object(time, "time", return_value=through),
                closing(Ledger(ex, None)) as ledger,
            ):
                self.assertTrue(ledger.flush(manifest, through))
                self.assertEqual(ledger.pending(self.key), 0)
        if missing:
            (remote.root / f"v2-event-{self.key}-{claim.key}.json").unlink()
        if hot:
            self.crash_database(
                path,
                "INSERT INTO development_cache VALUES(printf('%.*c',180000,'x'),3,4)",
            )
        os.utime(path, (through, through))
        with self.assertRaisesRegex(Blocked, "account_unsealed"):
            accounting.recover_confirmed(node)
        intent = accounting.interrupted(node)
        self.assertEqual(accounting.written_by(path, intent), through)
        if hot:
            self.assertEqual(intent["rollback_through"], through)
        originals = {p.name: p.read_bytes() for p in remote.root.iterdir()}

        def operation(role, name):
            return research_bridge.reconcile(role, ex) if name == "reconcile" else {}

        with (
            patch.object(View, "read", return_value=SimpleNamespace(status="queued")),
            patch.object(recovery, "bridge", side_effect=operation) as bridge,
            patch.object(
                remote, "put", side_effect=AssertionError("unexpected upload")
            ),
        ):
            if early or missing:
                with self.assertRaisesRegex(
                    Blocked, "account_changed" if early else "audit_conflict"
                ):
                    recovery.reconcile(node)
                if early:
                    bridge.assert_not_called()
                self.assertEqual(account.read_bytes(), before)
                self.assertEqual(record(pending), intent)
            else:
                self.assertEqual(recovery.reconcile(node)["status"], "reconciled")
                self.assertEqual(
                    record(account), node.account(runtime=True, strict=True)
                )
                self.assertFalse(pending.exists())
        self.assertEqual(
            {p.name: p.read_bytes() for p in remote.root.iterdir()}, originals
        )
        self.assertFalse(cycle.connected(node))

    def test_pending_delivery_cannot_skip_a_record_or_change_another_request(self):
        node = self.bound_worker("queued")
        from fertile_finance.runtime.research.events import Event, Job
        from fertile_finance.runtime.research.exchange import Exchange
        from fertile_finance.runtime.research.ledger import Ledger
        from fertile_finance.runtime.research.storage import Local

        other = "f" * 64
        self.grant(node, key=other)
        job = Job("e" * 64, 1, "d" * 64, 2, "candidate", "f" * 64)
        with closing(Ledger(Exchange.connect(Local(node.root), node.drive, None), None)) as ledger:
            for key in (self.key, other, self.key):
                ledger.event(key, Event.claim(job, "b" * 32, 0, int(time.time()), 30, "cpu"))
        node.account(bind=True, runtime=True)
        accounting.begin(node, self.key)
        db = node.root / "charges.sqlite"
        original = db.read_bytes()
        with patch.object(recovery, "bridge") as bridge:
            for index in (2, 3):
                with closing(sqlite3.connect(db)) as handle, handle:
                    handle.execute("UPDATE outbox SET sent=1 WHERE id=?", (index,))
                with self.assertRaisesRegex(Blocked, "account_changed"):
                    recovery.reconcile(node)
                self.assertTrue(service.report(node)["accounting_pending"])
                db.write_bytes(original)
            bridge.assert_not_called()

    def queued_exchange(self, label):
        sys.path.insert(0, str(ROOT / "finance/python"))
        self.addCleanup(sys.path.pop, 0)
        from fertile_finance.core.study_request import Directive, example
        from fertile_finance.runtime.research.events import Job
        from fertile_finance.runtime.research.exchange import Release
        from fertile_finance.runtime.research.publish import prepare
        from fertile_finance.runtime.research.storage import Local

        # A pending acceptance must pass the same worker check as a new
        # delivery. Preserve this fixture's two attempts and 30-second lease.
        request = replace(
            example(int(time.time()) + 600), lookbacks=(2,), trials=1, batch_size=1, retries=0
        )
        plan = prepare(
            lookbacks=request.lookbacks,
            retries=request.retries,
            attempt_seconds=30,
            expires_at=request.expires_at,
        ).plan
        request.bind(plan)
        manifest = Release.local(request, plan)
        self.key = request.key
        node = self.bound_worker(label)
        self.grant(node, snapshot=request.snapshot)
        job = Job(manifest.key, 1, "d" * 64, 2, "candidate", "f" * 64)
        ex = SimpleNamespace(
            state=Local(node.root),
            inputs=SimpleNamespace(),
            outputs=Local(self.base / (label + "-remote")),
            authorized=Mock(return_value=nullcontext()),
            manifests=Mock(return_value={self.key: manifest}),
            directive=Mock(return_value=Directive.replay(request, [])),
        )
        return node, ex, manifest, job

    def check_interrupted_delivery(self, node, flush, mutations):
        db = node.root / "charges.sqlite"
        prior = record(node.home / "account.json")

        def interrupted():
            os.chdir(node.home)
            process.accounting(begin=True, key=self.key, deadline=int(time.time()) + 120)
            flush()
            os._exit(77)

        worker = multiprocessing.get_context("fork").Process(target=interrupted)
        worker.start()
        worker.join(timeout=10)
        self.assertEqual(worker.exitcode, 77)
        service.stop(node)
        with self.assertRaisesRegex(Blocked, "account_unsealed"):
            accounting.recover_confirmed(node)
        original = db.read_bytes()
        with patch.object(recovery, "bridge") as bridge:
            for mutation in mutations:
                with self.subTest(sql=mutation):
                    with closing(sqlite3.connect(db)) as handle, handle:
                        handle.execute(mutation)
                    with self.assertRaisesRegex(Blocked, "account_changed"):
                        recovery.reconcile(node)
                    self.assertEqual(record(node.home / "account.json"), prior)
                    self.assertTrue(service.report(node)["accounting_pending"])
                    db.write_bytes(original)
            bridge.assert_not_called()
        return original

    def test_new_result_retry_matches_the_two_worker_flushes(self):
        for case in ("slow", "persistent", "fast", "next_failure", "partial"):
            with self.subTest(case=case):
                self.check_same_turn(case)

    def test_only_a_failed_intermediate_step_can_retry_before_the_terminal_event(self):
        for case in ("renewed", "checkpoint", "completed"):
            with self.subTest(case=case):
                self.check_same_turn(case)

    def check_same_turn(self, case):
        node, ex, manifest, job = self.queued_exchange(case)
        from fertile_finance.runtime.research.events import Event, View
        from fertile_finance.runtime.research.ledger import Ledger

        start = int(time.time()) - 8
        claim = Event.claim(job, "b" * 32, 0, start, 6, "cpu")
        receipt = config.encode({"experiment": job.experiment, "result": {"synthetic": True}})
        result_key = config.digest(receipt)
        name = "v2-result-" + result_key + ".json"
        terminal = "expired" if case == "completed" else "yielded"
        put = ex.outputs.put
        begin = accounting.begin

        def starting(*args, **kwargs):
            with patch.object(time, "time", return_value=start):
                begin(*args, **kwargs)

        def worker():
            with (
                closing(Ledger(ex, None)) as ledger,
                patch.object(time, "time", return_value=start) as clock,
            ):
                ledger.event(self.key, claim)
                self.assertTrue(ledger.flush(manifest, start))
                event = claim
                clock.return_value = start + 2
                if case == "renewed":
                    event = event.step("renewed", start + 2, elapsed_ms=2000)
                else:
                    ledger.enqueue(self.key, name, receipt)
                    event = event.step("checkpoint", start + 2, result=result_key, elapsed_ms=2000)
                    if case == "completed":
                        ledger.event(self.key, event)
                        self.assertTrue(ledger.flush(manifest, start + 2))
                        event = event.step("completed", start + 2, result=result_key)
                ledger.event(self.key, event)
                event_name = f"v2-event-{self.key}-{event.key}.json"
                target = event_name if case in ("renewed", "checkpoint", "completed") else name

                def first(key, data):
                    if key == target:
                        raise OSError("first send failed")
                    put(key, data)

                with patch.object(ex.outputs, "put", side_effect=first):
                    self.assertFalse(ledger.flush(manifest, start + 2))
                clock.return_value = now = start + (2 if case == "fast" else 5)
                ledger.event(self.key, event.step(terminal, now, elapsed_ms=(now - start) * 1000))

                def second(key, data):
                    if case == "fast":
                        raise AssertionError("retry before the original delay")
                    if case == "persistent" or (case == "next_failure" and key == event_name):
                        raise OSError("second flush failed")
                    if case == "partial" and key == event_name:
                        os._exit(77)
                    put(key, data)

                with patch.object(ex.outputs, "put", side_effect=second):
                    self.assertEqual(
                        ledger.flush(manifest, now),
                        case not in ("fast", "next_failure", "persistent"),
                    )
                ledger.account(claim.attempt, 7, 0)

        mutations = []
        if case in ("slow", "persistent"):
            mutations = [
                "UPDATE outbox SET failures=3 WHERE id=2",
                "UPDATE outbox SET sent=1,failures=2 WHERE id=2",
                f"UPDATE outbox SET after={start + 3} WHERE id=2",
                f"UPDATE outbox SET after={start + 300} WHERE id=2",
                f"UPDATE outbox SET failures=1,after={start + 4} WHERE id=1",
                f"UPDATE outbox SET failures=1,after={start + 5} WHERE id=3",
                "UPDATE outbox SET digest='other' WHERE id=3",
                "UPDATE outbox SET payload=x'7b7d' WHERE id=2",
                "DELETE FROM outbox WHERE id=4",
                "UPDATE charges SET state='claimed'",
                "UPDATE charges SET elapsed_ms=elapsed_ms+1",
                "UPDATE charges SET gpu_wall_ms=100",
                "DELETE FROM charges",
            ]
            if case == "persistent":
                mutations.extend(
                    [
                        "UPDATE outbox SET sent=1 WHERE id=3",
                        f"UPDATE outbox SET after={start + 8} WHERE id=2",
                    ]
                )
        if case == "next_failure":
            mutations = [f"UPDATE outbox SET after={start + 6} WHERE id=3"]
        with patch.object(accounting, "begin", side_effect=starting):
            original = self.check_interrupted_delivery(node, worker, mutations)

        def operation(role, operation):
            return research_bridge.reconcile(role, ex) if operation == "reconcile" else {}

        with (
            patch.object(View, "read", return_value=SimpleNamespace(status="queued")),
            patch.object(recovery, "bridge", side_effect=operation),
            patch.object(ex.outputs, "put", side_effect=AssertionError("unexpected upload")),
        ):
            result = ex.outputs.root / name
            if case in ("slow", "persistent"):
                if case == "slow":
                    result.unlink()
                    with self.assertRaisesRegex(Blocked, "audit_conflict"):
                        recovery.reconcile(node)
                result.write_bytes(b"other")
                with self.assertRaisesRegex(Blocked, "audit_conflict"):
                    recovery.reconcile(node)
                result.unlink()
                if case == "slow":
                    result.write_bytes(receipt)
            self.assertEqual(recovery.reconcile(node)["status"], "reconciled")
        db = node.root / "charges.sqlite"
        self.assertEqual(db.read_bytes(), original)
        with closing(sqlite3.connect(db)) as connection:
            charges = connection.execute("SELECT state,cpu_ms FROM charges").fetchall()
            self.assertEqual(charges, [(terminal, None if case == "partial" else 7)])
            self.assertEqual(connection.execute("SELECT count(*) FROM reveals").fetchone(), (0,))
            rows = connection.execute(
                "SELECT sent,failures,after FROM outbox ORDER BY id"
            ).fetchall()
            retry = len(rows) - 2 if case in ("renewed", "checkpoint", "completed") else 1
            expected = [(1, 0, 0)] * len(rows)
            expected[retry] = (1, 1, start + 4)
            if case in ("persistent", "fast"):
                expected[1] = (0, 2, start + 9) if case == "persistent" else (0, 1, start + 4)
            if case in ("persistent", "fast", "partial", "next_failure"):
                expected[2:] = [(0, 0, 0)] * 2
            if case == "next_failure":
                expected[2] = (0, 1, start + 7)
            self.assertEqual(rows, expected)
        self.assertFalse(cycle.connected(node))
        self.assertFalse(service.report(node)["accounting_pending"])

    def test_interrupted_retry_can_only_record_one_timed_failure_at_the_head(self):
        for case in ("again", "mixed"):
            with self.subTest(case=case):
                self.check_retry_backoff(case)

    def check_retry_backoff(self, case):
        node, ex, manifest, job = self.queued_exchange(case)
        from fertile_finance.runtime.research.events import Event, View
        from fertile_finance.runtime.research.ledger import Ledger

        now = int(time.time())
        claim = Event.claim(job, "b" * 32, 0, now - 5, 30, "cpu")
        put = ex.outputs.put

        def lost(name, payload):
            put(name, payload)
            raise OSError("lost reply")

        with closing(Ledger(ex, None)) as ledger:
            ledger.event(self.key, claim)
            with (
                patch.object(time, "time", return_value=now - 4),
                patch.object(ex.outputs, "put", side_effect=lost),
            ):
                self.assertFalse(ledger.flush(manifest, now - 4))
            ledger.event(self.key, claim.step("yielded", now - 3))
            data = config.encode({"synthetic": True})
            ledger.enqueue(self.key, "v2-result-" + config.digest(data) + ".json", data)
        node.account(bind=True, runtime=True)
        first = f"v2-event-{self.key}-{claim.key}.json"
        row = 1 if case == "again" else 2

        def retry():
            def offline(name, payload):
                if name == first and case == "mixed":
                    return put(name, payload)
                raise OSError("offline")

            with (
                closing(Ledger(ex, None)) as ledger,
                patch.object(ex.outputs, "put", side_effect=offline),
            ):
                self.assertFalse(ledger.flush(manifest, int(time.time())))

        original = self.check_interrupted_delivery(
            node,
            retry,
            [
                f"UPDATE outbox SET failures=failures+1 WHERE id={row}",
                f"UPDATE outbox SET failures=failures-1 WHERE id={row}",
                f"UPDATE outbox SET after={now - 5} WHERE id={row}",
                f"UPDATE outbox SET after={now + 300} WHERE id={row}",
                f"UPDATE outbox SET sent=1 WHERE id={row}",
                "UPDATE outbox SET sent=1 WHERE id=3",
                f"UPDATE outbox SET after={now + 2},failures=1 WHERE id=3",
                "UPDATE outbox SET payload=x'01' WHERE id=1",
                "UPDATE charges SET cpu_ms=0",
            ],
        )
        intent = record(node.home / "accounting.json")
        self.assertEqual(intent["pending"], [1, 1, now - 2])
        self.assertLessEqual(intent["deadline"] - intent["started"], 120)

        def operation(role, name):
            return research_bridge.reconcile(role, ex) if name == "reconcile" else {}

        with (
            patch.object(View, "read", return_value=SimpleNamespace(status="queued")),
            patch.object(recovery, "bridge", side_effect=operation),
            patch.object(ex.outputs, "put", side_effect=AssertionError("unexpected send")),
        ):
            receipt = ex.outputs.root / first
            raw = receipt.read_bytes()
            receipt.write_bytes(b"other")
            with self.assertRaisesRegex(Blocked, "audit_conflict"):
                recovery.reconcile(node)
            receipt.write_bytes(raw)
            self.assertEqual(recovery.reconcile(node)["status"], "reconciled")
        db = node.root / "charges.sqlite"
        self.assertEqual(db.read_bytes(), original)
        with closing(sqlite3.connect(db)) as handle:
            rows = handle.execute("SELECT sent,failures FROM outbox ORDER BY id").fetchall()
            self.assertEqual(
                rows, [(0, 2), (0, 0), (0, 0)] if row == 1 else [(1, 1), (0, 1), (0, 0)]
            )
            self.assertEqual(handle.execute("SELECT state FROM charges").fetchall(), [("yielded",)])
            self.assertEqual(handle.execute("SELECT count(*) FROM reveals").fetchone(), (0,))
        self.assertFalse(cycle.connected(node))
        self.assertFalse(service.report(node)["accounting_pending"])

    def test_retry_before_the_previous_delay_or_on_another_request_is_refused(self):
        node, ex, manifest, job = self.queued_exchange("early")
        from fertile_finance.runtime.research.events import Event
        from fertile_finance.runtime.research.ledger import Ledger

        now = int(time.time())
        with (
            closing(Ledger(ex, None)) as ledger,
            patch.object(ex.outputs, "put", side_effect=OSError("offline")),
        ):
            ledger.event(self.key, Event.claim(job, "b" * 32, 0, now, 30, "cpu"))
            self.assertFalse(ledger.flush(manifest, now + 120))
            ledger.event("f" * 64, Event.claim(job, "b" * 32, 0, now, 30, "cpu"))
        node.account(bind=True, runtime=True)
        accounting.begin(node, self.key)
        intent = accounting.interrupted(node)
        db = node.root / "charges.sqlite"
        original = db.read_bytes()
        for index in (1, 2):
            with closing(sqlite3.connect(db)) as handle, handle:
                handle.execute(
                    "UPDATE outbox SET failures=failures+1,after=? WHERE id=?",
                    (int(time.time()) + (4 if index == 1 else 2), index),
                )
            with self.assertRaisesRegex(Blocked, "account_changed"):
                accounting.audit(node, intent)
            db.write_bytes(original)

    def test_expired_acceptance_needs_the_actual_lease_or_control_and_absent_receipt(self):
        for case in ("lease", "pause"):
            with self.subTest(case=case):
                self.check_expired_acceptance(case)

    def check_expired_acceptance(self, case):
        node, ex, manifest, job = self.queued_exchange(case)
        from fertile_finance.core.study_request import Control, Directive
        from fertile_finance.runtime.research.events import Event, View
        from fertile_finance.runtime.research.exchange import Conflict
        from fertile_finance.runtime.research.ledger import Ledger

        now = int(time.time())
        renewed = now - (47 if case == "lease" else 8)
        claim = Event.claim(job, "b" * 32, 0, renewed - 26, 30, "cpu")
        with closing(Ledger(ex, None)) as ledger:
            ledger.event(self.key, claim)
            event = claim.step("renewed", renewed)
            ledger.event(self.key, event)
            for kind in ("checkpoint", "completed"):
                event = event.step(kind, renewed + 1, result="a" * 64, elapsed_ms=12)
                ledger.event(self.key, event)
            self.assertTrue(ledger.flush(manifest, now))
            event = event.step("accepted", renewed + 1, result="a" * 64)
            ledger.event(self.key, event)
            ledger.account(event.attempt, 7, 0)
        node.account(bind=True, runtime=True)
        active = ex.directive.return_value
        change = Control(1, "pause", 0, now)
        paused = Directive.replay(manifest.request, [change])
        if case == "pause":
            ex.directive.return_value = paused

        def retry():
            with closing(Ledger(ex, None)) as ledger:
                db = node.root / "charges.sqlite"
                before = db.read_bytes()
                with self.assertRaises(Conflict):
                    ledger.flush(replace(manifest, engine="0" * 64), int(time.time()))
                ex.directive.assert_not_called()
                with patch.object(
                    ex, "directive", side_effect=Conflict("unconfirmed")
                ) as unsettled:
                    with self.assertRaises(Conflict):
                        ledger.flush(manifest, int(time.time()))
                    unsettled.assert_called_once_with(manifest.request, require_settled=True)
                self.assertEqual(db.read_bytes(), before)
                self.assertEqual(ledger.pending(self.key), 1)
                self.assertIsNone(ex.outputs.get(f"v2-event-{self.key}-{event.key}.json"))
                self.assertTrue(ledger.flush(manifest, int(time.time())))
                ex.directive.assert_called_once_with(manifest.request, require_settled=True)

        original = self.check_interrupted_delivery(
            node,
            retry,
            [
                "UPDATE charges SET state='pending_acceptance'",
                "UPDATE charges SET state='accepted'",
                "UPDATE charges SET cpu_ms=0",
                "UPDATE charges SET elapsed_ms=0",
                "UPDATE outbox SET sent=0 WHERE id=5",
                "UPDATE outbox SET sent=1 WHERE id=5",
                "UPDATE outbox SET sent=0 WHERE id=2",
                "UPDATE outbox SET after=after+1 WHERE id=5",
            ],
        )

        def operation(role, name):
            return research_bridge.reconcile(role, ex) if name == "reconcile" else {}

        with (
            patch.object(View, "read", return_value=SimpleNamespace(status="queued")),
            patch.object(recovery, "bridge", side_effect=operation),
            patch.object(ex.outputs, "put", side_effect=AssertionError("unexpected send")),
        ):
            receipt = ex.outputs.root / f"v2-event-{self.key}-{event.key}.json"
            for data in (config.encode(asdict(event)), b"other"):
                receipt.write_bytes(data)
                with self.assertRaisesRegex(Blocked, "audit_conflict"):
                    recovery.reconcile(node)
            receipt.unlink()
            if case == "pause":
                # The claim itself expired, but the actual renewal did not.
                for control in (
                    active,
                    replace(paused, changes=(replace(change, created=now + 500),)),
                    replace(paused, changes=(replace(change, observed=(event.key,)),)),
                ):
                    ex.directive.return_value = control
                    with self.assertRaisesRegex(Blocked, "audit_conflict"):
                        recovery.reconcile(node)
                ex.directive.return_value = paused
            self.assertEqual(recovery.reconcile(node)["status"], "reconciled")
        db = node.root / "charges.sqlite"
        self.assertEqual(db.read_bytes(), original)
        with closing(sqlite3.connect(db)) as handle:
            self.assertEqual(handle.execute("SELECT sent FROM outbox WHERE id=5").fetchone(), (-1,))
            self.assertEqual(
                handle.execute("SELECT state,cpu_ms FROM charges").fetchall(), [("expired", 7)]
            )
            self.assertEqual(handle.execute("SELECT count(*) FROM reveals").fetchone(), (0,))
        self.assertFalse(cycle.connected(node))
        self.assertFalse(service.report(node)["accounting_pending"])

    def check_delivery_retry(self, point):
        node, ex, manifest, job = self.queued_exchange(point)
        from fertile_finance.runtime.research.events import Event, View
        from fertile_finance.runtime.research.ledger import Ledger

        now = int(time.time())
        remote = ex.outputs
        event = Event.claim(job, "b" * 32, 0, now, 30, "cpu")
        accounting.begin(node, self.key)
        with closing(Ledger(ex, None)) as ledger:
            ledger.event(self.key, event)
            if point == "acceptance":
                for kind in ("checkpoint", "completed"):
                    event = event.step(kind, now, result="a" * 64)
                    ledger.event(self.key, event)
                self.assertTrue(ledger.flush(manifest, now))
                event = event.step("accepted", now, result="a" * 64)
                ledger.event(self.key, event)
                # A lost acceptance is already present before the retry. Even
                # without admission to new work, Finance can read it back.
                remote.put(f"v2-event-{self.key}-{event.key}.json", config.encode(asdict(event)))
            else:
                real_put = remote.put

                def no_reply(name, payload):
                    real_put(name, payload)
                    raise OSError("lost reply")

                with patch.object(remote, "put", side_effect=no_reply):
                    self.assertFalse(ledger.flush(manifest, now))
            retry = ledger.db.execute("SELECT after FROM outbox WHERE sent=0").fetchone()[0]
        accounting.commit(node, accounting.interrupted(node), node.account(runtime=True))
        confirmed = record(node.home / "account.json")
        name = f"v2-event-{self.key}-{event.key}.json"
        snapshot = {p.name: p.read_bytes() for p in remote.root.iterdir()}
        self.assertEqual(len(snapshot), 4 if point == "acceptance" else 1)

        if point == "wal":
            with closing(sqlite3.connect(node.root / "charges.sqlite")) as db:
                self.assertEqual(db.execute("PRAGMA journal_mode=WAL").fetchone(), ("wal",))
            recovery.archive(node, "backup", self.backups / point, self.anchor)
            recovery.resume(node, commit=True)

        # Wait for the actual retry instant. Supplying a future clock only
        # to Finance cannot move the SQLite commit timestamp into the future.
        remaining = retry - time.time()
        if remaining > 0:
            time.sleep(remaining)
        self.assertGreaterEqual(int(time.time()), retry)

        def replay():
            os.chdir(node.home)
            process.accounting(begin=True, key=self.key)
            with closing(Ledger(ex, None)) as ledger:
                assert ledger.db.execute("PRAGMA journal_mode").fetchone() == ("delete",)
                assert ledger.flush(manifest, max(now, retry))
                if point == "acceptance":
                    # An existing matching receipt needs no new dispatch.
                    ex.directive.assert_not_called()
            if point == "after_summary":

                def saving(path, value):
                    save(path, value)
                    if path == node.home / "accounting.json" and "after" in value:
                        os._exit(78)

                with patch.object(accounting, "save", side_effect=saving):
                    process.accounting()
            os._exit(77)

        worker = multiprocessing.get_context("fork").Process(target=replay)
        worker.start()
        worker.join(timeout=10)
        self.assertEqual(worker.exitcode, 78 if point == "after_summary" else 77)
        self.assertEqual(record(node.home / "account.json"), confirmed)
        self.assertTrue(service.report(node)["accounting_pending"])
        db = node.root / "charges.sqlite"
        original = db.read_bytes()
        service.stop(node)

        def operation(role, name):
            return research_bridge.reconcile(role, ex) if name == "reconcile" else {}

        with (
            patch.object(View, "read", return_value=SimpleNamespace(status="queued")),
            patch.object(recovery, "bridge", side_effect=operation),
            patch.object(remote, "put", side_effect=AssertionError("unexpected upload")),
        ):
            if point == "after_summary":
                accounting.recover_confirmed(node)
            else:
                with self.assertRaisesRegex(Blocked, "account_unsealed"):
                    accounting.recover_confirmed(node)
                (remote.root / name).unlink()
                with self.assertRaisesRegex(Blocked, "audit_conflict"):
                    recovery.reconcile(node)
                (remote.root / name).write_bytes(b"other")
                with self.assertRaisesRegex(Blocked, "audit_conflict"):
                    recovery.reconcile(node)
                (remote.root / name).write_bytes(snapshot[name])
                mutations = [
                    "UPDATE outbox SET failures=failures+1",
                    "UPDATE outbox SET after=after+1",
                    "UPDATE outbox SET sent=-1",
                    "UPDATE charges SET state='expired'",
                    "UPDATE charges SET cpu_ms=0",
                ]
                if point == "acceptance":
                    mutations.append("UPDATE outbox SET sent=0 WHERE id=1")
                for sql in mutations:
                    with closing(sqlite3.connect(db)) as handle, handle:
                        handle.execute(sql)
                    if point == "wal" and ("failures=" in sql or "after=" in sql or "state=" in sql):
                        with self.assertRaisesRegex(Blocked, "sealed_history_changed"):
                            recovery.reconcile(node)
                    else:
                        with self.assertRaisesRegex(Blocked, "account_changed"):
                            recovery.reconcile(node)
                    self.assertTrue(service.report(node)["accounting_pending"])
                    self.assertEqual(record(node.home / "account.json"), confirmed)
                    db.write_bytes(original)
                self.assertEqual(recovery.reconcile(node)["status"], "reconciled")

        self.assertFalse(cycle.connected(node))
        self.assertFalse(service.report(node)["accounting_pending"])
        self.assertEqual(db.read_bytes(), original)
        self.assertEqual({p.name: p.read_bytes() for p in remote.root.iterdir()}, snapshot)
        with closing(sqlite3.connect(db)) as handle:
            self.assertEqual(handle.execute("SELECT count(*) FROM charges").fetchone()[0], 1)
            self.assertEqual(handle.execute("SELECT count(*) FROM reveals").fetchone()[0], 0)
            self.assertEqual(
                handle.execute("SELECT count(*) FROM outbox WHERE sent<>1").fetchone()[0], 0
            )
        self.assertEqual(
            record(node.home / "account.json"), node.account(runtime=True, strict=True)
        )

    def test_initialization_replays_only_same_transaction_across_atomic_renames(self):
        ctx = multiprocessing.get_context("fork")
        for target in ("initializing.json", ".role-volume", "policy.json", "profile.json"):
            for before in (True, False):
                label = f"init-{target}-{before}"
                root = self.mkdir(f"volume-{label}")
                args = self.args("worker", label, ["--offline-host", "--root", str(root)])

                def crash():
                    replace_file = Path.replace

                    def interrupted(path, dest):
                        if dest.name == target and before:
                            os._exit(77)
                        result = replace_file(path, dest)
                        if dest.name == target:
                            os._exit(77)
                        return result

                    with patch.object(Path, "replace", interrupted):
                        initialize(args)

                p = ctx.Process(target=crash)
                p.start()
                p.join(timeout=8)
                self.assertEqual(p.exitcode, 77)
                with self.assertRaises(Blocked):
                    initialize(self.args("worker", label, ["--offline-host"]))
                if before and target in (".role-volume", "initializing.json"):
                    directory = root if target == ".role-volume" else args.home
                    (stage,) = list(directory.glob(".initial-*"))
                    original = stage.read_bytes()
                    stage.write_bytes(b"other")
                    with self.assertRaisesRegex(Blocked, "initialization_conflict"):
                        initialize(args)
                    self.assertEqual(stage.read_bytes(), b"other")
                    stage.write_bytes(original)
                    foreign = directory / "another-history"
                    foreign.write_bytes(b"preserve")
                    with self.assertRaisesRegex(Blocked, "not_empty"):
                        initialize(args)
                    self.assertEqual(foreign.read_bytes(), b"preserve")
                    foreign.unlink()
                initialize(args)
                initialize(args)
                load(args.home).locations()
                for directory in (args.home, root):
                    self.assertFalse(list(directory.glob(".initial-*")))

    def replica(self, label):
        home = self.base / label
        args = self.args(
            "evaluator",
            label,
            [
                "--signals",
                str(home / "signals.json"),
                "--source",
                str(self.mkdir(label + "-source")),
                "--replica",
                "--coordination",
                str(self.mkdir(label + "-coordination")),
            ],
        )
        initialize(args)
        node = load(home)
        self.config(node)
        self.grant(node)
        self.allow(node)
        return node

    def test_pre_candidate_replica_accepts_empty_prefix_but_never_unwitnessed_exposure(self):
        node = self.replica("early")
        (node.root / "observations").write_bytes(b"synthetic")
        snapshot = self.backups / "pre-final"
        recovery.archive(node, "backup", snapshot, self.anchor)
        target = self.replica("target")
        recovery.archive(target, "restore", snapshot, self.anchor)
        inbox = target.projection / "research-v2/requests.sqlite"
        ex = Mock()
        ex.inputs = SimpleNamespace()
        ex.outputs = SimpleNamespace()
        ex.authorized.return_value = nullcontext()
        request = SimpleNamespace(snapshot="c" * 64)
        ex.manifests.return_value = {self.key: SimpleNamespace(request=request)}
        ex.directive.return_value = SimpleNamespace(revision=1, state="paused")
        api = Mock()
        api.View.read.return_value = SimpleNamespace(status="paused")
        api.latest.return_value = None

        def operation(role, name):
            return research_bridge.reconcile(role, ex) if name == "reconcile" else {}

        with (
            patch.object(research_bridge, "research", return_value=api),
            patch.object(recovery, "bridge", side_effect=operation),
        ):
            inbox.touch()
            with self.assertRaisesRegex(Blocked, "restored_history_changed"):
                recovery.reconcile(target)
            inbox.unlink()
            ex.records.return_value = {
                "other": {"cohort": "other", "partition": "test", "after": 1, "through": 2}
            }
            with self.assertRaisesRegex(Blocked, "exposure_conflict"):
                recovery.reconcile(target)
            ex.records.return_value = {}
            self.assertEqual(recovery.reconcile(target)["status"], "reconciled")
            self.assertFalse(inbox.exists())
            self.assertFalse((target.root / "charges.sqlite").exists())
            self.assertFalse(cycle.connected(target))

    def test_declared_replica_projection_cannot_disappear(self):
        node = self.replica("original")
        with closing(sqlite3.connect(node.projection / "research-v2/requests.sqlite")) as db, db:
            db.execute("CREATE TABLE controls(id INTEGER)")
        snapshot = self.backups / "declared"
        recovery.archive(node, "backup", snapshot, self.anchor)
        target = self.replica("recovered")
        recovery.archive(target, "restore", snapshot, self.anchor)
        (target.projection / "research-v2/requests.sqlite").unlink()
        with patch.object(recovery, "bridge") as bridge:
            with self.assertRaisesRegex(Blocked, "restored_history_changed"):
                recovery.reconcile(target)
            bridge.assert_not_called()
        self.assertTrue(service.report(target)["reconciliation_required"])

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
