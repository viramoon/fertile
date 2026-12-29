"""Exercise configuration changes against a real private Supervisor 4.3.0."""

from contextlib import ExitStack
import json
import os
from pathlib import Path
import shlex
import shutil
import signal
import subprocess
import sys
from tempfile import TemporaryDirectory
from threading import Lock
import time
import unittest
from unittest.mock import patch
from xmlrpc.client import Fault

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))
import hot_upgrade_cli
import service_releases
import supervision as ctl


REPO = Path(__file__).resolve().parents[1]


def executable(path, body):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("#!/bin/sh\nset -eu\n" + body + "\n")
    path.chmod(0o700)


def release(root, version):
    """Record migration and launch order without communicating with a database."""
    path = root / "releases" / version
    scripts = path / "fertile/scripts"
    scripts.mkdir(parents=True)
    for name in ("supervision.py", "handoff_start.py", "hot_upgrade.py", "backup_wal.py"):
        shutil.copyfile(REPO / "scripts" / name, scripts / name)
    (scripts / "prepare-web-db.sql").touch()
    executable(
        scripts / "postgres.sh",
        'if [ "$1" = init ]; then exit 0; fi\nexec /bin/sleep 300',
    )
    executable(
        path / "bin/web",
        f'echo "$1 {version}" >> "$FERTILE_ROOT/events"\n'
        'if [ "$1" = migrate ]; then exit 0; fi\nexec /bin/sleep 300',
    )
    deploy = path / "fertile/deploy"
    shutil.copytree(REPO / "deploy/supervisor", deploy / "supervisor")
    services = [
        {"name": "postgres", "command": ["${release}/fertile/scripts/postgres.sh", "foreground"]},
        {
            "name": "web",
            "command": ["${release}/bin/web", "run"],
            "local_database_role": "fertile_web",
        },
    ]
    (deploy / "services.yaml").write_text(json.dumps({"services": services}))
    return path


def interrupt(stage):
    """Run in a dedicated controller. Kill only this test child, never its manager."""

    def stop():
        os.kill(os.getpid(), signal.SIGKILL)

    def wrap(method, group=None):
        original = getattr(ctl.SupervisorRPC, method)

        def interrupted(api, *args):
            result = original(api, *args)
            if group is None or args[0] == group:
                stop()
            return result

        setattr(ctl.SupervisorRPC, method, interrupted)

    if stage == "prepared":
        ctl.start_daemon = stop
    elif stage == "read":
        wrap("reloadConfig")
    elif stage == "removed":
        wrap("removeProcessGroup", "web")
    elif stage == "added":
        wrap("addProcessGroup", "postgres")
    else:
        raise ValueError(stage)
    with ctl.lock():
        ctl.ensure()


class ConfigurationReply(unittest.TestCase):
    def test_incomplete_inactive_and_ambiguous_commands_are_rejected(self):
        api = ctl.connection()
        web = dict(
            name="web", group="web", command="run", directory="/tmp", inuse=True, autostart=False
        )
        for rows in (
            None,
            [web, web],
            [dict(web, directory="")],
            [dict(web, command=None)],
            [dict(web, group="other")],
            [dict(web, inuse=1)],
            [dict(web, autostart=True)],
        ):
            with self.subTest(rows=rows), patch.object(api, "_call", return_value=rows):
                with self.assertRaises(RuntimeError):
                    api.getAllConfigInfo()


class Reload(unittest.TestCase):
    def setUp(self):
        stack = ExitStack()
        self.addCleanup(stack.close)
        self.root = root = Path(
            stack.enter_context(TemporaryDirectory(prefix="fer96-", dir="/tmp"))
        )
        self.old, self.new = (release(root, key * 40) for key in ("a", "b"))
        (root / "current").symlink_to(self.old)
        (root / "data/replay").mkdir(parents=True)
        executable(root / "tools/pg_isready", "exit 0")
        executable(root / "tools/psql", 'if [ "$1" = -XAt ]; then echo f; fi\nexit 0')
        run = root / "run"
        bindir = Path(sys.executable).parent
        stack.enter_context(
            patch.multiple(
                ctl,
                ROOT=root,
                RUN=run,
                LOGS=root / "logs",
                BINDIR=bindir,
                SNAPSHOT=run / "services.json",
                CONF=run / "supervisord.conf",
            )
        )
        stack.enter_context(
            patch.dict(
                os.environ,
                {
                    "PATH": f"{root}/tools:{os.defpath}",
                    "PYTHONDONTWRITEBYTECODE": "1",
                    "FERTILE_SUPERVISOR_BIN": str(bindir),
                    "FERTILE_CONTROL_PYTHON": sys.executable,
                    "FERTILE_ROOT": str(root),
                    "FERTILE_MARKET_SOURCE": "replay",
                },
                clear=True,
            )
        )
        with ctl.lock():
            plan = ctl.prepare_supervisor_plan()
            self.daemon = self.launch()
            stack.callback(self.shutdown)
            ctl.wait_daemon(self.daemon)
            ctl.reconcile(plan)
        self.original = self.assert_active(self.old)
        self.assertEqual(self.events(), [f"migrate {self.old.name}", f"run {self.old.name}"])

    def launch(self):
        return subprocess.Popen(
            [ctl.BINDIR / "supervisord", "-n", "-c", ctl.CONF],
            env=ctl.daemon_environment(),
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        )

    def shutdown(self):
        if self.daemon.poll() is None:
            self.daemon.terminate()
            try:
                self.daemon.wait(timeout=10)
            except subprocess.TimeoutExpired:
                self.daemon.kill()
                self.daemon.wait(timeout=3)

    def events(self):
        return (self.root / "events").read_text().splitlines()

    def cli(self, *args):
        return subprocess.run(
            [REPO / "scripts/fertile", *args],
            capture_output=True,
            text=True,
            timeout=15,
        )

    def assert_active(self, version):
        report = ctl.report()
        self.assertEqual(report["supervisor"], "RUNNING")
        self.assertEqual(report["deployment"]["release"], version.name)
        service = report["services"]["web"]
        self.assertEqual(service["state"], "RUNNING")
        self.assertEqual(service["release"], str(version))
        proc = Path("/proc") / str(service["pid"])
        # Supervisor's startsecs tracks the process, including launcher time.
        # Wait for the fixture to record the launch and exec its final command.
        deadline = time.monotonic() + 5
        while not (proc / "exe").samefile("/bin/sleep"):
            if time.monotonic() >= deadline:
                self.fail("the fixture did not finish launching")
            time.sleep(0.02)
        self.assertEqual((proc / "cwd").resolve(), version)
        return service["pid"]

    def assert_unconfirmed(self):
        result = self.cli("status", "--json")
        self.assertEqual(result.returncode, 0, result.stderr)
        status = json.loads(result.stdout)
        self.assertEqual(status["supervisor"], "UNCONFIRMED")
        self.assertEqual(status["supervisor_pid"], self.daemon.pid)
        self.assertEqual(
            status["deployment"], dict.fromkeys(("release", "market_source", "profile"))
        )
        self.assertIsNone(status["services"]["web"]["release"])
        before = self.events()
        for action in ("stop", "restart"):
            result = self.cli(action, "web")
            self.assertNotEqual(result.returncode, 0, (action, result.stdout))
            self.assertNotIn("Traceback", result.stderr)
        self.assertEqual(self.events(), before)
        return status["services"]["web"]["pid"]

    def test_interruptions_never_pair_new_migrations_with_old_programs(self):
        for stage in ("prepared", "read", "removed", "added"):
            with self.subTest(stage=stage):
                ctl.switch(self.root / "current", self.new)
                before = self.events()
                result = subprocess.run([sys.executable, __file__, "_interrupt", stage], timeout=15)
                self.assertEqual(result.returncode, -signal.SIGKILL)
                self.assertEqual(self.events(), before)
                pid = self.assert_unconfirmed()
                if stage in ("prepared", "read"):
                    self.assertEqual(pid, self.original)
                    self.assertEqual(Path(f"/proc/{pid}/cwd").resolve(), self.old)
                if stage == "read":
                    # The candidate is already in getAllConfigInfo and marked
                    # in use, even though the incumbent PID still executes A.
                    _, directory = ctl.connection().getAllConfigInfo()["web"]
                    self.assertEqual(directory, str(self.new))
                with self.assertRaisesRegex(RuntimeError, "unconfirmed"):
                    hot_upgrade_cli.installed()
                ctl.ensure()
                recovered = self.assert_active(self.new)
                ctl.ensure()
                self.assertEqual(self.assert_active(self.new), recovered)
                self.assertEqual(
                    self.events(),
                    before
                    + [
                        f"migrate {self.new.name}",
                        f"run {self.new.name}",
                    ],
                )
                self.old, self.new = self.new, self.old
                self.original = recovered

    def test_rejected_reload_and_partial_application_can_be_retried(self):
        ctl.switch(self.root / "current", self.new)
        plan = ctl.prepare_supervisor_plan()
        (ctl.RUN / "programs.conf").write_text("[program:web]\n")
        with self.assertRaises(Fault):
            ctl.reconcile(plan)
        self.assertEqual(self.assert_unconfirmed(), self.original)
        plan = ctl.prepare_supervisor_plan()
        # Confirm a command mismatch is detected before any web preparation.
        programs = ctl.RUN / "programs.conf"
        programs.write_text(programs.read_text().replace(" _exec ", " _other "))
        with self.assertRaisesRegex(RuntimeError, "launch commands"):
            ctl.reconcile(plan)
        self.assert_unconfirmed()
        self.assertEqual(len(self.events()), 2)
        ctl.ensure()
        self.assert_active(self.new)

    def test_launch_files_and_manager_identity_are_bound_to_the_committed_snapshot(self):
        state = json.loads(ctl.SNAPSHOT.read_bytes())
        argv = shlex.split(state["supervisor_config"]["commands"]["web"])
        for path in (Path(argv[3]), Path(argv[1]), ctl.RUN / "supervisord.pid"):
            with self.subTest(path=path.name):
                content = path.read_bytes()
                path.write_bytes(b"1\n" if path.name.endswith(".pid") else content + b" ")
                try:
                    self.assertEqual(self.assert_unconfirmed(), self.original)
                finally:
                    path.write_bytes(content)
                self.assertEqual(self.assert_active(self.old), self.original)
        state["supervisor_config"]["manager"]["identity"][1] = "0"
        ctl.SNAPSHOT.write_text(json.dumps(state))
        self.assertEqual(self.assert_unconfirmed(), self.original)
        ctl.ensure()
        self.assertEqual(self.assert_active(self.old), self.original)

    def test_replacement_supervisor_cannot_accept_existing_controller_actions(self):
        api = ctl.connection()
        identity = api.manager_identity()
        self.shutdown()
        self.daemon = self.launch()
        ctl.wait_daemon(self.daemon)
        self.assertNotEqual(identity["pid"], self.daemon.pid)
        with self.assertRaisesRegex(RuntimeError, "socket or process changed"):
            api.startProcess("web", True)
        self.assertEqual(self.assert_unconfirmed(), 0)
        self.assertEqual(len(self.events()), 2)
        ctl.ensure()
        self.assertNotEqual(self.assert_active(self.old), self.original)
        self.assertEqual(self.events(), [f"migrate {self.old.name}", f"run {self.old.name}"] * 2)

    def test_unchanged_ensure_keeps_the_snapshot_and_changed_plan_invalidates_an_inflight_probe(
        self,
    ):
        confirmed = ctl.SNAPSHOT.stat()
        ctl.ensure()
        self.assertTrue(os.path.samestat(confirmed, ctl.SNAPSHOT.stat()))
        self.assertEqual(confirmed.st_mtime_ns, ctl.SNAPSHOT.stat().st_mtime_ns)
        gate = Lock()

        def switch_during_probe(*_):
            if gate.acquire(blocking=False):
                ctl.switch(self.root / "current", self.new)
                ctl.prepare_supervisor_plan()
            return 200

        with patch.object(ctl, "http_status", side_effect=switch_during_probe):
            report = ctl.report()
        self.assertEqual(report["supervisor"], "UNCONFIRMED")
        self.assertIsNone(report["deployment"]["release"])
        self.assertIsNone(report["services"]["web"]["release"])
        self.assertIsNone(report["services"]["web"]["ready"])
        self.assertEqual(report["services"]["web"]["pid"], self.original)

    def test_missing_legacy_binding_and_changed_migration_policy_block_restart(self):
        state = json.loads(ctl.SNAPSHOT.read_bytes())
        for patching in (dict(web_database="external"), dict(supervisor_config={})):
            ctl.SNAPSHOT.write_text(json.dumps({**state, **patching}))
            self.assertEqual(self.assert_unconfirmed(), self.original)
            ctl.ensure()
            self.assertEqual(self.assert_active(self.old), self.original)

    def test_recovery_rejects_release_mismatch_before_starting_dependencies(self):
        from types import SimpleNamespace

        upgrade = hot_upgrade_cli.hot_upgrade
        transaction = "1" * 32
        with ctl.lock():
            manager = hot_upgrade_cli.Supervisor(self.old)
            manager.stop("postgres")
            self.assertEqual(manager.pid("postgres"), 0)
            self.assertEqual(manager.pid("web"), self.original)
            # The selected release and the hook agree with one another, but
            # the live group still uses the previously confirmed web release.
            service_releases.select(self.root, self.old, "web", self.new)
            record = dict(
                version=upgrade.VERSION,
                id=transaction,
                service="web",
                role="reader",
                previous=self.old.name,
                target=self.new.name,
                step="reader-cutover",
                status="needs-reconcile",
                started_at=upgrade.timestamp(),
                evidence={},
            )
            upgrade.Transaction(self.root, record, None).save()

        def hook(step, _record):
            self.assertEqual(step, "reconcile")
            return {"reconciled": True, "active_release": self.new.name}

        with self.assertRaisesRegex(RuntimeError, "could not be reconciled"):
            hot_upgrade_cli.reconcile(SimpleNamespace(id=transaction), hook)
        self.assertEqual(manager.pid("web"), self.original)
        self.assertEqual(manager.pid("postgres"), 0)
        self.assertEqual(upgrade.records(self.root)[0]["status"], "needs-reconcile")
        self.assertEqual(self.events(), [f"migrate {self.old.name}", f"run {self.old.name}"])

    def test_recovery_can_replace_one_interrupted_group_without_restarting_others(self):
        manager = hot_upgrade_cli.Supervisor(self.old)
        other = manager.pid("postgres")
        manager.stop("web")
        service_releases.select(self.root, self.old, "web", self.new)
        web = ctl.build_plan()["services"]["web"]
        with patch.object(manager.api, "reloadConfig", side_effect=TimeoutError):
            with self.assertRaises(TimeoutError):
                manager.start("web", web)
        self.assert_unconfirmed()
        retry = hot_upgrade_cli.Supervisor(self.old, recovery=True)
        retry.start("web", web)
        self.assertEqual(retry.pid("postgres"), other)
        status = ctl.report()
        self.assertEqual(status["supervisor"], "RUNNING")
        self.assertIsNone(status["deployment"]["release"])
        self.assertEqual(status["services"]["web"]["release"], str(self.new))
        deadline = time.monotonic() + 10
        while len(self.events()) < 3 and time.monotonic() < deadline:
            time.sleep(0.02)
        self.assertEqual(self.events()[-1], f"run {self.new.name}")
        self.assertEqual(len(self.events()), 3)


if __name__ == "__main__":
    if sys.argv[1:2] == ["_interrupt"]:
        interrupt(sys.argv[2])
    else:
        unittest.main(verbosity=2)
