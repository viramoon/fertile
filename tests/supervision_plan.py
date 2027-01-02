"""Check the release/secret boundary without touching any persistent box files."""
import configparser
from contextlib import redirect_stdout
from email.message import Message
from http.client import BadStatusLine, LineTooLong
import importlib.util
from io import BytesIO, StringIO
import json
import os
from pathlib import Path
import shlex
import shutil
import subprocess
from tempfile import TemporaryDirectory
import sys
import sqlite3
import unittest
from unittest.mock import Mock, call, patch
from urllib.request import AbstractHTTPHandler
from urllib.response import addinfourl

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))
sys.path.insert(1, str(Path(__file__).resolve().parent))
import supervision as ctl
import service_releases
import supervisor_drill as drill
from runtime_root import resolve_root
from ibkr_config import gateway_settings


PUBLIC_PROBE = "https://supervision.example.test/healthz/live"
LOCAL_PROBE = "http://127.0.0.1:8081/healthz/live"


def probe_response(url, location=None):
    headers = Message()
    if location:
        headers["Location"] = location
    response = addinfourl(BytesIO(), headers, url, 302 if location else 200)
    response.msg = "Found" if location else "OK"
    return response


class RuntimeRoot(unittest.TestCase):
    def test_shell_and_python_use_the_same_precedence(self):
        resolver = Path(__file__).resolve().parents[1] / "scripts/runtime-root.sh"
        cases = [
            ({}, "/home/box/fertile"),
            ({"FERTILE_PROFILE": "stable"}, "/var/lib/fertile"),
            ({"FERTILE_PROFILE": "stable", "FERTILE_BOX_HOME": "/tmp/fertile-box/"}, "/tmp/fertile-box/fertile"),
            ({"FERTILE_PROFILE": "stable", "FERTILE_BOX_HOME": "/tmp/fertile-box",
              "FERTILE_ROOT": "/tmp/fertile-root"}, "/tmp/fertile-root"),
        ]
        for env, expected in cases:
            with self.subTest(env=env), patch.dict(os.environ, env, clear=True):
                shell = subprocess.check_output(["/bin/bash", "-c", 'source "$1"; fertile_root', "bash", resolver],
                                                text=True).strip()
                self.assertEqual(shell, expected)
                self.assertEqual(resolve_root(), Path(expected))


class FinanceReleaseArtifacts(unittest.TestCase):
    def test_strategy_lab_uses_only_the_pinned_release_in_isolated_mode(self):
        with TemporaryDirectory() as tmp:
            root = Path(tmp).resolve()
            release = root / "releases/selected"
            script = release / "fertile/scripts/strategy-lab-python"
            python = release / "runtime/venv/bin/python"
            module = release / "finance/python/fertile_finance/runtime/strategy_lab.py"
            for item in (script, python, module):
                item.parent.mkdir(parents=True)
            shutil.copy(Path(ctl.__file__).with_name(script.name), script)
            python.symlink_to(sys.executable)
            current = root / "current"
            current.symlink_to(release, target_is_directory=True)
            command = [str(current / script.relative_to(release)), "-I", "-B", "-m"]
            target = "fertile_finance.runtime.strategy_lab"
            def invoke(*args):
                return subprocess.run([*command, *args], capture_output=True, text=True,
                                      env={"PYTHONPATH": str(root)}, cwd=root)
            (root / "fertile_finance.py").write_text("raise ValueError()")
            self.assertEqual(invoke("other").returncode, 64)
            self.assertEqual(invoke(target, "catalog").returncode, 69)
            module.write_text("import sys\nassert sys.flags.isolated and sys.dont_write_bytecode\n"
                              "print(sys.argv[1])\n")
            result = invoke(target, "catalog")
            self.assertEqual(result.returncode, 0, result.stderr)
            self.assertEqual(result.stdout, "catalog\n")
            unified = "fertile_finance.runtime.unified"
            self.assertEqual(invoke(unified, "datasets").returncode, 69)
            self.assertEqual(invoke(unified + ".neural").returncode, 64)
            package = module.parent / "unified"
            package.mkdir()
            (package / "__main__.py").write_text(module.read_text())
            result = invoke(unified, "datasets")
            self.assertEqual(result.returncode, 0, result.stderr)
            self.assertEqual(result.stdout, "datasets\n")


    def test_strategy_service_requires_executables_and_modules_in_its_release(self):
        manifest = Path(__file__).resolve().parents[1] / "scripts/release-manifest.py"
        with TemporaryDirectory() as directory:
            release = Path(directory)
            services = release / "fertile/deploy/services.yaml"
            services.parent.mkdir(parents=True)
            services.write_text("services:\n  - name: finance-strategy-sync\n")

            def rejected_by(name):
                result = subprocess.run(
                    [sys.executable, manifest, "verify", release, "ref", "finance", "web", "frontend"],
                    capture_output=True, text=True, check=False,
                )
                self.assertNotEqual(result.returncode, 0)
                self.assertIn("missing", result.stderr)
                self.assertIn(": " + name, result.stderr)

            for name in ("bin/finance-strategy", "finance/scripts/finance-strategies",
                         "finance/python/fertile_finance/domain/minute_strategy.py",
                         "finance/python/fertile_finance/runtime/strategy_library.py"):
                rejected_by(name)
                asset = release / name
                asset.parent.mkdir(parents=True, exist_ok=True)
                asset.touch()
                if not name.endswith(".py"):
                    rejected_by(name)
                    asset.chmod(0o700)
            # The complete v1 bundle is still accepted for rollback.
            rejected_by("bin/finance-api")
            tool = release / "fertile/scripts/market_seats.py"
            tool.parent.mkdir(parents=True)
            tool.touch()
            reader = "finance/python/fertile_finance/runtime/minute_inputs.py"
            rejected_by(reader)
            (release / reader).touch()
            rejected_by("bin/finance-api")
            # Missing either half (or both) must fail even before hashing.
            tool.unlink()
            rejected_by("fertile/scripts/market_seats.py")
            (release / reader).unlink()
            for consumer in ("paper_feed.py", "decision.py"):
                module = (release / reader).with_name(consumer)
                module.write_text("from .minute_inputs import MinuteInputs\n")
                rejected_by("fertile/scripts/market_seats.py")
                module.unlink()

    def test_host_manifest_checks_managed_features_without_breaking_older_bundles(self):
        manifest = Path(__file__).resolve().parents[1] / "scripts/release-manifest.py"
        with TemporaryDirectory() as directory:
            release = Path(directory)
            scripts = release / "fertile/scripts"
            scripts.mkdir(parents=True)
            deploy = release / "fertile/deploy"
            (deploy / "setup").mkdir(parents=True)
            (deploy / "services.yaml").write_text("services: [host-setup]")
            entry = scripts / "host_setup.py"
            entry.touch()

            def manifest_error():
                result = subprocess.run(
                    [sys.executable, manifest, "verify", release, "ref", "finance", "web", "frontend"],
                    capture_output=True, text=True, check=False,
                )
                self.assertNotEqual(result.returncode, 0)
                return result.stderr

            def missing(name):
                error = manifest_error()
                self.assertIn("missing host console", error)
                self.assertIn(": " + name, error)

            def host_complete():
                self.assertIn("missing deployment executable: bin/finance-api", manifest_error())

            missing("host_drive.py")
            entry.write_bytes(manifest.with_name("host_setup.py").read_bytes())
            for name in ("host_research.py", "production_research_dispatcher.py", "research_routing.py",
                         "research_admission.py", "research_managed.py", "research.js", "production_service.py",
                         "production_policy.py", "production_market.py", "production_backfill.py",
                         "production_status.py", "research_signals.py", "production_jobs.py",
                         "production_market_requests.py", "production_references.py", "host_holder.py",
                         "host_migration.py", "drive_migration.py"):
                missing(name)
                if name == "research.js":
                    (deploy / "setup" / name).touch()
                else:
                    (scripts / name).write_bytes(manifest.with_name(name).read_bytes())
            missing("host_drive.py")
            for name in ("host_drive.py", "host_config.py", "host_smtp.py", "host_strategy.py",
                         "host_gateway.py", "ibkr_config.py", "ibgateway.py", "ibgateway.sh",
                         "ibgateway-java", "install-ibgateway.sh"):
                (scripts / name).write_bytes(manifest.with_name(name).read_bytes())
            missing("host_subaccounts.py")
            (scripts / "host_subaccounts.py").write_bytes(manifest.with_name("host_subaccounts.py").read_bytes())
            missing("host_account_workers.py")
            (scripts / "host_account_workers.py").touch()
            for name in ("index.html", "setup.css", "setup.js", "requirements-sdk.txt"):
                (deploy / "setup" / name).touch()
            commands = release / "finance/scripts"
            commands.mkdir(parents=True)
            for name in ("finance-execute", "finance-execute-live", "finance-decision", "finance-paper-feed"):
                (commands / name).touch(mode=0o700)
            runtime = release / "finance/python/fertile_finance/runtime"
            runtime.mkdir(parents=True)
            (runtime / "live_execution.py").touch()

            (runtime / "accounts").mkdir()
            for path in (scripts / "host_onboarding.py", runtime / "accounts/managed.py",
                         runtime / "accounts/sdk_worker.py"):
                missing(path.name)
                path.write_text("# present\n")
            self.assertIn("missing deployment executable: finance-accounts", manifest_error())
            (commands / "finance-accounts").touch(mode=0o700)
            self.assertIn("missing managed account poller", manifest_error())
            (runtime / "accounts/__main__.py").write_text("--managed")
            self.assertIn("missing managed account SDK worker", manifest_error())
            (runtime / "accounts/sdk_worker.py").write_text("--onboard")
            self.assertIn("missing managed IBKR verification", manifest_error())
            (runtime / "accounts/ibkr.py").write_text("def onboarding(): pass\n")
            self.assertIn("missing managed IBKR enrollment", manifest_error())
            (runtime / "subaccount_coordinator.py").write_text("def onboard_ibkr(): pass\n")
            (runtime / "accounts/sdk_worker.py").write_text("from .errors import category\n# --onboard\n")
            missing("errors.py")
            (runtime / "accounts/errors.py").write_text("def category(error): pass\n")

            # Both original commands are a complete legacy pair.
            host_complete()
            (commands / "finance-execute").write_text("--subaccounts")
            missing("finance-execute-live")
            (commands / "finance-execute-live").write_text("--subaccounts")
            for name in ("account_execution.py", "account_authority.py", "account_gateway.py",
                         "account_signals.py", "account_strategies.py"):
                missing(name)
                (runtime / name).touch()
            host_complete()
            reports = runtime / "ibkr_reports.py"
            for name, statement in (
                ("accounts/ibkr.py", "from ..ibkr_reports import identity"),
                ("paper_gateway.py", "from .ibkr_reports import Reports"),
                ("account_gateway.py", "from .ibkr_reports import milliseconds"),
            ):
                consumer = runtime / name
                initial = consumer.read_text() if consumer.exists() else ""
                consumer.write_text(initial + statement + "\n")
                missing(reports.name)
                consumer.write_text(initial)
            host_complete()
            (runtime / "account_gateway.py").write_text("from .ibkr_reports import milliseconds\n")
            reports.touch()
            missing(reports.name)
            reports.unlink()
            reports.symlink_to(runtime / "account_gateway.py")
            missing(reports.name)
            reports.unlink()
            reports.write_text("def milliseconds(raw): return 0\n")
            host_complete()

    def test_optional_finance_binaries_come_from_selected_cargo_targets(self):
        manifest = Path(__file__).resolve().parents[1] / "scripts/release-manifest.py"
        with TemporaryDirectory() as directory:
            source = Path(directory) / "cargo-metadata.json"
            for declared, expected in (
                (("finance-binance", "finance-hyperliquid", "finance-market-wal", "finance-strategy"),
                 ["finance-binance", "finance-hyperliquid", "finance-market-wal", "finance-strategy"]),
                (("finance-market-wal",), ["finance-market-wal"]),
            ):
                source.write_text(json.dumps({"packages": [{"targets": [
                    *({"name": name, "kind": ["bin"]} for name in declared),
                    {"name": "finance-api", "kind": ["bin"]},
                    {"name": "finance-decision", "kind": ["bin"], "required-features": ["extra"]},
                ]}]}))
                result = subprocess.check_output(
                    [sys.executable, manifest, "optional-bins", "finance", source], text=True,
                )
                self.assertEqual(result.splitlines(), expected)


class RuntimePlan(unittest.TestCase):
    def setUp(self):
        tmp = TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.run = self.root / "run"
        self.logs = self.root / "logs"
        for directory in [self.run, self.logs, self.root / "config"]:
            directory.mkdir()
        for key, value in (("ROOT", self.root), ("RUN", self.run), ("LOGS", self.logs),
                           ("CONF", self.run / "supervisord.conf"), ("SNAPSHOT", self.run / "services.json")):
            patcher = patch.object(ctl, key, value)
            patcher.start()
            self.addCleanup(patcher.stop)
        self.manifest = self.root / "services.yaml"
        env = patch.dict(os.environ, {"FERTILE_SERVICE_MANIFEST": str(self.manifest), "PATH": os.defpath}, clear=True)
        env.start()
        self.addCleanup(env.stop)

    def write(self, **extras):
        svc = {"name": "test", "directory": str(self.root), "command": ["/bin/true"], **extras}
        self.manifest.write_text(json.dumps({"services": [svc]}))

    def releases(self):
        production = ctl.SCRIPTS.parent
        newest, previous = (self.root / "releases" / (commit * 40) for commit in ("a", "b"))
        for release in (newest, previous):
            (release / "fertile/scripts").mkdir(parents=True)
            (release / "fertile/deploy").mkdir()
            shutil.copytree(production / "deploy/supervisor", release / "fertile/deploy/supervisor")
            shutil.copy(production / "scripts/supervision.py", release / "fertile/scripts/supervision.py")
            shutil.copy(production / "deploy/services.yaml", release / "fertile/deploy/services.yaml")
            (release / "fertile/scripts/prepare-web-db.sql").touch()
            (release / "finance/config/collector").mkdir(parents=True)
            (release / "finance/config/collector/cloudbox.yaml").write_text("source: replay\n")
            (release / "web").mkdir()
        (self.root / "current").symlink_to(newest)
        return newest, previous

    def rendered_programs(self, plan):
        ctl.render(plan)
        parser = configparser.RawConfigParser()
        parser.read(self.run / "programs.conf")
        return parser

    def test_worker_uses_the_indicator_binary_from_its_selected_release(self):
        base, previous = self.releases()
        with (patch.dict(os.environ, {"PATH": os.defpath, "FERTILE_MARKET_SOURCE": "replay"}, clear=True),
              patch.object(ctl.shutil, "which", return_value="/bin/true")):
            for release in (base, previous):
                if release == previous:
                    service_releases.select(self.root, base, "finance-backtest-worker", previous)
                services = ctl.build_plan()["services"]
                worker = services["finance-backtest-worker"]
                self.assertFalse(worker["skip"])
                self.assertEqual(worker["env"]["FINANCE_STRATEGY_BIN"], str(release / "bin/finance-strategy"))
                self.assertEqual(worker["command"], [str(release / "finance/scripts/finance-backtest-worker")])
                self.assertEqual(services["finance-backtest-worker-f13"]["skip"], "disabled")
                self.assertEqual(services["finance-live-decision"]["skip"], "disabled")
                self.assertEqual(services["finance-collector-binance"]["skip"], "disabled")

    def test_core_finance_volume_modes_match_their_data_ownership(self):
        self.releases()
        data = self.root / "fixture-data"
        research = data / "research"
        with (patch.dict(os.environ, {"PATH": os.defpath, "FERTILE_MARKET_SOURCE": "replay",
                "FERTILE_DATA_ROOT": str(data), "FERTILE_RESEARCH_ROOT": str(research)}, clear=True),
              patch.object(ctl.shutil, "which", return_value="/bin/true")):
            services = ctl.build_plan()["services"]
        state = data / "finance-state"
        worker_volumes = {str(state / "backtests"): "rw", str(research): "ro"}
        self.assertEqual(services["finance-backtest-worker"]["volumes"], worker_volumes)
        self.assertEqual(services["finance-backtest-worker-f13"]["volumes"], worker_volumes)
        self.assertEqual(services["finance-strategy-sync"]["volumes"], {
            str(data / "private-strategies"): "rw",
        })
        self.assertEqual(services["finance-api"]["volumes"], {
            **worker_volumes,
            str(research / "research-v2"): "rw",
            str(data / "private-strategies"): "rw",
            **{str(state / path): "ro" for path in (
                "bars", "collector", "decisions", "factor-research", "market-projection", "market-wal",
            )},
            str(data / "catalog"): "ro",
        })
        for name, service in services.items():
            if name != "finance-api":
                self.assertNotIn(str(research / "research-v2"), service["volumes"], name)
        self.assertEqual(services["finance-collector"]["volumes"], {
            str(data / "catalog"): "rw",
            str(state / "collector"): "rw",
        })

    def test_research_views_follow_selected_finance_release_and_never_reach_web(self):
        current, previous = self.releases()
        reader = current / "finance/python/fertile_finance/runtime/research/plan_views.py"
        reader.parent.mkdir(parents=True)
        reader.touch()
        path = str(self.root / "run/research-dispatcher/views")
        key = "FINANCE_RESEARCH_VIEWS_ROOT"
        (self.root / "secrets").mkdir()
        shared = self.root / "secrets/web-database.env"
        shared.write_text(f"{key}=/other\n")
        shared.chmod(0o600)
        with (patch.dict(os.environ, {"PATH": os.defpath, "FERTILE_MARKET_SOURCE": "replay",
                                      key: "/ambient"}, clear=True),
              patch.object(ctl.shutil, "which", return_value="/bin/true")):
            services = ctl.build_plan()["services"]
            for name, service in services.items():
                with self.subTest(name=name):
                    if name == "finance-api":
                        self.assertEqual(ctl.local_environment(service)[key], path)
                        self.assertEqual(service["volumes"][path], "ro")
                        self.assertNotIn(str(self.root / "data/research-dispatcher"), service["volumes"])
                    else:
                        self.assertNotIn(path, service["volumes"])
                        self.assertNotIn(key, service["env"])
                        if name == "web":
                            self.assertNotIn(key, ctl.local_environment(service))
            self.assertEqual(services["finance-research-dispatcher"]["skip"], "disabled")
            service_releases.select(self.root, current, "finance-api", previous)
            prior = ctl.build_plan()["services"]["finance-api"]
            self.assertNotIn(key, prior["env"])
            self.assertNotIn(path, prior["volumes"])

    def test_radar_is_private_opt_in_and_has_exactly_one_owner_during_handoff(self):
        self.releases()
        data = self.root / "fixture-data"
        private = self.root / "secrets/market-radar.yaml"
        private.parent.mkdir()
        private.write_text("core: [OFFLINEFIXTURE]\n")
        private.chmod(0o600)
        runtime = self.root / "config/runtime.env"
        runtime.write_text(f"FERTILE_MARKET_SOURCE=replay\nFERTILE_DATA_ROOT={data}\n")
        with (patch.dict(os.environ, {"PATH": os.defpath, "FINANCE_MARKET_RADAR_FILE": "/injected"}, clear=True),
              patch.object(ctl.shutil, "which", return_value="/bin/true")):
            disabled = ctl.build_plan()["services"]["finance-api"]
            self.assertNotIn("FINANCE_MARKET_RADAR_FILE", ctl.local_environment(disabled))
            self.assertNotIn("FINANCE_BACKFILL_HEALTH", ctl.local_environment(disabled))
            self.assertNotIn(str(data / "market-radar"), disabled["volumes"])
            with runtime.open("a") as stream:
                stream.write("FERTILE_ENABLE_MARKET_RADAR=1\n")
            plan = ctl.build_plan()
            services = plan["services"]
            api = services["finance-api"]
            self.assertFalse(api["skip"])
            self.assertEqual(api["volumes"][str(data / "market-radar")], "rw")
            self.assertNotIn("OFFLINEFIXTURE", json.dumps(plan))
            for name, service in services.items():
                self.assertNotIn("FERTILE_ENABLE_MARKET_RADAR", service["env"])
                if name != "finance-api":
                    self.assertNotIn("FINANCE_MARKET_RADAR_FILE", service["env"])
                    self.assertNotIn(str(data / "market-radar"), service["volumes"])
            probe = dict(api, handoff_name="finance-api", pinned=True)
            self.assertNotIn("FINANCE_MARKET_RADAR_FILE", ctl.local_environment(probe))
            self.assertNotIn("FINANCE_BACKFILL_HEALTH", ctl.local_environment(probe))
            serving = ctl.local_environment(dict(api, pinned=True))
            expected = str(self.root / "run/production/backfill.json")
            self.assertEqual(serving["FINANCE_BACKFILL_HEALTH"], expected)
            injected = private.parent / "override.env"
            injected.write_text("FINANCE_BACKFILL_HEALTH=/tmp/wrong-host\n")
            injected.chmod(0o600)
            overridden = ctl.local_environment(dict(api, env_file=injected.name))
            self.assertEqual(overridden["FINANCE_BACKFILL_HEALTH"], expected)
            self.assertEqual(serving["FINANCE_MARKET_RADAR_FILE"], str(private))
            self.assertEqual(serving["FERTILE_MARKET_SOURCE"], "replay")
            private.chmod(0o644)
            with self.assertRaisesRegex(ValueError, "invalid market radar"):
                ctl.local_environment(api)

    def test_radar_preflight_checks_selected_binary_and_rejects_file_swaps_before_launch(self):
        private = self.root / "secrets/market-radar.yaml"
        private.parent.mkdir()
        private.write_text("core: [OFFLINEFIXTURE]\n")
        private.chmod(0o600)
        self.write(name="finance-api", market_radar_volume="${data}/market-radar")
        options = {"FERTILE_ENABLE_MARKET_RADAR": "1", "FERTILE_MARKET_SOURCE": "replay"}

        def planned():
            return ctl.build_plan(release=self.root, settings_overrides=options)["services"]["finance-api"]

        api = planned()
        with patch.object(ctl.subprocess, "run", return_value=Mock(returncode=0)) as run:
            ctl.preflight_market_radar(api)
            self.assertEqual(run.call_args.args[0], ["/bin/true", "check-market-radar"])
            self.assertEqual(run.call_args.kwargs["env"]["FINANCE_MARKET_RADAR_FILE"], str(private))
            self.assertEqual(run.call_args.kwargs["stderr"], subprocess.DEVNULL)
            run.return_value.returncode = 1
            with self.assertRaisesRegex(ValueError, "market radar preflight failed"):
                ctl.preflight_market_radar(api)
            run.side_effect = subprocess.TimeoutExpired("check-market-radar", 15)
            with self.assertRaisesRegex(RuntimeError, "timed out"):
                ctl.preflight_market_radar(api)
        replacement = self.root / "replacement"
        replacement.write_text("{}")
        replacement.chmod(0o600)
        replacement.replace(private)
        with self.assertRaisesRegex(ValueError, "market radar configuration changed"):
            ctl.local_environment(api)
        self.assertNotEqual(planned()["market_radar_version"], api["market_radar_version"])
        private.unlink()
        with self.assertRaisesRegex(ValueError, "market_radar_needs_credentials"):
            ctl.preflight_market_radar(planned())

    def test_market_radar_validates_the_selected_release_and_its_private_file(self):
        options = {"FERTILE_ENABLE_MARKET_RADAR": "1", "FERTILE_MARKET_SOURCE": "replay"}

        def planned():
            return ctl.build_plan(release=self.root, settings_overrides=options)["services"]["finance-api"]

        self.write(name="finance-api")
        self.assertEqual(planned()["skip"], "market_radar_release_incompatible")
        self.write(name="finance-api", market_radar_volume="${data}/market-radar")
        self.assertEqual(planned()["skip"], "market_radar_needs_credentials")
        private = self.root / "secrets/market-radar.yaml"
        private.parent.mkdir()
        real = self.root / "private.yaml"
        real.write_text("{}")
        real.chmod(0o600)
        private.symlink_to(real)
        self.assertEqual(planned()["skip"], "market_radar_invalid_credentials_permissions")
        private.unlink()
        real.rename(private)
        private.chmod(0o640)
        self.assertEqual(planned()["skip"], "market_radar_invalid_credentials_permissions")
        self.assertNotIn("FINANCE_MARKET_RADAR_FILE", planned()["env"])
        options["FERTILE_ENABLE_MARKET_RADAR"] = "yes"
        with self.assertRaisesRegex(ValueError, "FERTILE_ENABLE_MARKET_RADAR"):
            planned()

    def test_web_is_started_even_when_the_worker_is_fatal(self):
        self.releases()
        with (patch.dict(os.environ, {"PATH": os.defpath, "FERTILE_MARKET_SOURCE": "replay"}, clear=True),
              patch.object(ctl.shutil, "which", return_value="/bin/true")):
            plan = ctl.build_plan()
        states = {"postgres": "RUNNING", "finance-backtest-worker": "FATAL", "web": "STOPPED"}
        plan["services"] = {name: plan["services"][name] for name in states}
        self.assertEqual(plan["services"]["web"]["after"], ["postgres"])
        supervisor = Mock()
        supervisor.reloadConfig.return_value = [([], [], [])]
        supervisor.getProcessInfo.side_effect = lambda name: {"statename": states[name]}
        with (patch.object(ctl, "connection", return_value=supervisor),
              patch.object(ctl, "prepare_web") as prepare,
              self.assertRaisesRegex(RuntimeError, "finance-backtest-worker: FATAL")):
            ctl.reconcile(plan)
        prepare.assert_called_once_with(plan)
        supervisor.startProcess.assert_called_once_with("web", True)

    def test_pinned_web_uses_selected_payload_without_reconfiguring_collector(self):
        base, previous = self.releases()
        old = ctl.manifest_rows(previous / "fertile/deploy/services.yaml")
        old["web"] = {key: old["web"][key] for key in ("name", "directory", "command", "live", "ready")}
        (previous / "fertile/deploy/services.yaml").write_text(json.dumps({"services": list(old.values())}))
        with (patch.dict(os.environ, {"PATH": os.defpath, "FERTILE_MARKET_SOURCE": "replay"}, clear=True),
              patch.object(ctl.shutil, "which", return_value="/bin/true")):
            first = ctl.build_plan()
            old_programs = self.rendered_programs(first)
            service_releases.select(self.root, base, "web", previous)
            second = ctl.build_plan()
            new_programs = self.rendered_programs(second)
            with patch.object(ctl.subprocess, "run") as run:
                ctl.prepare_web(second)
            run.assert_not_called()
        web = second["services"]["web"]
        self.assertEqual(web["release"], str(previous))
        self.assertEqual(web["command"][0], str(previous / "bin/web"))
        self.assertEqual(web["role"], "reader")
        self.assertEqual(web["env"]["WEB_AUTO_MIGRATE"], "false")
        self.assertEqual(web["env"]["WEB_STATIC_ROOT"], str(previous / "static"))
        self.assertTrue(web["pinned"])
        self.assertEqual(set(old_programs.sections()), set(new_programs.sections()))
        self.assertNotEqual(dict(old_programs["program:web"]), dict(new_programs["program:web"]))
        for section in set(old_programs.sections()) - {"program:web"}:
            self.assertEqual(dict(old_programs[section]), dict(new_programs[section]))

    def test_projector_and_notifier_capabilities_are_opt_in(self):
        release, _ = self.releases()
        secrets = self.root / "secrets"
        secrets.mkdir()
        config = secrets / "web-notifier.env"
        config.write_text("WEB_SMTP_HOST=relay.example.invalid\nWEB_SMTP_FROM=notice@example.invalid\n"
                          "WEB_SMTP_TO=owner@example.invalid\n")
        config.chmod(0o600)
        with (patch.dict(os.environ, {"PATH": os.defpath, "FERTILE_MARKET_SOURCE": "replay"}, clear=True),
              patch.object(ctl.shutil, "which", return_value="/bin/true")):
            defaults = ctl.build_plan()
            services = defaults["services"]
            self.assertEqual(services["finance-collector"]["source"], "replay")
            for name in ("finance-projector", "web-notifier", "finance-collector-binance",
                         "finance-collector-hyperliquid", "finance-live-decision", "finance-backtest-worker-f13"):
                self.assertEqual(services[name]["skip"], "disabled")
            enabled = ctl.build_plan(settings_overrides={"FERTILE_ENABLE_FINANCE_PROJECTOR": "1",
                                                         "FERTILE_ENABLE_WEB_NOTIFIER": "1"})
            programs = self.rendered_programs(enabled)
            projector = enabled["services"]["finance-projector"]
            notifier = enabled["services"]["web-notifier"]
            self.assertEqual(projector["command"], [
                str(release / "runtime/venv/bin/python"), "-m", "fertile_finance.market_projector",
                "--data-root", str(self.root / "data/replay"), "--wal-bin", str(release / "bin/finance-market-wal"),
            ])
            self.assertEqual(projector["env"]["PYTHONPATH"], str(release / "finance/python"))
            self.assertEqual(projector["volumes"][str(self.root / "data/replay/finance-state/market-wal")], "ro")
            self.assertEqual(notifier["env"]["DATABASE_URL"], enabled["services"]["web"]["env"]["DATABASE_URL"])
            self.assertEqual(programs["program:web-notifier"]["stopwaitsecs"], "75")
            self.assertFalse(notifier["skip"])
            with patch.object(ctl.subprocess, "run", return_value=Mock(returncode=0, stdout="t\n")) as psql:
                ctl.prepare_notifier(enabled)
                self.assertEqual(psql.call_args.kwargs["env"]["PGDATABASE"], notifier["env"]["PGDATABASE"])
                self.assertEqual(psql.call_args.kwargs["env"]["PGUSER"], "fertile_web")
                self.assertIn("replaces_id", psql.call_args.args[0][-1])
                psql.return_value.stdout = "f\n"
                with self.assertRaisesRegex(RuntimeError, "W3 database migrations"):
                    ctl.prepare_notifier(enabled)
        self.assertFalse(any(b"relay.example.invalid" in path.read_bytes()
                             for path in self.run.rglob("*") if path.is_file()))

    def test_managed_smtp_account_is_private_and_preserves_operator_delivery_limits(self):
        from host_config import Config, write
        from host_smtp import MailSetup

        self.releases()
        account = {"host":"smtp.example.test", "port":465, "tls":"implicit",
                   "from":"sender@example.test", "to":"owner@example.test",
                   "username":"fixture-login", "password":"fixture-password"}
        mail = MailSetup(Config(self.root))
        mail.apply({"operation": "save", "account": account})
        enabled = {"FERTILE_ENABLE_WEB_NOTIFIER":"1"}
        with (patch.dict(os.environ, {"PATH":os.defpath, "FERTILE_MARKET_SOURCE":"replay"}, clear=True),
              patch.object(ctl.shutil,"which",return_value="/bin/true"),
              patch("host_smtp.send_test",return_value="accepted")):
            def notifier():
                plan = ctl.build_plan(settings_overrides=enabled)
                for value in (account["host"],account["username"],account["password"],account["to"]):
                    self.assertNotIn(value,json.dumps(plan))
                self.assertNotIn("WEB_SMTP_HOST",ctl.local_environment(plan["services"]["web"]))
                return plan["services"]["web-notifier"]
            self.assertEqual(notifier()["skip"],"needs_credentials")
            mail.apply({"operation":"test"})
            mail.worker.join(3)
            mail.apply({"operation":"apply"})
            self.assertEqual(ctl.build_plan()["services"]["web-notifier"]["skip"],"disabled")
            service=notifier()
            self.assertFalse(service["skip"])
            env=ctl.local_environment(service)
            self.assertEqual(env["WEB_SMTP_HOST"],account["host"])
            self.assertEqual(env["WEB_SMTP_TO"],account["to"])
            self.assertNotIn(account["password"],str(env))
            self.assertEqual(json.loads(Path(env["WEB_SMTP_CREDENTIAL_FILE"]).read_text())["username"],account["username"])
            manual=self.root/"secrets/web-notifier.env"
            previous=(b"WEB_SMTP_HOST=legacy.example.test\nWEB_SMTP_FROM=before@example.test\n"
                      b"WEB_SMTP_TO=other@example.test\nWEB_NOTIFIER_COOLDOWN_SECONDS=120\n")
            write(manual,previous)
            env=ctl.local_environment(notifier())
            self.assertEqual(env["WEB_NOTIFIER_COOLDOWN_SECONDS"],"120")
            self.assertEqual(env["WEB_SMTP_HOST"],account["host"])
            mail.remove()
            self.assertEqual(manual.read_bytes(),previous)
            self.assertEqual(ctl.local_environment(notifier())["WEB_SMTP_HOST"],"legacy.example.test")

    def test_hyperliquid_requires_opt_in_artifacts_and_instance_config(self):
        release, _ = self.releases()
        name = "finance-collector-hyperliquid"
        binary = release / "bin/finance-hyperliquid"
        python = release / "runtime/venv/bin/python"
        config = self.root / "config/hyperliquid.yaml"
        runtime = self.root / "config/runtime.env"

        with patch.dict(os.environ, {"PATH": os.defpath, "FERTILE_MARKET_SOURCE": "replay"}, clear=True):
            self.assertEqual(ctl.build_plan(names=[name])["services"][name]["skip"], "disabled")
            runtime.write_text("FERTILE_ENABLE_FINANCE_HYPERLIQUID=1\n")
            self.assertEqual(ctl.build_plan(names=[name])["services"][name]["skip"], "missing_binary")
            binary.parent.mkdir()
            binary.symlink_to("/bin/true")
            self.assertEqual(ctl.build_plan(names=[name])["services"][name]["skip"], "missing_binary")
            python.parent.mkdir(parents=True)
            python.symlink_to("/bin/true")
            self.assertEqual(ctl.build_plan(names=[name])["services"][name]["skip"], "missing_configuration")
            config.touch()
            plan = ctl.build_plan(names=[name])
            service = plan["services"][name]
            self.assertEqual(service["skip"], "")
            self.assertEqual(service["command"], [str(binary), str(config)])
            self.assertEqual(service["env"]["FINANCE_PYTHON"], str(python))
            self.assertEqual(service["env"]["PYTHONPATH"], str(release / "finance/python"))
            self.assertEqual(service["env"]["FERTILE_DATA_ROOT"], str(self.root / "data/replay"))
            self.assertIn(f"program:{name}", self.rendered_programs(plan))

    def test_container_uses_tini_and_a_foreground_supervisor(self):
        self.write()
        argv = ["/fixture/tini", "-s", "--", sys.executable, str(ctl.SCRIPTS / "supervision.py"), "_container"]
        with patch.object(ctl.shutil, "which", return_value="/fixture/tini"):
            self.assertEqual(ctl.container_command(), argv)
        with patch.object(ctl.shutil, "which", return_value=None), self.assertRaisesRegex(ValueError, "install tini"):
            ctl.container_command()
        process = Mock()
        process.wait.return_value = 24
        process.poll.return_value = 24
        with (patch.object(ctl, "daemon_pid", return_value=0), patch.object(ctl, "wait_daemon") as ready,
              patch.object(ctl, "reconcile") as reconcile, patch.object(ctl.signal, "signal"),
              patch.object(ctl.subprocess, "Popen", return_value=process) as start):
            self.assertEqual(ctl.run_container(), 24)
        self.assertEqual(start.call_args.args[0], [ctl.BINDIR / "supervisord", "-n", "-c", ctl.CONF])
        self.assertEqual(start.call_args.kwargs["env"]["FERTILE_ROOT"], str(self.root))
        ready.assert_called_once_with(process)
        self.assertEqual(tuple(reconcile.call_args.args[0]["services"]), ("test",))

    def test_rendered_launcher_applies_the_service_fd_limit(self):
        self.write(command=[sys.executable, "-c", "import resource; print(resource.getrlimit(resource.RLIMIT_NOFILE))"],
                   limits={"nofile": 640, "stop_seconds": 42})
        programs = self.rendered_programs(ctl.build_plan())
        result = subprocess.run(shlex.split(programs["program:test"]["command"]), cwd=self.root, capture_output=True,
                                text=True, check=True, timeout=5,
                                env={**os.environ, "FERTILE_ROOT": str(self.root)})
        self.assertEqual(result.stdout, "(640, 640)\n")
        self.assertEqual(programs["program:test"]["stopwaitsecs"], "42")

    def test_deployment_evidence_uses_effective_services_only(self):
        def service(commit, **env):
            return dict(enabled=True, skip="", live_url=None, ready_url=None,
                        release=str(self.root / "releases" / (commit * 40)),
                        env={"FERTILE_PROFILE": "stable", "FERTILE_MARKET_SOURCE": "replay",
                             "PRIVATE": "unrelated-value", **env})

        def evidence(**rows):
            # The top-level release can stay behind after an individual upgrade.
            ctl.SNAPSHOT.write_text(json.dumps({"release": service("a")["release"], "services": rows}))
            with patch.object(ctl, "daemon_pid", return_value=0):
                report = ctl.report()
            self.assertNotIn("unrelated-value", json.dumps(report))
            return report["deployment"]

        actual = {"profile": "stable", "market_source": "replay", "release": "b" * 40}
        self.assertEqual(evidence(web=service("b"), worker=service("b"),
                                  projector=dict(service("a"), skip="disabled"),
                                  other=dict(service("a"), enabled=False)), actual)
        self.assertEqual(evidence(web=service("b"), worker=service("a")),
                         dict(actual, release=None))
        self.assertEqual(evidence(web=service("b"), worker=service("b", FERTILE_MARKET_SOURCE="ib")),
                         dict(actual, market_source=None))
        self.assertEqual(evidence(web=service("b"), worker=service("b", FERTILE_PROFILE="cloudbox")),
                         dict(actual, profile=None))
        self.assertEqual(evidence(web=service("b"), worker=dict(service("b"), env={})),
                         dict(actual, profile=None, market_source=None))
        self.assertEqual(evidence(web=dict(service("b"), env=None)), dict(actual, profile=None, market_source=None))
        unpinned = service("b")
        del unpinned["release"]
        self.assertEqual(evidence(web=unpinned), dict(actual, release=None))
        for invalid in ("b", "/other/releases/" + "b" * 40, str(self.root / "releases" / ("z" * 40))):
            self.assertEqual(evidence(web=dict(service("b"), release=invalid)), dict(actual, release=None))
        unknown = dict.fromkeys(actual)
        self.assertEqual(evidence(), unknown)
        self.assertEqual(evidence(web=dict(service("b"), skip="disabled")), unknown)
        self.assertEqual(evidence(web=service("z", FERTILE_PROFILE=["stable"],
                                              FERTILE_MARKET_SOURCE="unrelated-value")), unknown)

    def assert_probe(self, transport, url, agent):
        self.assertEqual(transport.call_count, 1, "the probe must contact only the configured URL")
        request = transport.call_args.args[1]
        self.assertEqual(request.full_url, url)
        version = Path(__file__).resolve().parents[1].joinpath("VERSION").read_text().strip()
        self.assertEqual(request.get_header("User-agent"), f"{agent}/{version}")

    def status_probe(self, url, responses):
        self.write(live=url)
        output = StringIO()
        with (patch.object(sys, "argv", ["fertile", "status", "--json"]), redirect_stdout(output),
              patch.object(ctl, "daemon_pid", return_value=0),
              patch.object(AbstractHTTPHandler, "do_open", side_effect=responses) as transport):
            ctl.main()
        return json.loads(output.getvalue())["services"]["test"]["live"], transport

    def test_status_public_probe_uses_versioned_user_agent(self):
        code, transport = self.status_probe(PUBLIC_PROBE, [probe_response(PUBLIC_PROBE)])
        self.assertEqual(code, 200)
        self.assert_probe(transport, PUBLIC_PROBE, "fertile-supervision")

    def test_invalid_http_response_is_scoped_to_one_probe(self):
        ready = "http://127.0.0.1:8081/healthz/ready"
        self.write(live=LOCAL_PROBE, ready=ready)
        for failure in (BadStatusLine("not ready"), LineTooLong("header line")):
            def reply(_connection, request):
                if request.full_url == ready:
                    raise failure
                return probe_response(request.full_url)

            with (self.subTest(failure=failure), patch.object(ctl, "daemon_pid", return_value=0),
                  patch.object(AbstractHTTPHandler, "do_open", side_effect=reply)):
                result = ctl.report()["services"]["test"]
                self.assertEqual((result["live"], result["ready"]), (200, 0))

    def test_status_reports_redirect_without_contacting_public_target(self):
        responses = [probe_response(LOCAL_PROBE, PUBLIC_PROBE), probe_response(PUBLIC_PROBE)]
        code, transport = self.status_probe(LOCAL_PROBE, responses)
        self.assertEqual(code, 302)
        self.assert_probe(transport, LOCAL_PROBE, "fertile-supervision")

    def test_status_reports_ib_key_wait_without_repeating_private_values(self):
        gateway_dir = self.run / "ibgateway"
        gateway_dir.mkdir()
        (gateway_dir / "state.json").write_text(json.dumps({"state": "waiting_for_2fa",
            "code": "fixture-private-value", "username": "fixture-private-value", "attempts": 0}))
        (self.run / "services.json").write_text(json.dumps({"services": {"ib-gateway": {
            "enabled": True, "skip": "", "live_url": None, "ready_url": None}}}))
        connection = Mock()
        connection.getAllProcessInfo.return_value = [{"name": "ib-gateway", "statename": "RUNNING", "pid": 12}]
        with (patch.object(ctl, "daemon_pid", return_value=10),
              patch.object(ctl, "connection", return_value=connection)):
            for flags in ([], ["--json"]):
                with self.subTest(flags=flags):
                    output = StringIO()
                    with patch.object(sys, "argv", ["fertile", "status", *flags]), redirect_stdout(output):
                        ctl.main()
                    text = output.getvalue()
                    self.assertNotIn("fixture-private-value", text)
                    if flags:
                        status = json.loads(text)["services"]["ib-gateway"]
                        self.assertEqual(status["application_state"], "waiting_for_2fa")
                        self.assertEqual(status["application_code"], "ib_key_confirmation_required")
                    else:
                        self.assertIn("waiting_for_2fa (ib_key_confirmation_required)", text)

    def test_drill_probe_rejects_redirect_without_contacting_public_target(self):
        api = {"live_url": LOCAL_PROBE, "live": 200, "pid": 12}
        responses = [probe_response(LOCAL_PROBE, PUBLIC_PROBE), probe_response(PUBLIC_PROBE)]
        with (patch.object(drill, "running_initial", return_value=(10, {"finance-api": api}, {})),
              patch.object(drill, "identity", side_effect=[10, 12]), patch.object(drill, "os"),
              patch.object(drill.signal, "pidfd_send_signal"), patch.object(drill, "report"),
              patch.object(drill, "wait_status", return_value={"services": {"finance-api": {"pid": 13}}}),
              patch.object(AbstractHTTPHandler, "do_open", side_effect=responses) as transport):
            with self.assertRaisesRegex(RuntimeError, "independent live GET returned HTTP 302"):
                drill.chaos()
        self.assert_probe(transport, LOCAL_PROBE, "fertile-supervisor-drill")

    def test_secret_referenced_by_name_and_validated_at_use(self):
        self.write(env_file="test.env")
        self.assertEqual(ctl.build_plan()["services"]["test"]["skip"], "needs_credentials")
        path = self.root / "secrets/test.env"
        path.parent.mkdir()
        path.write_text("EXAMPLE_VALUE=must-stay-out-of-rendered-files\n")
        path.chmod(0o644)
        self.assertEqual(ctl.build_plan()["services"]["test"]["skip"], "invalid_credentials_permissions")
        path.chmod(0o600)
        plan = ctl.build_plan()
        self.assertFalse(plan["services"]["test"]["skip"])
        ctl.render(plan)
        self.assertFalse(any("must-stay-out-of-rendered-files" in p.read_text()
                             for p in self.run.rglob("*") if p.is_file()))
        path.rename(path.with_suffix(".old"))
        path.symlink_to(path.with_suffix(".old"))
        self.assertEqual(ctl.build_plan()["services"]["test"]["skip"], "invalid_credentials_permissions")
        with self.assertRaises(OSError):
            ctl.read_env(path, secret=True)
        self.write(env_file="ibkr-paper.env")
        with self.assertRaisesRegex(ValueError, "invalid service env_file"):
            ctl.build_plan()

    def test_paper_credential_probe_uses_effective_root(self):
        self.write(ib=True)
        with patch.dict(os.environ, {"FERTILE_ROOT": str(self.root), "FERTILE_MARKET_SOURCE": "ib"}):
            self.assertEqual(ctl.build_plan()["services"]["test"]["skip"], "needs_credentials")
            self.write_ibkr_secret("ibkr-paper.env")
            service = ctl.build_plan()["services"]["test"]
        self.assertEqual(service["skip"], "")
        self.assertEqual(service["ibkr_selection"]["mode"], "paper")
        self.assertEqual(ctl.local_environment(service)["IB_GATEWAY_ADDRESS"], "127.0.0.1:4002")

    def write_ibkr_secret(self, filename="ibkr.env", settings=""):
        path = self.root / "secrets" / filename
        path.parent.mkdir(exist_ok=True)
        path.write_text("IBKR_USERNAME=synthetic-login\nIBKR_PASSWORD=synthetic-password\n" + settings)
        path.chmod(0o600)
        return path

    def test_live_settings_are_loaded_only_into_finance_client_processes(self):
        fixture = self.root / "finance-environment.py"
        fixture.write_text("import os\n"
                           "assert os.environ['IB_ACCOUNT_MODE'] == 'live'\n"
                           "assert os.environ['IB_ALLOWED_ACCOUNT'] == 'U' + str(314159)\n"
                           "assert os.environ['IB_GATEWAY_ADDRESS'] == '127.0.0.1:4001'\n"
                           "assert 'IBKR_PASSWORD' not in os.environ\n")
        self.manifest.write_text(json.dumps({"services": [
            {"name": "finance-api", "command": ["/bin/true"]},
            {"name": "finance-collector", "command": [sys.executable, str(fixture)]},
            {"name": "ib-gateway", "command": ["/bin/true"], "ib": True},
            {"name": "web", "command": ["/bin/true"]},
        ]}))
        account = "U" + str(314_159)
        self.write_ibkr_secret("ibkr-paper.env")
        path = self.write_ibkr_secret(settings=f"IB_ACCOUNT_MODE=live\nIB_ALLOWED_ACCOUNT={account}\n")
        (self.root / "config/runtime.env").write_text("IB_GATEWAY_ADDRESS=localhost:4001\n"
                                                    "IB_GATEWAY_AUTO_RESTART_TIME=02:17\n")
        with patch.dict(os.environ, {"IB_ACCOUNT_MODE": "paper", "IB_ALLOWED_ACCOUNT": "ambient-account"}):
            plan = ctl.build_plan()
        programs = self.rendered_programs(plan)
        private = {account, "synthetic-login", "synthetic-password", "ambient-account"}
        for artifact in self.run.rglob("*"):
            if artifact.is_file():
                rendered = artifact.read_text()
                self.assertFalse(any(value in rendered for value in private))

        services = plan["services"]
        for name in ("finance-api", "finance-collector", "ib-gateway", "web"):
            with self.subTest(name=name):
                service = services[name]
                self.assertEqual(service["skip"], "")
                env = ctl.local_environment(service)
                self.assertTrue({"IBKR_USERNAME", "IBKR_PASSWORD"}.isdisjoint(env))
                if name.startswith("finance-"):
                    self.assertEqual((env["IB_ACCOUNT_MODE"], env["IB_ALLOWED_ACCOUNT"], env["IB_GATEWAY_ADDRESS"]),
                                     ("live", account, "127.0.0.1:4001"))
                else:
                    self.assertTrue({"IB_ACCOUNT_MODE", "IB_ALLOWED_ACCOUNT"}.isdisjoint(env))
        self.assertEqual(ctl.local_environment(services["ib-gateway"])["IB_GATEWAY_AUTO_RESTART_TIME"], "02:17")

        command = shlex.split(programs["program:finance-collector"]["command"])
        subprocess.run(command, env={**os.environ, "FERTILE_ROOT": str(self.root)}, check=True)

        path.rename(path.with_suffix(".old"))
        self.write_ibkr_secret(settings=f"IB_ACCOUNT_MODE=live\nIB_ALLOWED_ACCOUNT=U{271_828}\n")
        with self.assertRaisesRegex(ValueError, "^ibkr_configuration_changed$"):
            ctl.local_environment(services["finance-collector"])

    def test_invalid_unified_ibkr_file_never_falls_back_to_paper(self):
        self.write(ib=True)
        self.write_ibkr_secret("ibkr-paper.env")
        path = self.write_ibkr_secret(settings="IB_ACCOUNT_MODE=live\n")
        self.assertEqual(ctl.build_plan()["services"]["test"]["skip"], "missing_allowed_account")
        path.chmod(0o644)
        self.assertEqual(ctl.build_plan()["services"]["test"]["skip"], "invalid_credentials_permissions")
        with patch.dict(os.environ, {"FERTILE_MARKET_SOURCE": "replay"}):
            self.assertEqual(ctl.build_plan()["services"]["test"]["skip"], "disabled")

    def test_ibkr_files_are_reserved_from_generic_service_environment(self):
        for filename in ("ibkr.env", "ibkr-paper.env"):
            with self.subTest(filename=filename):
                self.write(env_file=filename)
                with self.assertRaisesRegex(ValueError, "invalid service env_file"):
                    ctl.build_plan()

    def test_direct_gateway_settings_read_only_nonsecret_overrides(self):
        runtime = self.root / "config/runtime.env"
        runtime.write_text('IB_GATEWAY_ADDRESS="127.0.0.1:4001"\nIB_GATEWAY_AUTO_RESTART_TIME=01:13\n'
                           'IB_ACCOUNT_MODE=live\nFERTILE_PROFILE=stable\n')
        with patch.dict(os.environ, {"IB_GATEWAY_AUTO_RESTART_TIME": "02:17"}):
            self.assertEqual(gateway_settings(self.root), {
                "IB_GATEWAY_ADDRESS": "127.0.0.1:4001", "IB_GATEWAY_AUTO_RESTART_TIME": "02:17",
            })

    def test_restore_recovery_prevents_all_service_starts_and_switches(self):
        (self.run / "restore-journal.json").write_text("{}")
        for args in (["up"], ["ensure"], ["ensure-up"], ["restart", "test"], ["rollback", "1234567"]):
            with self.subTest(args=args), patch.object(sys, "argv", ["fertile", *args]):
                with self.assertRaisesRegex(RuntimeError, "unfinished restore"):
                    ctl.main()
        with patch.object(sys, "argv", ["fertile", "down"]), patch.object(ctl, "daemon_pid", return_value=0):
            ctl.main()

    def test_host_management_requires_private_marker_regardless_of_radar(self):
        rows = [
            {"name": name, "directory": str(self.root), "command": ["/bin/true"]}
            for name in ("web", "web-notifier", "finance-api")
        ]
        self.manifest.write_text(json.dumps({"services": rows}))
        private = self.root / "secrets"
        private.mkdir(mode=0o700)
        key = "WEB_HOST_SETUP_DIR"
        injected = private / "injected.env"
        injected.write_text(f"{key}=/tmp/forbidden\n")
        injected.chmod(0o600)
        marker = private / "production.enabled"
        for radar in ("0", "1"):
            def plan():
                return ctl.build_plan(settings_overrides={"FERTILE_ENABLE_MARKET_RADAR": radar})["services"]

            self.assertNotIn(key, ctl.local_environment(dict(plan()["web"], env_file=injected.name)))
            marker.write_bytes(b"production-v1\n")
            marker.chmod(0o600)
            active = plan()
            for name, service in active.items():
                env = ctl.local_environment(dict(service, env_file=injected.name))
                if name == "web":
                    self.assertEqual(env[key], str(self.root / "run/production"))
                else:
                    self.assertNotIn(key, env)
            marker.write_bytes(b"test\n")
            with self.assertRaisesRegex(ValueError, "production marker"):
                ctl.local_environment(active["web"])
            marker.unlink()

    def test_profile_mode_and_deterministic_render(self):
        self.write()
        config = self.root / "config/runtime.env"
        config.write_text("FERTILE_PROFILE=stable\nFERTILE_MARKET_SOURCE=replay\n")
        plan = ctl.build_plan()
        self.assertEqual(plan["data"], str(self.root / "data/replay"))
        env = plan["services"]["test"]["env"]
        self.assertEqual((env["FERTILE_PROFILE"], env["PYTHONDONTWRITEBYTECODE"]), ("stable", "1"))
        ctl.render(plan)
        stamp = ctl.CONF.stat().st_mtime_ns
        ctl.render(ctl.build_plan())
        self.assertEqual(stamp, ctl.CONF.stat().st_mtime_ns)
        with patch.dict(os.environ, {"FERTILE_MARKET_SOURCE":"ib"}):
            self.assertEqual(ctl.build_plan()["data"], str(self.root / "data"))
        config.write_text("FERTILE_MARKET_SOURCE=live\n")
        with self.assertRaisesRegex(ValueError, "unsupported"):
            ctl.build_plan()

    def test_optional_web_settings_are_passed_only_to_web(self):
        rows = [{"name": name, "directory": str(self.root), "command": ["/bin/true"]}
                for name in ("web", "finance-api")]
        self.manifest.write_text(json.dumps({"services": rows}))
        settings = {
            "WEB_PUBLIC_ORIGIN": "https://dashboard.example.test",
            "WEB_ADMIN_SESSION_TTL_SECONDS": "300",
            "WEB_CREDENTIAL_DIR": str(self.root / "jwe"),
            "WEB_CREDENTIAL_RECIPIENT_PUBLIC_KEY_FILE": str(self.root / "recipient.pem"),
        }
        services = ctl.build_plan()["services"]
        self.assertTrue(settings.keys().isdisjoint(services["web"]["env"]))
        (self.root / "config/runtime.env").write_text(
            "".join(f"{key}={value}\n" for key, value in settings.items()))
        with patch.dict(os.environ, {"WEB_ADMIN_SESSION_TTL_SECONDS": "120"}):
            services = ctl.build_plan()["services"]
        expected = {**settings, "WEB_ADMIN_SESSION_TTL_SECONDS": "120"}
        self.assertEqual({key: services["web"]["env"][key] for key in settings}, expected)
        self.assertTrue(settings.keys().isdisjoint(services["finance-api"]["env"]))

    def test_guest_board_directory_is_private_and_bound_to_production_web(self):
        rows = [
            {"name": name, "directory": str(self.root), "command": ["/bin/true"]}
            for name in ("web", "web-notifier", "finance-api")
        ]
        self.manifest.write_text(json.dumps({"services": rows}))
        key = "WEB_GUEST_BOARD_DIR"
        secrets = self.root / "secrets"
        secrets.mkdir(mode=0o700)
        unmanaged = ctl.build_plan()["services"]["web"]
        self.assertNotIn(key, ctl.local_environment(unmanaged))
        marker = secrets / "production.enabled"
        marker.write_bytes(b"production-v1\n")
        marker.chmod(0o600)
        with self.assertRaisesRegex(ValueError, "Rebuild"):
            ctl.local_environment(unmanaged)
        board = secrets / "guest-board"
        override = secrets / "override.env"
        override.write_text(f"{key}=/tmp/forbidden\n")
        override.chmod(0o600)
        for radar in ("0", "1"):
            services = ctl.build_plan(settings_overrides={"FERTILE_ENABLE_MARKET_RADAR": radar})["services"]
            web = services["web"]
            self.assertEqual(ctl.local_environment(dict(web, env_file=override.name))[key], str(board))
            self.assertEqual(board.stat().st_mode & 0o777, 0o700)
            for name in ("finance-api", "web-notifier"):
                self.assertNotIn(key, ctl.local_environment(dict(services[name], env_file=override.name)))
        board.chmod(0o755)
        with self.assertRaisesRegex(ValueError, "guest board directory"):
            ctl.local_environment(web)
        board.rmdir()
        board.symlink_to(secrets)
        with self.assertRaisesRegex(ValueError, "guest board directory"):
            ctl.local_environment(web)
        marker.unlink()
        with self.assertRaisesRegex(ValueError, "production marker"):
            ctl.local_environment(web)
        rows[0]["environment"] = {key: "/tmp/forbidden"}
        self.manifest.write_text(json.dumps({"services": rows}))
        with self.assertRaisesRegex(ValueError, "web-only"):
            ctl.build_plan()

    def test_lab_paths_are_paired_and_only_sent_to_the_final_web_service(self):
        rows = [
            {"name": name, "directory": str(self.root), "command": ["/bin/true"]}
            for name in ("web", "web-notifier", "finance-api", "healthwatch")
        ]
        self.manifest.write_text(json.dumps({"services": rows}))
        pair = {"WEB_STRATEGY_LAB_PYTHON": str(self.root / "venv/bin/python"),
                "FERTILE_LAB_ROOT": str(self.root / "private/lab")}
        path = self.root / "config/runtime.env"
        for bad in ({"FERTILE_LAB_ROOT": "/lab"}, dict(pair, FERTILE_LAB_ROOT="."),
                    dict(pair, FERTILE_LAB_ROOT=str(self.root))):
            path.write_text("".join(f"{k}={v}\n" for k, v in bad.items()))
            with self.assertRaisesRegex(ValueError, "strategy lab"):
                ctl.build_plan()
        path.write_text("".join(f"{k}={v}\n" for k, v in pair.items()))
        services = ctl.build_plan()["services"]
        for name, row in services.items():
            env = ctl.local_environment(row)
            self.assertEqual({k: env[k] for k in pair if k in env}, pair if name == "web" else {})
        handoff = dict(services["web"], handoff_name="web")
        self.assertTrue(pair.keys().isdisjoint(ctl.local_environment(handoff)))
        with patch.dict(os.environ, pair):
            self.assertTrue(pair.keys().isdisjoint(ctl.daemon_environment()))
        rows[0]["environment"] = pair
        self.manifest.write_text(json.dumps({"services": rows}))
        with self.assertRaisesRegex(ValueError, "web-only"):
            ctl.build_plan()

    def test_research_library_is_read_only_web_configuration(self):
        rows = [
            {"name": name, "directory": str(self.root), "command": ["/bin/true"]}
            for name in ("web", "web-notifier", "finance-api")
        ]
        self.manifest.write_text(json.dumps({"services": rows}))
        key = "WEB_RESEARCH_LIBRARY_FILE"
        with patch.dict(os.environ):
            os.environ.pop(key, None)
            for service in ctl.build_plan()["services"].values():
                self.assertNotIn(key, service["env"])
            path = self.root / "private" / "library.json"
            (self.root / "config/runtime.env").write_text(f"{key}={path}\n")
            for expected in (path, path.with_name("replacement.json")):
                if expected != path:
                    os.environ[key] = str(expected)
                services = ctl.build_plan()["services"]
                self.assertEqual(services["web"]["env"][key], str(expected))
                for name in ("finance-api", "web-notifier"):
                    self.assertNotIn(key, services[name]["env"])
            self.assertFalse(path.exists())

    def test_calendar_is_forwarded_only_to_the_rendered_web_process(self):
        # The child is a local substitute. No API key or provider is involved.
        probe = ("import json,os; print(json.dumps({k:v for k,v in os.environ.items() "
                 "if k.startswith('WEB_OPENAI_')}))")
        rows = [
            {"name": name, "directory": str(self.root), "command": [sys.executable, "-I", "-B", "-c", probe]}
            for name in ("web", "web-notifier", "finance-api", "finance-backtest-worker", "healthwatch")
        ]
        self.manifest.write_text(json.dumps({"services": rows}))
        settings = {
            "WEB_OPENAI_CALENDAR_MODEL": "offline-provider",
            "WEB_OPENAI_CALENDAR_KEY_FILE": str(self.root / "private/calendar.key"),
            "WEB_OPENAI_CALENDAR_RESERVE_MICROUSD": "100000000",
            "WEB_OPENAI_RATE_CARD": '{"model":"offline-provider"}',
            "WEB_OPENAI_OTHER_RESERVED_MICROUSD": "200000",
        }
        path = self.root / "config/runtime.env"
        for current in ({}, settings, {}):
            path.write_text("".join(f"{k}={v}\n" for k, v in current.items()))
            plan = ctl.build_plan()
            programs = self.rendered_programs(plan)
            for name in plan["services"]:
                command = shlex.split(programs[f"program:{name}"]["command"])
                process = subprocess.run(
                    command, env={"FERTILE_ROOT": str(self.root), "PATH": os.defpath},
                    capture_output=True, text=True, timeout=5, check=True,
                )
                self.assertEqual(json.loads(process.stdout), current if name == "web" else {})
            handoff = dict(plan["services"]["web"], handoff_name="web")
            self.assertTrue(settings.keys().isdisjoint(ctl.local_environment(handoff)))
        with patch.dict(os.environ, settings):
            self.assertTrue(settings.keys().isdisjoint(ctl.daemon_environment()))
        path.write_text("WEB_OPENAI_CALENDAR_KEY=forbidden\n")
        with self.assertRaisesRegex(ValueError, "unknown key"):
            ctl.build_plan()

    def test_rendered_launcher_runs_without_version_in_runtime_directory(self):
        self.write(command=["/bin/echo", "launcher reached fixture"])
        ctl.render(ctl.build_plan())
        config = configparser.RawConfigParser()
        config.read(self.run / "programs.conf")
        command = shlex.split(config["program:test"]["command"])
        self.assertFalse((self.run / "VERSION").exists())
        result = subprocess.run(command, cwd=self.root, capture_output=True, text=True, timeout=5,
                                env={**os.environ, "FERTILE_ROOT": str(self.root), "PYTHONDONTWRITEBYTECODE": "1"})
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(result.stdout, "launcher reached fixture\n")

    def test_data_root_command_matches_service_plan_and_honors_overrides(self):
        self.write()
        config = self.root / "config/runtime.env"
        paper = self.root / "data-paper"
        override = self.root / "data-override"
        cases = (("", {}, self.root / "data"),
                 ("FERTILE_MARKET_SOURCE=replay\n", {}, self.root / "data/replay"),
                 (f'FERTILE_DATA_ROOT="{paper}"\n', {}, paper),
                 (f"FERTILE_DATA_ROOT={paper}\n", {"FERTILE_DATA_ROOT": str(override)}, override))
        for contents, env, expected in cases:
            with self.subTest(expected=expected), patch.dict(os.environ, env):
                config.write_text(contents)
                output = StringIO()
                with patch.object(sys, "argv", ["fertile", "data-root"]), redirect_stdout(output):
                    ctl.main()
                self.assertEqual(output.getvalue(), f"{expected}\n")
                self.assertEqual(ctl.build_plan()["data"], str(expected))

    def test_8080_reserved_and_research_paths_are_owned(self):
        self.write(name="web")
        self.assertEqual(ctl.build_plan()["services"]["web"]["env"]["WEB_PORT"], "8090")
        for key in ("WEB_PORT", "FINANCE_API_PORT", "FINANCE_COLLECTOR_PORT"):
            with patch.dict(os.environ, {key: "8080"}), self.assertRaisesRegex(ValueError, "8080 belongs"):
                ctl.build_plan()
        with patch.dict(os.environ, {"FERTILE_RESEARCH_ROOT": "/home/box/quant-research"}):
            with self.assertRaisesRegex(ValueError, "fertile data/research"):
                ctl.build_plan()

    def test_research_root_accepts_default_and_concrete_children(self):
        self.write()
        base = self.root / "data/research"
        self.assertEqual(ctl.build_plan()["services"]["test"]["env"]["FERTILE_RESEARCH_ROOT"], str(base))
        for path in (base, base / "catalog"):
            with self.subTest(path=path), patch.dict(os.environ, FERTILE_RESEARCH_ROOT=str(path)):
                env = ctl.build_plan()["services"]["test"]["env"]
                self.assertEqual(env["FERTILE_RESEARCH_ROOT"], str(path))

    def test_research_root_rejects_relative_paths_and_escapes(self):
        self.write()
        base = self.root / "data/research"
        base.mkdir(parents=True)
        outside = self.root / "data/other"
        outside.mkdir()
        link = base / "escape"
        link.symlink_to(outside, target_is_directory=True)
        for path in (Path("data/research"), outside, base / "../other", base / "catalog/../other", link):
            with self.subTest(path=path), patch.dict(os.environ, FERTILE_RESEARCH_ROOT=str(path)):
                with self.assertRaisesRegex(ValueError, "fertile data/research"):
                    ctl.build_plan()

    def test_controller_routes_a_legacy_release_to_restored_local_targets(self):
        release = self.root / "releases" / ("a" * 40)
        deployment = release / "fertile/deploy"
        deployment.mkdir(parents=True)
        (release / "fertile/scripts").mkdir()
        (release / "fertile/scripts/prepare-web-db.sql").touch()
        (self.root / "current").symlink_to(release)
        (deployment / "services.yaml").write_text(json.dumps({"services": [
            {"name": "postgres", "command": ["${release}/fertile/scripts/postgres.sh", "foreground"]},
            {"name": "web", "command": ["${release}/bin/web"]},
            {"name": "healthwatch", "command": ["${release}/fertile/scripts/healthwatch"]},
        ]}))
        data = self.root / "restored"
        env = {"PATH": os.defpath, "FERTILE_DATA_ROOT": str(data), "FERTILE_WEB_DATABASE": "web_rollback",
               "FERTILE_RESEARCH_ROOT": str(data / "research")}
        with patch.dict(os.environ, env, clear=True), patch.object(ctl.shutil, "which", return_value="/bin/true"):
            plan = ctl.build_plan()
        pg, web, healthwatch = (plan["services"][name] for name in ("postgres", "web", "healthwatch"))
        self.assertEqual(pg["command"], [str(ctl.SCRIPTS / "postgres.sh"), "foreground"])
        self.assertEqual(pg["env"]["FERTILE_WEB_PEER"], "1")
        self.assertEqual(web["command"], [str(release / "bin/web")])
        self.assertIn("fertile_web@localhost/web_rollback?", web["env"]["DATABASE_URL"])
        self.assertEqual(healthwatch["command"], [str(ctl.SCRIPTS / "healthwatch")])
        self.assertEqual(healthwatch["env"]["FERTILE_RESEARCH_ROOT"], str(data / "research"))
        self.assertEqual(healthwatch["env"]["PGDATABASE"], "web_rollback")
        with (patch.object(ctl.subprocess, "run", return_value=Mock(returncode=0)) as run,
              patch.object(ctl.subprocess, "check_output", side_effect=["1\n", "f\n"])):
            ctl.prepare_web(plan)
        commands = [call.args[0] for call in run.call_args_list]
        self.assertIn("web_database=web_rollback", commands[1])
        self.assertEqual(commands[1][-1], ctl.SCRIPTS / "prepare-web-db.sql")
        self.assertIn('REVOKE CREATE ON DATABASE "web_rollback" FROM fertile_web', commands[2])
        self.assertEqual(commands[3], [release / "bin/web", "migrate"])

    def test_controller_routes_external_rollback_and_rechecks_the_url_at_launch(self):
        _, old = self.releases()
        (self.root / "current").unlink()
        (self.root / "current").symlink_to(old)
        (old / "fertile/scripts/supervision.py").write_text("# legacy launcher fixture\n")
        database = f"web_rollback_{old.name}"
        data = self.root / f"data-paper-rollback-{old.name}"
        url = f"postgresql://fixture:synthetic@rollback.invalid/{database}?sslmode=verify-full"
        env = {"PATH": os.defpath, "FERTILE_MARKET_SOURCE": "replay", "FERTILE_DATA_ROOT": str(data),
               "FERTILE_RESEARCH_ROOT": str(data / "research"), "FERTILE_WEB_DATABASE": database,
               "FERTILE_ROLLBACK_EXTERNAL_DB": "1"}
        with (patch.dict(os.environ, env, clear=True), patch.object(ctl.shutil, "which", return_value="/bin/true"),
              patch.object(ctl, "read_env", return_value={"DATABASE_URL": url}) as credentials):
            plan = ctl.build_plan()
            web = plan["services"]["web"]
            self.assertEqual(plan["release"], str(old))
            self.assertEqual(plan["data"], str(data))
            self.assertEqual(plan["web_database"], "external")
            self.assertNotIn("FERTILE_WEB_PEER", plan["services"]["postgres"]["env"])
            self.assertEqual(web["env"]["PGDATABASE"], database)
            self.assertEqual(web["env_file"], "web-rollback-database.env")
            self.assertNotIn("DATABASE_URL", web["env"])
            self.assertEqual(ctl.local_environment(web)["DATABASE_URL"], url)
            self.assertEqual(credentials.call_args_list, [call(self.root / "secrets/web-rollback-database.env", secret=True)] * 2)
            with patch.object(ctl.subprocess, "run") as process:
                ctl.prepare_web(plan)
            process.assert_not_called()
            programs = self.rendered_programs(plan)
            web_launcher = Path(shlex.split(programs["program:web"]["command"])[1])
            finance_launcher = Path(shlex.split(programs["program:finance-api"]["command"])[1])
            self.assertEqual(web_launcher.read_bytes(), (ctl.SCRIPTS / "supervision.py").read_bytes())
            self.assertEqual(finance_launcher.read_text(), "# legacy launcher fixture\n")
            self.assertNotIn(url, ctl.SNAPSHOT.read_text())
            for values in (
                {}, {"DATABASE_URL": url.replace(database, "web")},
                {"DATABASE_URL": f"{url}&%64bname=web"}, {"DATABASE_URL": url, "PGDATABASE": "web"},
            ):
                with self.subTest(keys=list(values)):
                    credentials.return_value = values
                    for action in (ctl.build_plan, lambda: ctl.local_environment(web)):
                        with self.assertRaisesRegex(ValueError, "explicitly select the restored database") as failure:
                            action()
                        self.assertNotIn("synthetic", str(failure.exception))
            credentials.side_effect = FileNotFoundError
            with self.assertRaises(FileNotFoundError):
                ctl.build_plan()
            with self.assertRaises(FileNotFoundError):
                ctl.local_environment(web)

    def test_old_strategy_worker_restarts_through_current_isolation_guard(self):
        release, _ = self.releases()
        name = "finance-strategy-sync"
        scripts = release / "fertile/scripts"
        shutil.copytree(ctl.SCRIPTS, scripts, dirs_exist_ok=True)
        (scripts / "supervision.py").write_text("print('old launcher')\n")
        manifest = release / "fertile/deploy/services.yaml"
        doc = json.loads(manifest.read_text())
        row = next(row for row in doc["services"] if row["name"] == name)
        row.pop("auto_pull")
        row["command"] = ["/bin/echo", "worker", "--pull-only"]
        manifest.write_text(json.dumps(doc))
        secrets = self.root / "secrets"
        secrets.mkdir(mode=0o700)
        config = secrets / "paper-strategies.conf"
        config.touch(mode=0o600)
        database = secrets / "web-database.env"
        database.touch(mode=0o600)
        url = "DATABASE_URL=postgresql://app:private-test@localhost/"
        database.write_text(url + "web\n")
        env = {"PATH": os.defpath, "FERTILE_ROOT": str(self.root), "FERTILE_MARKET_SOURCE": "replay",
               "FERTILE_ENABLE_STRATEGY_SYNC": "1", "FERTILE_ENABLE_STRATEGY_PUBLISH": "1"}
        with patch.dict(os.environ, env, clear=True), patch.object(ctl.shutil, "which", return_value="/bin/true"):
            programs = self.rendered_programs(ctl.build_plan(names={name}))
        command = shlex.split(programs["program:" + name]["command"])
        self.assertNotIn("private-test", ctl.SNAPSHOT.read_text())
        self.assertEqual(Path(command[1]).read_bytes(), (ctl.SCRIPTS / "supervision.py").read_bytes())

        def launch():
            return subprocess.run(command, env=env, capture_output=True, text=True, timeout=10)

        first = launch()
        self.assertEqual(first.returncode, 0, first.stderr)
        self.assertEqual(first.stdout, "worker\n")
        database.write_text(url + "web_rollback_" + "c" * 40 + "\n")
        retry = launch()
        self.assertNotEqual(retry.returncode, 0)
        self.assertEqual(retry.stdout, "")
        self.assertIn("strategy sync settings changed", retry.stderr)
        self.assertNotIn("private-test", retry.stderr)

    def test_automatic_backup_selects_web_target_without_rendering_credentials(self):
        self.releases()
        url = "postgresql://fixture:synthetic@example.invalid:55444/external_web?sslmode=verify-full"
        secrets = self.root / "secrets"
        secrets.mkdir(exist_ok=True)
        secret = secrets / "web-database.env"
        secret.write_text("DATABASE_URL=" + url)
        secret.chmod(0o600)
        env = {"PATH": os.defpath, "FERTILE_MARKET_SOURCE": "replay"}
        with patch.dict(os.environ, env, clear=True), patch.object(ctl.shutil, "which", return_value="/bin/true"):
            plan = ctl.build_plan()
            self.assertEqual(plan["web_database"], "external")
            watch = plan["services"]["healthwatch"]
            self.assertEqual(watch["env"]["FERTILE_BACKUP_WEB_ENV"], secret.name)
            self.assertFalse({"PGHOST", "PGPORT", "PGDATABASE"} & watch["env"].keys())
            self.assertNotIn(url, json.dumps(plan))
            self.assertNotIn("synthetic", json.dumps(watch))
            self.assertNotIn("FERTILE_BACKUP_WEB_ENV", plan["services"]["finance-api"]["env"])
            from backup_postgres import external_settings
            settings = secrets / "backup-postgres.env"
            settings.write_text("PGHOST=example.invalid\nPGPORT=55444\nPGDATABASE=external_web\n"
                                "PGUSER=backup\nPGSSLMODE=verify-full\n")
            settings.chmod(0o600)
            expected = watch["env"]["FERTILE_BACKUP_DATABASE_ID"]
            with self.assertRaisesRegex(ValueError, "credentials missing"):
                external_settings(self.root, secret.name, expected)
            settings.write_text(settings.read_text() + "PGPASSWORD=synthetic\n")
            self.assertEqual(external_settings(self.root, secret.name, expected)["PGDATABASE"], "external_web")

    def test_external_backup_preserves_sqlx_port_precedence_and_rejects_ambiguous_sockets(self):
        from backup import Box
        from backup_postgres import endpoint_id
        self.releases()
        secrets = self.root / "secrets"
        secrets.mkdir(exist_ok=True)
        (self.root / "data").mkdir(exist_ok=True)
        web = secrets / "web-database.env"
        config = secrets / "backup-postgres.env"
        for path in (web, config):
            path.touch(mode=0o600)
        uri = "postgresql://example.invalid/external_web"
        env = {"PATH": os.defpath, "FERTILE_POSTGRES_PORT": "55464"}
        with patch.dict(os.environ, env, clear=True), patch.object(ctl.shutil, "which", return_value="/bin/true"):
            for extra, target in (("", "55464"), ("PGPORT=55465", "55465")):
                with self.subTest(extra=extra):
                    web.write_text(f"DATABASE_URL={uri}\n{extra}\n")
                    plan = ctl.build_plan()
                    watch = plan["services"]["healthwatch"]["env"]
                    values = "PGHOST=example.invalid\nPGDATABASE=external_web\nPGUSER=backup\nPGPASSWORD=synthetic\n"
                    with patch.dict(os.environ, watch, clear=True):
                        config.write_text(values + "PGPORT=5432\n")
                        with self.assertRaisesRegex(ValueError, "differs from web"):
                            Box()
                        config.write_text(values + f"PGPORT={target}\n")
                        self.assertEqual(Box().pg["PGPORT"], target)
                        web.write_text(f"DATABASE_URL={uri}\nPGPORT=55466\n")
                        with self.assertRaisesRegex(ValueError, "target changed"):
                            Box()
        self.assertEqual(endpoint_id("postgresql://example.invalid:0/web"), "invalid")
        self.assertEqual(endpoint_id("postgresql://%2Ftmp%2Fsock/web?host=other.invalid"), "invalid")
        self.assertNotEqual(endpoint_id("postgresql://localhost/web?host=%2Ftmp%2Fsock"), "invalid")

    def test_ordinary_external_database_keeps_existing_configuration_and_rules(self):
        self.releases()
        env = {"PATH": os.defpath, "FERTILE_MARKET_SOURCE": "replay"}
        url = "postgresql://fixture@normal.invalid/web"
        with (patch.dict(os.environ, env, clear=True), patch.object(ctl.shutil, "which", return_value="/bin/true"),
              patch.object(ctl, "check_secret", return_value=""),
              patch.object(ctl, "read_env", return_value={"DATABASE_URL": url}) as credentials):
            plan = ctl.build_plan()
            self.assertEqual(plan["web_database"], "external")
            web = plan["services"]["web"]
            self.assertEqual(web["env_file"], "web-database.env")
            credentials.assert_called_once_with(self.root / "secrets/web-database.env", secret=True)
            self.assertEqual(ctl.local_environment(web)["DATABASE_URL"], url)
            with patch.dict(os.environ, FERTILE_WEB_DATABASE="web_rollback_fixture"):
                with self.assertRaisesRegex(ValueError, "cannot be combined"):
                    ctl.build_plan()

    def test_switch_only_checks_the_release_and_keeps_services_stopped(self):
        active, target = (self.root / "releases" / (char * 40) for char in ("a", "b"))
        active.mkdir(parents=True)
        (self.root / "current").symlink_to(active)
        for item in ("fertile/scripts/fertile", "fertile/deploy/services.yaml", "bin/web", "bin/finance-api"):
            file = target / item
            file.parent.mkdir(parents=True, exist_ok=True)
            file.touch()
        components = dict.fromkeys(("finance", "web", "frontend"), "c" * 40)
        (target / "manifest.json").write_text(json.dumps({"components": components}))
        with (patch.object(ctl, "daemon_pid", return_value=0), patch.object(ctl, "ensure") as ensure,
              patch.object(ctl, "build_plan", return_value={"default": True, "data": str(self.root / "restored")}),
              patch.object(ctl.subprocess, "run") as verify):
            ctl.rollback(target.name, switch_only=True)
        self.assertEqual((self.root / "current").resolve(), target)
        self.assertEqual(verify.call_args.args[0][2:5], ["verify", target, target.name])
        ensure.assert_not_called()

        with patch.object(ctl, "daemon_pid", return_value=42):
            with self.assertRaisesRegex(RuntimeError, "stop supervisord"):
                ctl.rollback(active.name, switch_only=True)
        self.assertEqual((self.root / "current").resolve(), target)

    def test_database_audit_rebases_inherited_data_roots(self):
        spec = importlib.util.spec_from_file_location("web_database", Path(__file__).with_name("web-database.py"))
        database = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(database)
        caller_env = {
            "PATH": os.defpath,
            "FERTILE_BOX_HOME": str(self.root),
            "FERTILE_ROOT": str(self.root),
            "FERTILE_DATA_ROOT": str(self.root / "data/replay"),
            "FERTILE_RESEARCH_ROOT": str(self.root / "data/research"),
            "WEB_DATABASE_TEST_BIN": "/bin/true",
            "WEB_DATABASE_TEST_CONFIG": str(self.root),
        }

        class ReachedDatabaseInit(Exception):
            pass

        with (patch.dict(os.environ, caller_env, clear=True),
              patch.object(ctl, "ROOT", self.root), patch.object(ctl, "RUN", self.run),
              patch.object(ctl, "check_secret", return_value="needs_credentials"),
              patch.object(ctl.shutil, "which", return_value="/bin/true"),
              patch.object(database, "run", side_effect=ReachedDatabaseInit) as run):
            with self.assertRaises(ReachedDatabaseInit):
                database.audit()

        self.assertEqual(run.call_args.args[-1], "init")
        env = run.call_args.kwargs["env"]
        audit_root = Path(env["FERTILE_ROOT"])
        self.assertNotEqual(audit_root, self.root)
        self.assertEqual(env["FERTILE_DATA_ROOT"], str(audit_root / "data/replay"))
        self.assertEqual(env["FERTILE_RESEARCH_ROOT"], str(audit_root / "data/research"))

    def test_external_group_keeps_legacy_supervisor_untouched(self):
        self.write(name="cloudflared")
        with self.assertRaisesRegex(ValueError, "external to the fertile supervisor"):
            ctl.build_plan()
        self.write()
        api = Mock()
        api.getAllProcessInfo.return_value = [{"name": "edge", "group": "tunnel", "pid": 42, "statename": "RUNNING"}]
        with patch.object(ctl, "connection", return_value=api), patch.object(ctl, "daemon_pid", return_value=1):
            for task in (ctl.ensure, ctl.down):
                with self.assertRaisesRegex(RuntimeError, "Ruler must resolve ownership"):
                    task()
        api.stopProcess.assert_not_called()
        api.reloadConfig.assert_not_called()
        api.shutdown.assert_not_called()

    def test_legacy_bundle_rejects_a_research_queue_without_mutating_it(self):
        plan = {"data": str(self.root / "data"), "release": str(self.root / "old"), "default": True}
        queue = self.root / "data/finance-state/backtests/jobs.sqlite3"
        queue.parent.mkdir(parents=True)
        with sqlite3.connect(queue) as db:
            db.execute("CREATE TABLE jobs (request TEXT)")
            db.execute("INSERT INTO jobs VALUES (?)", ('{"strategy":"DemoStrategy"}',))
        ctl.check_queue_compatibility(plan)
        with sqlite3.connect(queue) as db:
            db.execute("INSERT INTO jobs VALUES (?)", ('{"strategy":"SmaCrossover"}',))
        before = queue.read_bytes()
        with self.assertRaisesRegex(ValueError, "cannot read the existing research queue"):
            ctl.check_queue_compatibility(plan)
        self.assertEqual(queue.read_bytes(), before)


if __name__ == "__main__":
    unittest.main()
