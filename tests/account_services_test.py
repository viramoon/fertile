"""Dry-run both managers and healthwatch without a connected account."""

from datetime import datetime, timezone
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
from tempfile import TemporaryDirectory
import time
import unittest
from unittest.mock import patch

REPO = Path(__file__).resolve().parents[1]
ACCOUNT_WORKER = REPO / "finance/scripts/finance-accounts"
sys.path.insert(0, str(REPO / "scripts"))
import healthwatch as watch
import supervision as ctl
import systemd_units as units
import diagnostic_events as events
import diagnostics as logs


class Services(unittest.TestCase):
    def setUp(self):
        temporary = TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)
        self.release = self.root / "releases" / ("a" * 40)
        self.data = self.root / "data"
        for name in ("config", "run", "secrets", "data"):
            (self.root / name).mkdir(mode=0o700)
        for path in (
            "finance/config/collector",
            "web",
            "fertile/scripts",
            "fertile/deploy",
            "finance/scripts",
        ):
            (self.release / path).mkdir(parents=True)
        shutil.copy(REPO / "deploy/services.yaml", self.release / "fertile/deploy/services.yaml")
        for path in (
            "finance/scripts/finance-accounts",
            "fertile/scripts/diagnostics",
            "fertile/scripts/ibkr_config.py",
            "fertile/scripts/prepare-web-db.sql",
        ):
            (self.release / path).touch()
        for name, source in (("cloudbox", "replay"), ("ib-cloudbox", "ib")):
            (self.release / "finance/config/collector" / f"{name}.yaml").write_text(
                "source: " + source + "\n"
            )
        (self.root / "current").symlink_to(self.release)
        self.start(
            patch.dict(
                os.environ,
                {
                    "PATH": os.defpath,
                    "FERTILE_MARKET_SOURCE": "replay",
                    "FERTILE_DATA_ROOT": str(self.data),
                },
                clear=True,
            )
        )
        self.start(patch.object(ctl, "ROOT", self.root))
        self.start(patch.object(ctl, "RUN", self.root / "run"))
        self.start(patch.object(ctl.shutil, "which", return_value="/bin/true"))
        self.config = self.secret("accounts.json", '{"credentials":"never-listed"}')

    def secret(self, name, text):
        path = self.root / "secrets" / name
        path.write_text(text)
        path.chmod(0o600)
        return path

    def start(self, patcher):
        self.addCleanup(patcher.stop)
        return patcher.start()

    def plan(self, **values):
        return ctl.build_plan(settings_overrides=values)["services"]

    def managed_release(self):
        from runtime_root import MANAGED_ACCOUNTS_MODULE

        module = self.release / MANAGED_ACCOUNTS_MODULE
        module.parent.mkdir(parents=True, exist_ok=True)
        module.write_text("# present\n")
        module.with_name("__main__.py").write_text("--managed")
        module.with_name("sdk_worker.py").write_text("--onboard")
        module.with_name("ibkr.py").write_text("def onboarding(): pass\n")
        (module.parent.parent / "subaccount_coordinator.py").write_text("def onboard_ibkr(): pass\n")
        (self.release / "finance/scripts/finance-accounts").chmod(0o700)
        (self.release / "fertile/scripts/host_setup.py").touch()

    def test_incomplete_sdk_keeps_only_explicit_manual_accounts(self):
        from runtime_root import MANAGED_ACCOUNTS_MODULE

        self.managed_release()
        options = dict(FERTILE_DATA_ROOT=str(self.data / "replay"), FERTILE_MANAGED_ACCOUNTS="1")
        self.assertIn("--managed", self.plan(**options)["finance-accounts"]["command"])
        (self.release / MANAGED_ACCOUNTS_MODULE).with_name("sdk_worker.py").write_text("# legacy\n")
        self.assertEqual(self.plan(**options)["finance-accounts"]["skip"], "disabled")
        manual = self.plan(**options, FERTILE_ENABLE_ACCOUNTS="1")
        poller = manual["finance-accounts"]
        self.assertFalse(poller["skip"])
        self.assertNotIn("--managed", poller["command"])
        self.assertEqual(ctl.local_environment(poller)["FINANCE_ACCOUNTS_FILE"], str(self.config))
        self.assertNotIn("FINANCE_ACCOUNTS_ROOT", manual["finance-api"]["env"])

    def test_production_boot_before_any_credentials_and_channel_hot_discovery(self):
        import install_runtime as installer
        from runtime_root import read_settings

        self.managed_release()
        self.config.unlink()
        file = self.root / "config/runtime.env"
        with patch.object(installer, "ROOT", self.root), patch.object(installer, "CONFIG", file):
            installer.init("production")
            self.assertEqual(read_settings(file)["FERTILE_MANAGED_ACCOUNTS"], "1")
            self.assertEqual(installer.settings()["FERTILE_MARKET_SOURCE"], "replay")
            installer.upgrade_safety()
        with patch.dict(os.environ, {"PATH": os.defpath}, clear=True):
            plan = self.plan()
            poller = plan["finance-accounts"]
            api = plan["finance-api"]
            web = plan["web"]
            replay = self.data / "replay"
            account_dir = self.data / "private-accounts"
            ledger = str(self.data / "private-subaccounts")
            for item in (api, web, poller):
                self.assertFalse(item["skip"])
                self.assertEqual(item["account_mode"], "managed")
                self.assertNotIn("FINANCE_ACCOUNTS_FILE", ctl.local_environment(item))
                self.assertEqual(item["accounts_generation"], poller["accounts_generation"])
            self.assertEqual(api["env"]["FERTILE_DATA_ROOT"], str(replay))
            self.assertEqual(api["env"]["FINANCE_ACCOUNTS_ROOT"], str(self.data))
            self.assertEqual(web["env"]["FERTILE_ENABLE_ACCOUNTS"], "1")
            self.assertNotIn("FINANCE_ACCOUNTS_ROOT", web["env"])
            self.assertEqual(poller["env"]["FERTILE_DATA_ROOT"], str(self.data))
            self.assertEqual(poller["command"][1:], ["--follow", "--managed"])
            self.assertEqual(poller["env"]["FINANCE_ACCOUNTS_SDK"],
                             str(self.root / "strategy-session" / ("sdk-" + self.release.name) / "bin/python"))
            self.assertEqual(api["volumes"][str(account_dir)], "ro")
            self.assertEqual(poller["volumes"][str(account_dir)], "rw")
            self.assertEqual(plan["host-setup"]["volumes"][str(account_dir)], "rw")
            gateways = [
                self.root / path
                for channel in ("paper", "live")
                for path in (f"run/ibgateway-{channel}", f"data/ibgateway-{channel}-channel",
                             f"logs/ibgateway-{channel}")
            ]
            for path in gateways:
                self.assertEqual(plan["host-setup"]["volumes"][str(path)], "rw")
            for name in ("finance-api", "host-setup"):
                self.assertEqual(plan[name]["volumes"][ledger], "rw")
            with patch.object(ctl.subprocess, "run", return_value=subprocess.CompletedProcess([], 0)) as run:
                ctl.preflight_account_worker({"services": plan})
                self.assertEqual(run.call_args.args[0][1:], ["--managed", "--check"])
            units_dir = self.root / "units"
            units_dir.mkdir()
            rendered = units.render(self.root, self.release.name, "trader", "trading", mounts=set())
            host = rendered[units.service_unit("host-setup")]
            for path in (*gateways, ledger, account_dir):
                self.assertIn(f'"{path}"', host)
            self.assertNotIn("ProtectSystem=strict", host)
            self.assertNotIn("ReadOnlyPaths=", host)
            account_dir.mkdir(mode=0o700)
            channels = account_dir / "channels.json"
            channels.write_text('{"paper":{"account":"DU123456"}}')
            channels.chmod(0o600)
            self.secret("production.enabled", "production-v1\n")
            self.secret("ibkr-paper-channel.env", "synthetic-private")
            self.assertNotIn("DU123456", json.dumps(plan))
            self.assertNotIn("synthetic-private", json.dumps(plan))
            self.assertEqual(self.plan()["finance-accounts"], poller)
            with patch.object(units, "UNIT_DIR", units_dir):
                for name in ("finance-accounts", "finance-api", "web"):
                    unit = units.service_unit(name)
                    (units_dir / unit).write_text(rendered[unit])
                    guards = units.installed_observation(self.root, unit, name)
                    with patch.dict(os.environ, guards):
                        units.validate_configured_roots({"services": plan, "data": str(replay)}, name)
                    self.assertFalse(ctl.account_plan_changed(plan[name]))
            with patch.object(installer, "ROOT", self.root), patch.object(installer, "CONFIG", file):
                self.assertRaises(ValueError, installer.upgrade_safety)

    def test_replay_stays_isolated_and_explicit_disable_wins_on_production_upgrade(self):
        self.managed_release()
        replay = str(self.data / "replay")
        disabled = self.plan(FERTILE_DATA_ROOT=replay)
        self.assertEqual(disabled["finance-accounts"]["skip"], "disabled")
        static = self.plan(FERTILE_DATA_ROOT=replay, FERTILE_ENABLE_ACCOUNTS="1")
        self.assertNotIn("--managed", static["finance-accounts"]["command"])
        self.assertNotIn("FINANCE_ACCOUNTS_ROOT", static["finance-api"]["env"])
        self.secret("production.enabled", "production-v1\n")
        migrated = self.plan(FERTILE_DATA_ROOT=replay)
        self.assertIn("--managed", migrated["finance-accounts"]["command"])
        self.assertNotIn("FINANCE_ACCOUNTS_FILE", migrated["finance-accounts"]["env"])
        off = self.plan(FERTILE_DATA_ROOT=replay, FERTILE_ENABLE_ACCOUNTS="0")
        self.assertEqual(off["finance-accounts"]["skip"], "disabled")
        self.assertNotIn("FERTILE_ENABLE_ACCOUNTS", off["web"]["env"])
        self.assertRaisesRegex(ValueError, "separate replay storage", self.plan)

    def test_manual_account_attachments_and_channels_share_one_writer(self):
        self.managed_release()
        data = self.root / "external"
        data.mkdir(mode=0o700)
        plan = self.plan(FERTILE_ENABLE_ACCOUNTS="1", FERTILE_MARKET_SOURCE="ib",
                         FERTILE_DATA_ROOT=str(data), FINANCE_ACCOUNTS_PYTHON=sys.executable)
        poller = plan["finance-accounts"]
        self.assertEqual(poller["account_mode"], "mixed")
        self.assertIn("--managed", poller["command"])
        self.assertEqual(ctl.local_environment(poller)["FINANCE_ACCOUNTS_FILE"], str(self.config))
        self.assertNotIn("FINANCE_ACCOUNTS_SDK", poller["env"])
        self.assertEqual(plan["finance-api"]["env"]["FINANCE_ACCOUNTS_ROOT"], str(data))
        self.config.write_text("changed")
        self.assertTrue(ctl.account_plan_changed(poller))
        self.assertRaisesRegex(ValueError, "configuration changed", ctl.local_environment, poller)

    def test_pinned_worker_rechecks_version_and_writes_private_evidence(self):
        if not ACCOUNT_WORKER.exists():
            self.skipTest("requires the finance submodule")
        extras = {
            "FERTILE_ENABLE_ACCOUNTS": "1",
            "FERTILE_RUN_MODE": "debug",
            "FINANCE_ACCOUNTS_PYTHON": sys.executable,
        }
        statement = self.secret(
            "source",
            json.dumps(
                dict(
                    account="demo",
                    version=1,
                    mode="simulation",
                    identity="synthetic-private",
                    balance=dict(
                        at=time.time_ns() // 1_000_000, currency="USD", equity="100", positions=[]
                    ),
                )
            ),
        )
        self.config.write_text(
            json.dumps(
                dict(
                    accounts=[
                        dict(
                            id="demo",
                            source="statement",
                            type="cash",
                            mode="simulation",
                            currency="USD",
                            options=dict(path=str(statement)),
                        )
                    ]
                )
            )
        )

        def launch(env, action, expected):
            result = subprocess.run(
                [ACCOUNT_WORKER, action],
                env=env,
                timeout=20,
                capture_output=True,
                text=True,
            )
            self.assertEqual(result.returncode, expected, result.stdout + result.stderr)
            self.assertNotIn("synthetic-private", result.stdout + result.stderr)

        old = ctl.local_environment(self.plan(**extras)["finance-accounts"])
        launch(old, "--check", 0)
        replacement = self.secret("replacement", self.config.read_text())
        replacement.replace(self.config)
        for option in ("--check", "--once"):
            launch(old, option, 2)
        self.assertFalse((self.data / "private-accounts").exists())
        current = ctl.local_environment(self.plan(**extras)["finance-accounts"])
        launch(current, "--once", 0)
        launch(current, "--once", 0)
        cfg = events.load(self.root, current)
        summary = logs.report(cfg, 1, None, time.time_ns() // 1_000_000)
        self.assertEqual(summary["invalid_segments"], 0)
        self.assertEqual(summary["records"], 2)
        for file in cfg.directory.glob("*.jsonl"):
            self.assertNotIn("synthetic-private", file.read_text())

    def test_opt_in_and_scope_are_separate(self):
        off = self.plan()
        for name in ("finance-accounts", "diagnostics"):
            self.assertEqual(off[name]["skip"], "disabled")
        self.assertNotIn("FERTILE_ENABLE_ACCOUNTS", off["web"]["env"])
        enabled = self.plan(
            FERTILE_ENABLE_ACCOUNTS="1",
            FERTILE_RUN_MODE="observation",
            FINANCE_ACCOUNTS_PYTHON="/example/sdk/python",
            FERTILE_LOG_REMOTE="private:log",
        )
        self.assertNotIn("never-listed", json.dumps(enabled))
        for name, row in enabled.items():
            env = ctl.local_environment(row) if not row["skip"] else row["env"]
            self.assertEqual("FINANCE_ACCOUNTS_FILE" in env, name == "finance-accounts")
            self.assertEqual("FINANCE_ACCOUNTS_PYTHON" in env, name == "finance-accounts")
            self.assertEqual("FERTILE_ENABLE_ACCOUNTS" in env, name in ("web", "finance-api"))
            self.assertEqual("FERTILE_LOG_REMOTE" in env, name == "diagnostics")
        for name in ("finance-accounts", "diagnostics"):
            self.assertFalse(enabled[name]["skip"])
            self.assertEqual(enabled[name]["env"]["FERTILE_RUN_MODE"], "observation")
        for name, mode in (("finance-accounts", "rw"), ("finance-api", "ro")):
            self.assertEqual(enabled[name]["volumes"][str(self.data / "private-accounts")], mode)
        self.assertNotIn(str(self.data / "private-accounts"), enabled["web"]["volumes"])
        ledger = str(self.data / "private-subaccounts")
        self.assertFalse(any(ledger in row["volumes"] for row in off.values()))
        self.assertEqual({name: row["volumes"][ledger] for name, row in enabled.items()
                          if ledger in row["volumes"]}, {"finance-api": "rw", "host-setup": "rw"})
        self.assertEqual(self.plan(FERTILE_ENABLE_ACCOUNTS="1")["diagnostics"]["skip"], "disabled")
        self.assertFalse(self.plan(FERTILE_LOG_REMOTE="private:logs")["diagnostics"]["skip"])
        self.assertRaises(ValueError, self.plan, FERTILE_ENABLE_ACCOUNTS="true")
        self.assertRaises(ValueError, self.plan, FERTILE_RUN_MODE="verbose")

    def test_views_lab_smtp_and_account_ledger_use_separate_roles(self):
        reader = self.release / "finance/python/fertile_finance/runtime/research/plan_views.py"
        reader.parent.mkdir(parents=True)
        reader.touch()
        self.secret(
            "web-smtp-primary.env",
            "WEB_SMTP_HOST=mail.example.test\nWEB_SMTP_FROM=draft@example.test\n"
            "WEB_SMTP_TO=notice@example.test\nWEB_SMTP_PORT=465\nWEB_SMTP_TLS=implicit\n"
            "WEB_SMTP_CREDENTIAL_FILE=/private/fixture\n",
        )
        self.secret(
            "web-database.env",
            "FINANCE_RESEARCH_VIEWS_ROOT=/wrong\nFERTILE_LAB_ROOT=/other\n"
            "FERTILE_ENABLE_ACCOUNTS=1\nFINANCE_ACCOUNTS_FILE=/wrong\n",
        )
        lab = str(self.root / "lab")
        views = str(self.root / "run/research-dispatcher/views")
        ledger = str(self.data / "private-subaccounts")
        selected = dict(
            FERTILE_ENABLE_WEB_NOTIFIER="1",
            FERTILE_LAB_ROOT=lab,
            WEB_STRATEGY_LAB_PYTHON=str(self.release / "fertile/scripts/strategy-lab-python"),
        )
        for accounts in ("0", "1"):
            plan = self.plan(**selected, FERTILE_ENABLE_ACCOUNTS=accounts)
            self.assertFalse(plan["web-notifier"]["skip"])
            self.assertNotIn("mail.example.test", json.dumps(plan))
            for name, row in plan.items():
                with self.subTest(accounts=accounts, service=name):
                    env = ctl.local_environment(row) if not row["skip"] else row["env"]
                    self.assertEqual(env.get("FERTILE_LAB_ROOT"), lab if name == "web" else None)
                    self.assertEqual(env.get("FINANCE_RESEARCH_VIEWS_ROOT"), views if name == "finance-api" else None)
                    self.assertEqual(row["volumes"].get(views), "ro" if name == "finance-api" else None)
                    self.assertEqual(env.get("WEB_SMTP_HOST"), "mail.example.test" if name == "web-notifier" else None)
                    self.assertEqual("FERTILE_ENABLE_ACCOUNTS" in env, accounts == "1" and name in ("finance-api", "web"))
                    self.assertEqual(
                        row["volumes"].get(ledger),
                        "rw" if accounts == "1" and name in ("finance-api", "host-setup") else None,
                    )
        for path in (ledger, views, self.root / "strategy-session", self.data / "private-accounts"):
            with self.subTest(path=path), self.assertRaisesRegex(ValueError, "strategy lab"):
                self.plan(**{**selected, "FERTILE_LAB_ROOT": str(path)})

    def test_managed_accounts_share_the_selected_ledger_but_keep_both_market_roots_private(self):
        self.secret("host-setup.enabled", "primary-v1\n")
        self.secret("production.enabled", "production-v1\n")
        self.secret("web.env", "WEB_ADMIN_TOKEN=fixture\n")
        (self.release / "fertile/scripts/host_setup.py").touch()
        data = self.root / "other-data"
        data.mkdir(mode=0o700)
        settings = dict(
            FERTILE_MARKET_SOURCE="ib",
            FERTILE_ENABLE_ACCOUNTS="1",
            FERTILE_DATA_ROOT=str(data),
            FERTILE_LAB_ROOT=str(self.root / "lab"),
            WEB_STRATEGY_LAB_PYTHON=str(self.release / "fertile/scripts/strategy-lab-python"),
        )
        services = self.plan(**settings)
        for name in ("host-setup", "finance-api", "finance-accounts", "web"):
            row = services[name]
            self.assertFalse(row["skip"], name)
            env = ctl.local_environment(row)
            self.assertEqual(env["FERTILE_DATA_ROOT"], str(data))
            self.assertEqual("FINANCE_ACCOUNTS_FILE" in env, name == "finance-accounts")
            self.assertEqual("FERTILE_LAB_ROOT" in env, name == "web")
            self.assertEqual(
                env.get("WEB_HOST_SETUP_DIR"), str(self.root / "run/production") if name == "web" else None
            )
            self.assertEqual(
                row["volumes"].get(str(data / "private-subaccounts")),
                "rw" if name in ("finance-api", "host-setup") else None,
            )
            self.assertNotIn(str(self.data / "private-subaccounts"), row["volumes"])
        for base in (self.data, data):
            for area in ("market-radar", "private-accounts", "private-subaccounts"):
                with self.subTest(base=base, area=area), self.assertRaisesRegex(ValueError, "strategy lab"):
                    self.plan(**{**settings, "FERTILE_LAB_ROOT": str(base / area / "lab")})

    def test_strategy_sync_is_private_pull_only_until_explicit_publication(self):
        name = "finance-strategy-sync"
        setting = {"FERTILE_ENABLE_STRATEGY_SYNC": "1"}
        self.assertEqual(self.plan()[name]["skip"], "disabled")
        self.assertTrue(self.plan(**setting)[name]["skip"])
        path = self.secret("paper-strategies.conf", "synthetic-private-material")
        enabled = self.plan(**setting)
        self.assertFalse(enabled[name]["skip"])
        self.assertIn("--pull-only", enabled[name]["command"])
        self.assertEqual(enabled[name]["command"][0], str(self.release / "finance/scripts/finance-strategies"))
        self.assertEqual(enabled[name]["env"]["FINANCE_PYTHON"], str(self.release / "runtime/venv/bin/python"))
        self.assertEqual(enabled[name]["env"]["FINANCE_STRATEGY_BIN"], str(self.release / "bin/finance-strategy"))
        for service, row in enabled.items():
            self.assertEqual(str(self.data / "private-strategies") in row["volumes"],
                             service in ("finance-api", name))
            self.assertEqual(str(path) in row["command"], service == name)
            self.assertNotIn("synthetic-private-material", json.dumps(row))
            self.assertNotIn("FERTILE_ENABLE_STRATEGY_PUBLISH", row["env"])
            self.assertNotIn("FERTILE_ENABLE_STRATEGY_SYNC", row["env"])
        publish = self.plan(**setting, FERTILE_ENABLE_STRATEGY_PUBLISH="1")[name]
        self.assertNotIn("--pull-only", publish["command"])
        self.assertIn("--follow", publish["command"])
        self.assertRaises(ValueError, self.plan, FERTILE_ENABLE_STRATEGY_PUBLISH="1")
        self.assertRaises(ValueError, self.plan, FERTILE_ENABLE_STRATEGY_SYNC="true")
        path.chmod(0o644)
        self.assertEqual(self.plan(**setting)[name]["skip"], "invalid_credentials_permissions")
        path.chmod(0o600)
        alias = path.with_suffix(".backup")
        alias.hardlink_to(path)
        self.assertEqual(self.plan(**setting)[name]["skip"], "invalid_credentials_permissions")
        path.unlink()
        path.symlink_to(alias)
        self.assertEqual(self.plan(**setting)[name]["skip"], "invalid_credentials_permissions")

    def test_host_manual_pull_cannot_override_a_managed_strategy_service(self):
        self.secret("paper-strategies.conf", "synthetic-private-material")
        key = "FERTILE_HOST_SYNC_MANAGED"
        self.assertEqual(self.plan()["host-setup"]["env"][key], "1")
        (self.root / "config/runtime.env").write_text("FERTILE_ENABLE_STRATEGY_SYNC=0\n")
        self.assertEqual(self.plan()["host-setup"]["env"][key], "0")
        for publish in ("0", "1"):
            with patch.dict(os.environ, FERTILE_ENABLE_STRATEGY_SYNC="1",
                            FERTILE_ENABLE_STRATEGY_PUBLISH=publish):
                services = self.plan()
                self.assertEqual(services["host-setup"]["env"][key], "1")
                for name, row in services.items():
                    if name != "host-setup":
                        self.assertNotIn(key, row["env"])

    def test_only_enabled_manual_console_needs_the_external_target_guard(self):
        from runtime_root import host_database_binding, strategy_database_version

        name = "host-setup"
        managed = "FERTILE_HOST_SYNC_MANAGED"
        binding = "FERTILE_HOST_SYNC_DB_VERSION"
        runtime = self.root / "config/runtime.env"
        runtime.write_text("FERTILE_ENABLE_STRATEGY_SYNC=0\nFERTILE_ENABLE_STRATEGY_PUBLISH=0\n")
        endpoint = "DATABASE_URL=postgresql://app:synthetic@external.invalid/"
        target = self.secret("web-database.env", endpoint + "web\n")

        def console():
            plan = ctl.build_plan(names={name})
            self.assertNotIn("synthetic", json.dumps(plan))
            row = plan["services"][name]
            self.assertNotIn("DATABASE_URL", row["env"])
            self.assertIsNone(row["env_file"])
            return row

        deny = AssertionError("unrelated or disabled service read database credentials")
        with patch.object(ctl, "read_env", side_effect=deny):
            self.assertEqual(console()["skip"], "disabled")
            self.secret("host-setup.enabled", "enabled")
            self.assertEqual(console()["skip"], "missing_configuration")
            (self.release / "fertile/scripts/host_setup.py").touch()
            self.secret("web.env", "WEB_ADMIN_TOKEN=fixture\n")
            ctl.build_plan(names={"finance-api", "finance-strategy-sync"})
            with patch.dict(os.environ, FERTILE_ENABLE_STRATEGY_SYNC="1"):
                self.assertEqual(console()["env"][managed], "1")
        normal = console()
        self.assertFalse(normal["skip"])
        self.assertEqual(normal["env"][managed], "0")
        self.assertEqual(
            normal["env"][binding], host_database_binding(strategy_database_version(self.root))
        )
        self.assertRegex(normal["env"][binding], r"^[a-f0-9]{64}$")
        for other, row in self.plan().items():
            if other != name:
                self.assertNotIn(binding, row["env"])
        database = "web_rollback_" + "a" * 40
        for content in (
            endpoint + database,
            endpoint + database.replace("_", "%5F"),
            endpoint + "web?%64bname=" + database,
            endpoint + "web\nPGDATABASE=" + database,
            "DATABASE_URL=",
            "DATABASE_URL=invalid",
            "DATABASE_URL=postgres://bad host/web",
            endpoint + "web%ZZ",
            endpoint + "web#fragment",
            "DATABASE_URL=postgresql://host:bad/web",
            "DATABASE_URL=postgresql://[",
            "broken assignment",
        ):
            with self.subTest(content=content):
                target.write_text(content + "\n")
                row = console()
                self.assertFalse(row["skip"])
                self.assertEqual(row["env"][managed], "1")
                self.assertNotIn(binding, row["env"])
        target.write_text(endpoint + "web\n")
        target.chmod(0o640)
        self.assertEqual(console()["env"][managed], "1")

    def test_systemd_exec_uses_calendar_only_from_the_web_runtime_selection(self):
        import systemd_runtime as manager

        settings = {
            "WEB_OPENAI_CALENDAR_KEY_FILE": str(self.root / "secrets/calendar.key"),
            "WEB_OPENAI_CALENDAR_MODEL": "offline-provider",
            "WEB_OPENAI_CALENDAR_RESERVE_MICROUSD": "1",
        }
        self.secret("web-database.env", "WEB_OPENAI_CALENDAR_MODEL=injected\n")
        self.secret("web-notifier.env", "WEB_SMTP_HOST=offline\nWEB_SMTP_FROM=a\nWEB_SMTP_TO=b\n")
        (self.release / "bin").mkdir()
        (self.release / "bin/web-notifier").touch()
        runtime = self.root / "config/runtime.env"
        with (
            patch.object(ctl, "SCRIPTS", self.release / "fertile/scripts"),
            patch.object(ctl, "daemon_pid", return_value=0),
            patch.object(manager, "require_start"),
            patch.object(manager.os, "chdir"),
            patch.object(manager.os, "execvpe") as launch,
        ):
            for current in ({}, settings, {}):
                runtime.write_text(
                    "FERTILE_MARKET_SOURCE=replay\nFERTILE_ENABLE_WEB_NOTIFIER=1\n"
                    + "".join(f"{key}={value}\n" for key, value in current.items())
                )
                for service in ("web", "web-notifier", "finance-api"):
                    launch.reset_mock()
                    with patch.dict(os.environ, WEB_OPENAI_CALENDAR_MODEL="shell-override"), \
                         patch.object(sys, "argv", ["systemd_runtime.py", "run", service]):
                        manager.main()
                    launch.assert_called_once()
                    env = launch.call_args.args[2]
                    self.assertEqual({key: env[key] for key in settings if key in env},
                                     current if service == "web" else {})
        units_text = units.render(self.root, self.release.name, "fertile", "fertile", mounts=set())
        self.assertNotIn("WEB_OPENAI_CALENDAR_", "".join(units_text.values()))

    def test_auto_pull_is_quiet_until_configured_and_never_grants_publication(self):
        name = "finance-strategy-sync"
        self.secret("backup-rclone.conf", "unrelated-backup")
        self.secret("diagnostics-rclone.conf", "unrelated-logs")
        offline = self.plan()[name]
        self.assertEqual((offline["strategy_mode"], offline["skip"]), ("auto_pull", "disabled"))
        self.assertFalse(ctl.strategy_plan_changed(offline))
        self.assertEqual(self.plan(FERTILE_ENABLE_STRATEGY_SYNC="1")[name]["skip"], "needs_credentials")
        self.assertFalse((self.data / "private-strategies").exists())
        path = self.secret("paper-strategies.conf", "private-fixture")
        self.assertTrue(ctl.strategy_plan_changed(offline))
        for profile in ("cloudbox", "stable"):
            service = self.plan(FERTILE_PROFILE=profile)[name]
            self.assertEqual((service["strategy_mode"], service["skip"]), ("auto_pull", ""))
            self.assertEqual(service["command"][-2:], ["--follow", "--pull-only"])
            self.assertNotIn("FERTILE_ENABLE_STRATEGY_SYNC", service["strategy_overrides"])
            self.assertNotIn("private-fixture", json.dumps(service))
            self.assertFalse(ctl.strategy_plan_changed(service))
            ctl.local_environment(service)
        path.write_text("refreshed-fixture")
        self.assertFalse(ctl.strategy_plan_changed(service))
        path.chmod(0o644)
        self.assertTrue(ctl.strategy_plan_changed(service))
        self.assertEqual(self.plan()[name]["skip"], "invalid_credentials_permissions")
        self.assertRaisesRegex(ValueError, "settings changed", ctl.local_environment, service)
        for invalid in ("", "true", "auto", "2"):
            with self.assertRaisesRegex(ValueError, "0 or 1"):
                self.plan(FERTILE_ENABLE_STRATEGY_SYNC=invalid)
        self.assertRaisesRegex(ValueError, "publication", self.plan, FERTILE_ENABLE_STRATEGY_PUBLISH="1")
        self.assertRaisesRegex(ValueError, "publication", self.plan,
                               FERTILE_ENABLE_STRATEGY_SYNC="0", FERTILE_ENABLE_STRATEGY_PUBLISH="1")

    def test_auto_pull_reports_lost_credentials_or_tools_without_blocking_core(self):
        name = "finance-strategy-sync"
        cache = self.data / "private-strategies"
        cache.mkdir(mode=0o700)
        (cache / ".destination").write_text("synthetic-binding")
        (cache / ".verified").write_text("last-receipt")
        self.assertEqual(self.plan()[name]["skip"], "needs_credentials")
        self.secret("paper-strategies.conf", "private-fixture")
        with patch.object(ctl.shutil, "which", side_effect=lambda cmd, **kw: (
            None if cmd == "rclone" else "/bin/true"
        )):
            services = self.plan()
            self.assertEqual(services[name]["skip"], "missing_binary")
            for core in ("finance-api", "finance-collector", "web"):
                self.assertFalse(services[core]["skip"], core)
        self.assertFalse(self.plan()[name]["skip"])
        self.assertEqual((cache / ".verified").read_text(), "last-receipt")
        lstat = Path.lstat

        def guard(path):
            self.assertNotEqual(path, self.root / "secrets/paper-strategies.conf")
            self.assertNotEqual(path, cache / ".destination")
            return lstat(path)

        with patch.object(Path, "lstat", guard):
            for settings, mode in (
                ({"FERTILE_ENABLE_STRATEGY_SYNC": "0"}, "disabled"),
                ({"FERTILE_WEB_DATABASE": "web_rollback_" + "b" * 40}, "isolated"),
            ):
                service = self.plan(**settings)[name]
                self.assertEqual((service["strategy_mode"], service["skip"]), (mode, "disabled"))

    def test_auto_pull_rechecks_policy_on_restart_and_preserves_startup_overrides(self):
        name = "finance-strategy-sync"
        self.secret("paper-strategies.conf", "private-fixture")
        runtime = self.root / "config/runtime.env"
        automatic = self.plan()[name]
        for change in (
            "FERTILE_WEB_DATABASE=web_rollback_" + "a" * 40,
            "FERTILE_ENABLE_STRATEGY_SYNC=0",
            "FERTILE_ENABLE_STRATEGY_PUBLISH=1",
            "FERTILE_ENABLE_STRATEGY_SYNC=1\nFERTILE_ENABLE_STRATEGY_PUBLISH=1",
        ):
            runtime.write_text(change + "\n")
            self.assertTrue(ctl.strategy_plan_changed(automatic), change)
            self.assertRaisesRegex(ValueError, "settings changed", ctl.local_environment, automatic)
        with patch.dict(os.environ, FERTILE_ENABLE_STRATEGY_SYNC="0", FERTILE_ENABLE_STRATEGY_PUBLISH="0"):
            stopped = self.plan()[name]
            self.assertEqual(stopped["skip"], "disabled")
        runtime.write_text("FERTILE_ENABLE_STRATEGY_SYNC=0\n")
        with patch.dict(os.environ, FERTILE_ENABLE_STRATEGY_SYNC="1"):
            reader = self.plan()[name]
        self.assertFalse(ctl.strategy_plan_changed(reader))
        self.assertIn("--pull-only", reader["command"])
        runtime.write_text("")
        self.assertFalse(ctl.strategy_plan_changed(automatic))
        ctl.check_observer_restart(name, automatic, {"services": self.plan()})

    def test_supervisor_reports_when_an_offline_plan_can_now_auto_pull(self):
        name = "finance-strategy-sync"
        snapshot = self.root / "run/services.json"
        snapshot.write_text(json.dumps(ctl.build_plan(names={name})))
        with patch.object(ctl, "SNAPSHOT", snapshot), patch.object(ctl, "daemon_pid", return_value=0):
            report = ctl.report()
            item = report["services"][name]
            self.assertEqual((item["strategy_mode"], item["state"]), ("auto_pull", "disabled"))
            probe = f"service:{name}:process"
            self.assertEqual(watch.service_checks(report)[probe]["state"], "skipped")
            self.secret("paper-strategies.conf", "private-fixture")
            stale = ctl.report()
            self.assertEqual(stale["services"][name]["state"], "CONFIG_DRIFT")
            self.assertEqual(watch.service_checks(stale)[probe]["state"], "failed")
            self.assertNotIn("private-fixture", json.dumps(stale))
            snapshot.write_text(json.dumps(ctl.build_plan(names={name})))
            self.assertEqual(ctl.report()["services"][name]["state"], "STOPPED")

    def test_offline_supervisor_ignores_unrelated_market_and_path_changes(self):
        name = "finance-strategy-sync"
        runtime = self.root / "config/runtime.env"
        snapshot = self.root / "run/services.json"
        with (
            patch.dict(os.environ, {"PATH": os.defpath}, clear=True),
            patch.object(ctl, "SNAPSHOT", snapshot),
            patch.object(ctl, "daemon_pid", return_value=0),
        ):
            for settings in ("", "FERTILE_ENABLE_STRATEGY_SYNC=0\n",
                             "FERTILE_WEB_DATABASE=web_rollback_" + "f" * 40 + "\n"):
                runtime.write_text(settings)
                snapshot.write_text(json.dumps(ctl.build_plan(names={name})))
                runtime.write_text(settings + "FERTILE_MARKET_SOURCE=replay\n")
                report = ctl.report()
                self.assertEqual(report["services"][name]["state"], "disabled")
                probe = f"service:{name}:process"
                self.assertEqual(watch.service_checks(report)[probe]["state"], "skipped")

    def test_external_rollback_pauses_auto_pull_and_fences_existing_launchers(self):
        import systemd_runtime as manager

        name = "finance-strategy-sync"
        self.secret("paper-strategies.conf", "private-fixture")
        (self.release / "finance/scripts/finance-strategies").touch()
        private = "DATABASE_URL=postgresql://app:synthetic@localhost/"
        database = "web_rollback_" + "b" * 40
        web = self.secret("web-database.env", private + "ordinary\n")
        reader = self.plan()[name]
        writer = self.plan(FERTILE_ENABLE_STRATEGY_SYNC="1", FERTILE_ENABLE_STRATEGY_PUBLISH="1")[name]
        with patch.object(ctl, "read_env", side_effect=AssertionError("launcher must not read web secrets")):
            for service in (reader, writer):
                self.assertNotIn("DATABASE_URL", ctl.local_environment(service))
                self.assertNotIn("synthetic", json.dumps(service))
        with (
            patch.object(ctl, "SCRIPTS", self.release / "fertile/scripts"),
            patch.object(manager, "UNIT_DIR", self.root),
            patch.object(ctl, "daemon_pid", return_value=0),
        ):
            for target in (database, database.replace("_", "%5F"), "web?%64bname=" + database):
                web.write_text(private + target + "\n")
                plan = manager.plan_for_release()
                self.assertEqual(plan["web_database"], "external")
                self.assertNotIn("synthetic", json.dumps(plan))
                self.assertEqual(manager.start(plan, "condition", name), 1)
                self.assertEqual(manager.start(plan, "condition", "finance-api"), 0)
                self.assertEqual(plan["services"][name]["strategy_mode"], "isolated")
                self.assertEqual(ctl.build_plan(names={name})["services"][name]["skip"], "disabled")
                for publish in ("0", "1"):
                    with self.assertRaisesRegex(ValueError, "isolated rollback"):
                        self.plan(FERTILE_ENABLE_STRATEGY_SYNC="1", FERTILE_ENABLE_STRATEGY_PUBLISH=publish)
                for old in (reader, writer):
                    self.assertTrue(ctl.strategy_plan_changed(old))
                    self.assertRaisesRegex(ValueError, "settings changed", ctl.local_environment, old)
            web.unlink()
            self.assertFalse(self.plan()[name]["skip"])
            self.assertTrue(ctl.strategy_plan_changed(reader))
            web = self.secret("web-database.env", private + "ordinary\n")
            web.chmod(0o640)
            self.assertEqual(self.plan()[name]["skip"], "invalid_database_configuration")

    def test_all_strategy_modes_require_an_unambiguous_sqlx_target(self):
        self.secret("paper-strategies.conf", "fixture")
        reserved = "web_rollback_" + "d" * 40
        endpoint = "postgresql://localhost/web"
        valid = [
            endpoint, endpoint + "?user=" + reserved,
            f"postgresql://{reserved}@localhost/",
            "postgresql:///web?host=%2Fopt%2Frun&port=5544",
            "postgresql://%2Ftmp/web",
            "postgres://%E4%B8%AD:%40%3F@localhost:5433/web?port=5434&sslmode=verify-full",
            "postgresql://[::1]:5432/web?ssl-mode=Prefer",
            "postgresql://user:%25%40@[fe80::1]:5432/web",
            "postgresql://localhost/web?hostaddr=%3A%3A1",
            "postgresql://localhost/?%64bname=%77eb",
            endpoint + "?hostaddr=127.0.0.1&statement-cache-capacity=0",
            endpoint + "?hostaddr=::1&port=5433&port=5432",
        ]
        invalid = [
            f"postgresql://{reserved}@localhost/web?dbname=",
            "postgresql://%FF@localhost/web",
            "postgresql://user:%FF@localhost/web",
            "postgresql://%2F%FF/web",
            "postgresql://localhost:bad/web",
            "postgresql://localhost:0/web",
            "postgresql://localhost:70000/web",
            "postgresql://?unrelated=value",
            "postgresql://[v1.fake]/web",
            "postgresql://[fe80::1%25eth0]/web",
            "postgresql://[::1%25lo]/web",
            "postgresql://[::1%25lo]:5432/web",
            "postgresql://bad|host/web",
            endpoint + "/%2e%2e",
            endpoint + "%00",
        ]
        invalid.extend(endpoint + "?" + query for query in (
            "user=" + reserved + "&dbname=", "user=" + reserved + "&dbname",
            "user=a&user=" + reserved + "&%64bname=",
            "dbname=web&dbname=", "dbname=web&dbname=web", "dbname=other",
            "port=no", "port=0", "%70ort=70000", "port=x&port=5432", "hostaddr=not-an-ip",
            "sslmode=broken", "ssl-mode=broken&sslmode=prefer", "statement-cache-capacity=-1",
            "statement-cache-capacity=18446744073709551616", "statement-cache-capacity=x",
        ))
        for url in valid + invalid:
            self.secret("web-database.env", "DATABASE_URL=" + url + "\n")
            for mode in ("manual", "auto_pull", "pull", "publish"):
                with self.subTest(url=url, mode=mode):
                    guarded, skip, _ = ctl.strategy_selection(mode, self.data)
                    if url in valid:
                        self.assertEqual((guarded, skip), (mode, ""))
                    else:
                        self.assertEqual((guarded, skip), ("unconfirmed", "invalid_database_configuration"))

    def test_invalid_sqlx_target_disables_only_strategy_operations_in_both_managers(self):
        import systemd_runtime as manager

        self.secret("host-setup.enabled", "enabled")
        self.secret("web.env", "WEB_ADMIN_TOKEN=fixture\n")
        self.secret("paper-strategies.conf", "fixture")
        (self.release / "fertile/scripts/host_setup.py").touch()
        (self.release / "finance/scripts/finance-strategies").touch()
        runtime = self.root / "config/runtime.env"
        with (
            patch.object(ctl, "SCRIPTS", self.release / "fertile/scripts"),
            patch.object(manager, "UNIT_DIR", self.root),
        ):
            for target in (
                "localhost/web?user=web_rollback_" + "f" * 40 + "&dbname=",
                "localhost/web?port=70000",
                "[fe80::1%25eth0]/web",
                "[::1%25lo]/web",
                "[::1%25lo]:5432/web",
            ):
                uri = "postgresql://app:never-disclose@" + target
                self.secret("web-database.env", "DATABASE_URL=" + uri + "\n")
                for plan in (ctl.build_plan, manager.plan_for_release):
                    for sync, publish in (("0", "0"), (None, "0"), ("1", "0"), ("1", "1")):
                        runtime.write_text(
                            (f"FERTILE_ENABLE_STRATEGY_SYNC={sync}\n" if sync else "")
                            + f"FERTILE_ENABLE_STRATEGY_PUBLISH={publish}\n"
                        )
                        services = plan()["services"]
                        self.assertNotIn("never-disclose", json.dumps(services))
                        web = services["web"]
                        self.assertFalse(web["skip"])
                        self.assertEqual(ctl.local_environment(web)["DATABASE_URL"], uri)
                        console = services["host-setup"]
                        self.assertFalse(console["skip"])
                        self.assertEqual(console["env"]["FERTILE_HOST_SYNC_MANAGED"], "1")
                        self.assertNotIn("DATABASE_URL", ctl.local_environment(console))
                        strategy = services["finance-strategy-sync"]
                        expected = "disabled" if sync == "0" else "invalid_database_configuration"
                        self.assertEqual(strategy["skip"], expected)
                        self.assertIn("--pull-only", strategy["command"])
                        self.assertNotIn("DATABASE_URL", strategy["env"])

    def test_rollback_root_and_persistent_record_isolate_an_implicit_reader(self):
        name = "finance-strategy-sync"
        self.secret("paper-strategies.conf", "private-fixture")
        reader = self.plan()[name]
        old = self.root / ("data-paper-rollback-" + "b" * 40)
        old.mkdir()
        for data in (old, old / "replay"):
            settings = {"FERTILE_DATA_ROOT": str(data)}
            service = self.plan(**settings)[name]
            self.assertEqual((service["strategy_mode"], service["skip"]), ("isolated", "disabled"))
            with self.assertRaisesRegex(ValueError, "isolated rollback"):
                self.plan(**settings, FERTILE_ENABLE_STRATEGY_SYNC="1", FERTILE_ENABLE_STRATEGY_PUBLISH="1")
        marker = self.root / "migration-rollback.sha"
        marker.write_text("a" * 40 + "\n")
        self.assertTrue(ctl.strategy_plan_changed(reader))
        self.assertEqual(self.plan()[name]["strategy_mode"], "isolated")
        marker.unlink()
        self.assertFalse(ctl.strategy_plan_changed(reader))

    def test_automatic_consumer_is_visible_in_both_managers_and_on_missing_unit(self):
        import systemd_runtime as manager

        name = "finance-strategy-sync"
        script = self.release / "finance/scripts/finance-strategies"
        unit = units.service_unit(name)
        path = self.root / "secrets/paper-strategies.conf"
        with (
            patch.object(ctl, "SCRIPTS", self.release / "fertile/scripts"),
            patch.object(manager, "UNIT_DIR", self.root),
            patch.object(ctl.shutil, "which", side_effect=lambda cmd, **kw: (
                None if cmd == str(script) and not script.exists() else "/bin/true"
            )),
        ):
            self.assertNotIn(name, manager.plan_for_release()["services"])
            self.secret(path.name, "private-fixture")
            broken = manager.plan_for_release()["services"][name]
            self.assertEqual(broken["skip"], "missing_binary")
            for publish in ("0", "1"):
                with (
                    patch.dict(os.environ, FERTILE_ENABLE_STRATEGY_SYNC="1", FERTILE_ENABLE_STRATEGY_PUBLISH=publish),
                    patch.object(ctl, "daemon_pid", return_value=0),
                ):
                    partial = manager.plan_for_release()
                    self.assertEqual(partial["services"][name]["skip"], "missing_binary")
                    self.assertEqual(manager.start(partial, "condition", name), 1)
                    self.assertEqual(manager.start(partial, "condition", "finance-api"), 0)
            script.touch()
            plan = manager.plan_for_release()
            service = plan["services"][name]
            self.assertEqual(service["strategy_mode"], "auto_pull")
            self.assertEqual(service["command"], self.plan()[name]["command"])
            with patch.object(ctl, "daemon_pid", return_value=0):
                self.assertEqual(manager.start(plan, "condition", name), 0)
                path.unlink()
                disabled = manager.plan_for_release()
                self.assertEqual(manager.start(disabled, "condition", name), 1)
        states = {
            units.TARGET: dict(ActiveState="active"),
            unit: dict(ActiveState="inactive", FragmentPath="", LoadState="not-found"),
        }
        with patch.object(manager, "unit_state", return_value=states):
            for worker, expected in ((broken, "missing_binary"), (service, "missing_unit")):
                report = manager.report({"services": {name: worker}})
                item = report["services"][name]
                self.assertEqual((item["strategy_mode"], item["state"]), ("auto_pull", expected))
                self.assertEqual(watch.service_checks(report)[f"service:{name}:process"]["state"], "failed")
            states[unit].update(ActiveState="active", MainPID="9")
            with self.assertRaisesRegex(RuntimeError, "unexpected systemd unit"):
                manager.report({"services": {name: service}})

    def test_auto_pull_does_not_disappear_when_switching_to_an_older_release(self):
        name = "finance-strategy-sync"
        target = self.root / "releases" / ("b" * 40)
        shutil.copytree(self.release, target)
        manifest = target / "fertile/deploy/services.yaml"
        rows = json.loads(manifest.read_text())
        row = next(item for item in rows["services"] if item["name"] == name)
        row.pop("auto_pull")
        for path in ("fertile/scripts/fertile", "bin/web", "bin/finance-api"):
            (target / path).parent.mkdir(parents=True, exist_ok=True)
            (target / path).touch()
        components = dict.fromkeys(("finance", "web", "frontend"), "c" * 40)
        (target / "manifest.json").write_text(json.dumps({"components": components}))
        self.secret("paper-strategies.conf", "private-fixture")
        manifest.write_text(json.dumps(rows))
        legacy = ctl.build_plan(release=target)["services"][name]
        self.assertEqual((legacy["strategy_mode"], legacy["skip"]), ("legacy", "disabled"))
        with patch.dict(os.environ, FERTILE_ENABLE_STRATEGY_SYNC="1"):
            self.assertFalse(ctl.build_plan(release=target)["services"][name]["skip"])
        with (
            patch.object(ctl, "daemon_pid", return_value=0),
            patch.object(ctl.subprocess, "run"),
            patch.object(ctl, "ensure") as ensure,
        ):
            for has_service in (True, False):
                if not has_service:
                    rows["services"].remove(row)
                    manifest.write_text(json.dumps(rows))
                for switch_only in (False, True):
                    with self.assertRaisesRegex(ValueError, "no automatic strategy sync service"):
                        ctl.rollback(target.name, switch_only=switch_only)
                    self.assertEqual(ctl.release_path(), self.release)
            ensure.assert_not_called()
            with patch.dict(os.environ, FERTILE_ENABLE_STRATEGY_SYNC="0"):
                ctl.rollback(target.name, switch_only=True)
            self.assertEqual(ctl.release_path(), target)

    def test_strategy_sync_checks_rollback_target_before_switching(self):
        target = self.root / "releases" / ("b" * 40)
        shutil.copytree(self.release, target)
        manifest = target / "fertile/deploy/services.yaml"
        rows = json.loads(manifest.read_text())
        rows["services"] = [s for s in rows["services"] if s["name"] != "finance-strategy-sync"]
        manifest.write_text(json.dumps(rows))
        for name in ("fertile/scripts/fertile", "bin/web", "bin/finance-api"):
            (target / name).parent.mkdir(parents=True, exist_ok=True)
            (target / name).touch()
        components = dict.fromkeys(("finance", "web", "frontend"), "c" * 40)
        (target / "manifest.json").write_text(json.dumps({"components": components}))
        self.secret("paper-strategies.conf", "synthetic-only")
        (self.root / "config/runtime.env").write_text("FERTILE_ENABLE_STRATEGY_SYNC=1\n")
        with (
            patch.object(ctl, "daemon_pid", return_value=0),
            patch.object(ctl.subprocess, "run") as verify,
            patch.object(ctl, "ensure") as ensure,
        ):
            for switch_only in (True, False):
                with self.assertRaisesRegex(ValueError, "no strategy sync service"):
                    ctl.rollback(target.name, switch_only=switch_only)
                self.assertEqual(ctl.release_path(), self.release)
            ensure.assert_not_called()
            self.assertEqual(verify.call_count, 2)
            with patch.dict(os.environ, FERTILE_ENABLE_STRATEGY_SYNC="0", FERTILE_ENABLE_STRATEGY_PUBLISH="0"):
                ctl.rollback(target.name, switch_only=True)
                self.assertEqual(ctl.release_path(), target)
                self.assertNotIn("finance-strategy-sync", self.plan())

    def test_isolated_rollback_cannot_inherit_a_strategy_remote(self):
        self.secret("paper-strategies.conf", "synthetic-only")
        (self.root / "config/runtime.env").write_text(
            "FERTILE_ENABLE_STRATEGY_SYNC=1\nFERTILE_ENABLE_STRATEGY_PUBLISH=1\n"
        )
        with patch.dict(os.environ, FERTILE_WEB_DATABASE="web_rollback_" + "b" * 40):
            for publish in ("0", "1"):
                with self.assertRaisesRegex(ValueError, "strategy sync"):
                    self.plan(FERTILE_ENABLE_STRATEGY_PUBLISH=publish)
            services = self.plan(FERTILE_ENABLE_STRATEGY_SYNC="0", FERTILE_ENABLE_STRATEGY_PUBLISH="0")
            self.assertEqual(services["finance-strategy-sync"]["skip"], "disabled")

    def test_collector_upgrade_does_not_require_a_second_strategy_service(self):
        import hot_upgrade_cli as upgrade

        target = self.root / "releases" / ("b" * 40)
        shutil.copytree(self.release, target)
        manifest = target / "fertile/deploy/services.yaml"
        rows = json.loads(manifest.read_text())
        rows["services"] = [s for s in rows["services"] if s["name"] != "finance-strategy-sync"]
        manifest.write_text(json.dumps(rows))
        self.secret("paper-strategies.conf", "synthetic-only")
        with patch.dict(os.environ, FERTILE_ENABLE_STRATEGY_SYNC="1"):
            _, current = upgrade.effective_service(self.release, "finance-collector")
            _, candidate = upgrade.effective_service(target, "finance-collector")
            self.assertEqual(upgrade.volume_layout(current), upgrade.volume_layout(candidate))
            for key in upgrade.TOPOLOGY:
                self.assertEqual(current.get(key), candidate.get(key))
            with self.assertRaisesRegex(ValueError, "no strategy sync service"):
                ctl.build_plan(release=target, names={"finance-strategy-sync"})

    def test_strategy_sync_restart_rejects_superseded_publication_mode(self):
        import systemd_runtime as manager

        self.secret("paper-strategies.conf", "synthetic-only")
        path = self.root / "config/runtime.env"
        name = "finance-strategy-sync"
        path.write_text("FERTILE_ENABLE_STRATEGY_SYNC=1\nFERTILE_ENABLE_STRATEGY_PUBLISH=1\n")
        publisher = self.plan()[name]
        self.assertFalse(ctl.strategy_plan_changed(publisher))
        self.assertNotIn("--pull-only", publisher["command"])
        ctl.local_environment(publisher)
        path.write_text("FERTILE_ENABLE_STRATEGY_SYNC=1\n")
        consumer = self.plan()[name]
        self.assertTrue(ctl.strategy_plan_changed(publisher))
        self.assertFalse(ctl.strategy_plan_changed(consumer))
        self.assertRaisesRegex(ValueError, "settings changed", ctl.local_environment, publisher)
        self.assertRaisesRegex(
            ValueError,
            "settings changed",
            ctl.check_observer_restart,
            name,
            publisher,
            {"services": self.plan()},
        )
        for active in (consumer, publisher):
            args = ["python", "-B", "-m", "fertile_finance.runtime.strategy_library", *active["command"][1:]]
            with patch.object(Path, "read_bytes", return_value=b"\0".join(map(os.fsencode, args)) + b"\0"):
                self.assertEqual(manager.strategy_mode_matches(42, publisher), active == publisher)
                self.assertEqual(manager.strategy_mode_matches(42, consumer), active == consumer)
        with patch.object(Path, "read_bytes", side_effect=FileNotFoundError):
            self.assertFalse(manager.strategy_mode_matches(42, consumer))
        path.write_text("FERTILE_ENABLE_STRATEGY_SYNC=0\n")
        self.assertRaisesRegex(ValueError, "settings changed", ctl.local_environment, consumer)

    def test_offline_preflight_binds_secret_metadata_and_rejects_unavailable_configuration(self):
        worker = self.plan(FERTILE_ENABLE_ACCOUNTS="1")["finance-accounts"]
        with patch.object(
            ctl.subprocess, "run", return_value=subprocess.CompletedProcess([], 0)
        ) as run:
            ctl.preflight_observer("finance-accounts", worker)
        self.assertEqual(run.call_args.args[0][-1], "--check")
        self.assertEqual(run.call_args.kwargs["env"]["FINANCE_ACCOUNTS_FILE"], str(self.config))
        self.config.write_text("changed")
        with self.assertRaisesRegex(ValueError, "configuration changed"):
            ctl.local_environment(worker)
        self.config.chmod(0o644)
        denied = self.plan(FERTILE_ENABLE_ACCOUNTS="1")["finance-accounts"]
        self.assertRaises(ValueError, ctl.preflight_observer, "finance-accounts", denied)
        diag = self.plan(FERTILE_RUN_MODE="debug")["diagnostics"]
        with patch.object(
            ctl.subprocess, "run", return_value=subprocess.CompletedProcess([], 2)
        ) as run:
            self.assertRaises(ValueError, ctl.preflight_observer, "diagnostics", diag)
        self.assertEqual(run.call_args.args[0][-1], "check")

    def test_switch_generation_and_restarts_validate_worker_before_stop(self):
        active = self.plan(FERTILE_ENABLE_ACCOUNTS="1")
        writer = active["finance-accounts"]
        reader = active["finance-api"]
        generation = writer["env"]["FINANCE_ACCOUNTS_GENERATION"]
        version = ":".join(map(str, ctl.radar_version(self.config)))
        self.assertEqual(ctl.local_environment(writer)["FINANCE_ACCOUNTS_FILE_VERSION"], version)
        self.assertNotIn("FINANCE_ACCOUNTS_FILE_VERSION", ctl.local_environment(reader))
        self.assertEqual(reader["env"]["FINANCE_ACCOUNTS_GENERATION"], generation)
        self.assertNotIn("FINANCE_ACCOUNTS_GENERATION", active["web"]["env"])
        self.assertRaisesRegex(
            ValueError,
            "settings changed",
            ctl.check_observer_restart,
            "finance-accounts",
            writer,
            {"services": self.plan()},
        )
        with patch.object(ctl, "preflight_observer") as validated:
            ctl.check_observer_restart("finance-api", reader, {"services": active})
            validated.assert_any_call("finance-accounts", writer)
        self.config.write_text("changed-private-content")
        updated = self.plan(FERTILE_ENABLE_ACCOUNTS="1")
        self.assertNotEqual(
            updated["finance-api"]["env"]["FINANCE_ACCOUNTS_GENERATION"], generation
        )
        self.assertRaisesRegex(
            ValueError,
            "settings changed",
            ctl.check_observer_restart,
            "finance-api",
            reader,
            {"services": updated},
        )
        self.assertRaisesRegex(ValueError, "configuration changed", ctl.local_environment, reader)
        self.config.unlink()
        for name in ("finance-accounts", "finance-api", "web"):
            missing = self.plan(FERTILE_ENABLE_ACCOUNTS="1")[name]
            self.assertTrue(missing["skip"].startswith("accounts_"))
            self.assertNotIn("FERTILE_ENABLE_ACCOUNTS", missing["env"])

    def test_external_database_env_cannot_change_the_approved_finance_endpoint(self):
        name = "web-database.env"
        self.secret(name, "DATABASE_URL=synthetic\nFINANCE_BASE_URL=http://127.0.0.1:19001\n")
        service = self.plan(FERTILE_ENABLE_ACCOUNTS="1")["web"]
        service["env_file"] = name
        actual = ctl.local_environment(service)
        self.assertEqual(actual["DATABASE_URL"], "synthetic")
        self.assertEqual(actual["FINANCE_BASE_URL"], service["env"]["FINANCE_BASE_URL"])
        self.assertNotIn("19001", actual["FINANCE_BASE_URL"])

    def test_drift_reaches_status_when_running_services_use_the_previous_configuration(self):
        import systemd_runtime as manager

        (self.root / "config/runtime.env").write_text(
            "FERTILE_ENABLE_ACCOUNTS=1\nFERTILE_MARKET_SOURCE=replay\n"
        )
        name = "finance-accounts"
        unit = units.service_unit(name)
        directory = self.root / "units"
        directory.mkdir()
        rendered = units.render(self.root, self.release.name, "trader", "trading", mounts=set())
        (directory / unit).write_text(rendered[unit])
        states = {
            units.TARGET: dict(ActiveState="active"),
            unit: dict(ActiveState="active", MainPID="22222", FragmentPath=str(directory / unit)),
        }
        pinned = self.plan()
        with (
            patch.object(manager, "UNIT_DIR", directory),
            patch.object(units, "UNIT_DIR", directory),
            patch.object(manager, "unit_state", return_value=states),
            patch.object(ctl, "observation_source", return_value={}),
            patch.object(ctl, "http_status", return_value=None),
        ):

            def status():
                data = manager.report({"services": {name: self.plan()[name]}})
                return data["services"][name]["state"]

            self.assertEqual(status(), "RUNNING")
            for service in (name, "web", "finance-api"):
                self.assertFalse(ctl.account_plan_changed(pinned[service]))
            self.config.write_text("changed")
            self.assertEqual(status(), "CONFIG_DRIFT")
            for service in (name, "web", "finance-api"):
                self.assertTrue(ctl.account_plan_changed(pinned[service]))

    def test_status_respects_startup_override_but_detects_an_unpinned_switch_change(self):
        runtime = self.root / "config/runtime.env"
        for saved, enabled in (("1", "0"), ("0", "1")):
            runtime.write_text(f"FERTILE_ENABLE_ACCOUNTS={saved}\n")
            with patch.dict(os.environ, FERTILE_ENABLE_ACCOUNTS=enabled):
                plan = self.plan()
            with patch.dict(os.environ, ctl.local_environment(plan["healthwatch"]), clear=True):
                self.assertFalse(ctl.account_plan_changed(plan["web"]))
                self.assertFalse(ctl.account_plan_changed(plan["finance-api"]))
            service = self.plan()["finance-api"]
            runtime.write_text(f"FERTILE_ENABLE_ACCOUNTS={enabled}\n")
            self.assertTrue(ctl.account_plan_changed(service))

    def test_healthwatch_environment_does_not_hide_data_or_source_drift(self):
        runtime = self.root / "config/runtime.env"
        settings = {
            "FERTILE_ENABLE_ACCOUNTS": "1",
            "FERTILE_MARKET_SOURCE": "replay",
            "FERTILE_DATA_ROOT": str(self.data),
        }

        def save(**updates):
            runtime.write_text("".join(f"{k}={v}\n" for k, v in (settings | updates).items()))

        with patch.dict(os.environ, {"PATH": os.defpath}, clear=True):
            save()
            unpinned = self.plan()
            pinned = self.plan(**settings)
            for update in (
                dict(FERTILE_MARKET_SOURCE="ib"),
                dict(FERTILE_DATA_ROOT=str(self.root / "other")),
            ):
                save(**update)
                with patch.dict(
                    os.environ, ctl.local_environment(unpinned["healthwatch"]), clear=True
                ):
                    self.assertTrue(ctl.account_plan_changed(unpinned["finance-api"]))
                    self.assertFalse(ctl.account_plan_changed(pinned["finance-api"]))

    def test_strategy_status_checks_runtime_mode_and_installed_mounts(self):
        import systemd_runtime as manager

        name = "finance-strategy-sync"
        self.secret("paper-strategies.conf", "synthetic-only")
        service = self.plan(FERTILE_ENABLE_STRATEGY_SYNC="1")[name]
        unit = units.service_unit(name)
        states = {
            units.TARGET: dict(ActiveState="active"),
            unit: dict(ActiveState="active", MainPID="42", FragmentPath=str(units.UNIT_DIR / unit)),
        }

        def status():
            return manager.report({"services": {name: service}})["services"][name]["state"]

        with (
            patch.object(manager, "unit_state", return_value=states),
            patch.object(ctl, "observation_source", return_value={}),
            patch.object(manager, "strategy_mode_matches", return_value=True) as mode,
            patch.object(manager, "installed_observation") as guard,
        ):
            self.assertEqual(status(), "RUNNING")
            guard.assert_called_once_with(self.root, unit, name)
            guard.side_effect = RuntimeError("missing mount")
            self.assertEqual(status(), "CONFIG_DRIFT")
            guard.side_effect = None
            mode.return_value = False
            self.assertEqual(status(), "CONFIG_DRIFT")

    def test_installed_publisher_is_visible_if_the_launcher_goes_missing(self):
        import systemd_runtime as manager

        name = "finance-strategy-sync"
        unit = units.service_unit(name)
        (self.root / unit).touch()
        self.secret("paper-strategies.conf", "synthetic-only")
        (self.root / "config/runtime.env").write_text(
            "FERTILE_ENABLE_STRATEGY_SYNC=1\nFERTILE_ENABLE_STRATEGY_PUBLISH=1\n"
        )
        script = self.release / "finance/scripts/finance-strategies"
        script.touch()
        with (
            patch.object(ctl, "SCRIPTS", self.release / "fertile/scripts"),
            patch.object(manager, "UNIT_DIR", self.root),
            patch.object(ctl.shutil, "which", side_effect=lambda cmd, **kw: (
                None if cmd == str(script) and not script.exists() else "/bin/true"
            )),
        ):
            self.assertFalse(manager.plan_for_release()["services"][name]["skip"])
            script.unlink()
            service = manager.plan_for_release()["services"][name]
            self.assertEqual(service["skip"], "missing_binary")
        states = {
            units.TARGET: dict(ActiveState="active"),
            unit: dict(ActiveState="active", MainPID="29", FragmentPath=str(units.UNIT_DIR / unit)),
        }
        with patch.object(manager, "unit_state", return_value=states), patch.object(ctl, "observation_source", return_value={}):
            current = manager.report({"services": {name: service}})["services"][name]
        self.assertEqual((current["state"], current["pid"]), ("CONFIG_DRIFT", 29))

    def test_strategy_mode_drift_reaches_the_redacted_diagnostic_report(self):
        service = {"enabled": True, "state": "CONFIG_DRIFT", "pid": 167542}
        checks = watch.service_checks({"supervisor": "RUNNING", "services": {"finance-strategy-sync": service}})
        probe = "service:finance-strategy-sync:process"
        self.assertEqual(checks[probe]["state"], "failed")
        checks[probe]["detail"] = "synthetic-hidden"
        checks["healthwatch:runtime"] = {"state": "ok"}
        with patch.dict(os.environ, FERTILE_RUN_MODE="observation"):
            conf = events.load(self.root)
        stamp = 1732897800123
        events.record_checks(conf, checks, stamp, 500)
        raw = next(conf.directory.glob("system-*.jsonl")).read_text()
        self.assertNotIn("synthetic-hidden", raw)
        self.assertNotIn("167542", raw)
        rows = {row["probe"]: row for row in map(json.loads, raw.splitlines())}
        self.assertEqual(rows["healthwatch:runtime"]["count"], 1)
        self.assertEqual(rows[probe]["code"], "failed")
        summary = logs.report(conf, 1, None, stamp)
        self.assertEqual(summary["failed_probes"], {probe: 1})
        self.assertEqual(summary["invalid_segments"], 0)

    def test_disabled_setting_does_not_hide_a_running_systemd_worker(self):
        import systemd_runtime as manager

        service = self.plan()["finance-accounts"]
        unit = units.service_unit("finance-accounts")
        states = {
            units.TARGET: dict(ActiveState="active"),
            unit: dict(
                ActiveState="active", MainPID="22222", FragmentPath=str(units.UNIT_DIR / unit)
            ),
        }
        with (
            patch.object(manager, "unit_state", return_value=states),
            patch.object(ctl, "observation_source", return_value={}),
        ):
            current = manager.report({"services": {"finance-accounts": service}})["services"][
                "finance-accounts"
            ]
        self.assertEqual(
            (current["enabled"], current["state"], current["pid"]), (True, "CONFIG_DRIFT", 22222)
        )
        self.assertEqual(
            watch.service_checks(
                dict(services={"finance-accounts": current}, supervisor="RUNNING")
            )["service:finance-accounts:process"]["state"],
            "failed",
        )

    def test_restart_checks_installed_mode_mounts_and_workers_before_stopping(self):
        directory = self.root / "units"
        directory.mkdir()
        file = self.root / "config/runtime.env"
        file.write_text("FERTILE_ENABLE_ACCOUNTS=1\nFERTILE_RUN_MODE=debug\n")

        def install():
            for name, description in units.render(
                self.root, self.release.name, "trader", "trading", mounts=set()
            ).items():
                (directory / name).write_text(description)

        install()

        def state(unit):
            return {unit: dict(FragmentPath=str(directory / unit))}

        with (
            patch.object(units, "UNIT_DIR", directory),
            patch.object(units, "unit_state", side_effect=state),
            patch.object(units, "managed_release", return_value=self.release),
            patch.object(units, "matching_unit", return_value={"release": self.release.name}),
            patch.object(units, "systemctl") as ctl_run,
            patch.object(
                units.subprocess, "run", side_effect=subprocess.CalledProcessError(1, "prepare")
            ) as prepare,
        ):
            for name in ("finance-api", "finance-accounts", "diagnostics", "web"):
                with self.assertRaises(subprocess.CalledProcessError):
                    units.service_command(self.root, "restart", name)
                self.assertEqual(prepare.call_args.args[0][-1], name)
                self.assertIn("FERTILE_SYSTEMD_MOUNTS", prepare.call_args.kwargs["env"])
            self.config.write_text("changed-configuration")
            for name in ("finance-api", "finance-accounts", "web"):
                with self.assertRaisesRegex(ValueError, "accounts configuration changed"):
                    units.service_command(self.root, "restart", name)
            file.write_text("FERTILE_ENABLE_ACCOUNTS=0\n")
            self.assertRaisesRegex(
                ValueError,
                "storage changed",
                units.service_command,
                self.root,
                "restart",
                "finance-api",
            )
            file.write_text(
                "FERTILE_ENABLE_ACCOUNTS=1\nFERTILE_DATA_ROOT="
                + str(self.root / "elsewhere")
                + "\n"
            )
            self.assertRaisesRegex(
                ValueError,
                "roots changed",
                units.service_command,
                self.root,
                "restart",
                "finance-accounts",
            )
            ctl_run.assert_not_called()

    def test_generation_only_tracks_the_active_gateway_secret(self):
        from runtime_root import account_generation

        def current():
            return account_generation(self.root, "ib")

        old = self.secret("ibkr-paper.env", "legacy")
        legacy = current()
        unified = self.secret("ibkr.env", "unified")
        active = current()
        self.assertNotEqual(legacy, active)
        old.chmod(0o644)
        self.assertEqual(current(), active)
        old.unlink()
        self.assertEqual(current(), active)
        self.secret("ibkr-paper.env", "legacy")
        unified.chmod(0o644)
        self.assertRaises(ValueError, current)

    def test_gateway_read_only_identity_never_in_plan_or_analytics(self):
        self.secret(
            "ibkr.env",
            "IBKR_USERNAME=synthetic\nIBKR_PASSWORD=dummy\nIB_ACCOUNT_MODE=paper\nIB_ALLOWED_ACCOUNT=DU123456\n",
        )
        plan = self.plan(FERTILE_ENABLE_ACCOUNTS="1", FERTILE_MARKET_SOURCE="ib")
        self.assertNotIn("DU123456", json.dumps(plan))
        env = ctl.local_environment(plan["finance-accounts"])
        self.assertEqual(env.get("IB_ALLOWED_ACCOUNT"), "DU123456")
        self.assertEqual(env["IB_GATEWAY_ADDRESS"], "127.0.0.1:4002")
        for key in (
            "IBKR_USERNAME",
            "IBKR_PASSWORD",
            "IB_PAPER_GATEWAY_ADDRESS",
            "FINANCE_EXECUTION_PYTHON",
        ):
            self.assertNotIn(key, env)
        for name in ("web", "healthwatch"):
            self.assertNotIn("IB_ALLOWED_ACCOUNT", ctl.local_environment(plan[name]))

    def test_systemd_mount_drift_is_detected(self):
        (self.root / "config/runtime.env").write_text("FERTILE_ENABLE_ACCOUNTS=1\n")
        rendered = units.render(self.root, self.release.name, "trader", "trading")
        api = rendered["fertile-finance-api.service"]
        self.assertIn(str(self.data / "private-accounts"), api)
        self.assertIn("FERTILE_SYSTEMD_ACCOUNTS=1", api)
        self.assertIn("fertile-finance-accounts.service", rendered)
        self.assertIn("fertile-diagnostics.service", rendered)
        plan = {"services": self.plan(FERTILE_ENABLE_ACCOUNTS="1")}
        with (
            patch.dict(os.environ, {"FERTILE_SYSTEMD_ACCOUNTS": "0"}),
            self.assertRaisesRegex(ValueError, "accounts storage changed"),
        ):
            units.validate_configured_roots(plan, "finance-api")

    def test_probes_report_only_counts_and_record_failures_without_raw_rows(self):
        row = dict(
            id="private-alias",
            equity="999.123",
            state="ready",
            issues=[],
            differences=[],
            reconciliation=dict(orders=1, confirmed=0, position_differences=0),
        )
        response = dict(state="available", accounts=[row])
        with patch.object(watch, "http_json", return_value=(200, response)) as fetch:
            failed = watch.account_checks("8081", 2)
            fetch.assert_called_once_with("http://127.0.0.1:8081/api/v1/accounts", 2, local=True)
            self.assertEqual(failed["accounts:fresh"]["state"], "ok")
            self.assertEqual(failed["accounts:reconciliation"]["state"], "failed")
            row["reconciliation"]["confirmed"] = 1
            self.assertEqual(
                watch.account_checks("8081", 2)["accounts:reconciliation"]["state"], "ok"
            )
            row["state"] = "stale"
            self.assertEqual(watch.account_checks("8081", 2)["accounts:fresh"]["state"], "failed")
            with patch.dict(
                os.environ, {"FERTILE_RUN_MODE": "debug", "FERTILE_ACCOUNTS_PROBE": "1"}
            ):
                opts = events.load(self.root)
                logs.cycle(opts)
                checks = {"healthwatch:runtime": {"state": "ok"}}
                watch.diagnostic_sample(
                    self.root,
                    {"timeout_seconds": 2},
                    checks,
                    datetime.now(timezone.utc),
                    time.monotonic(),
                )
            self.assertEqual(checks["diagnostics:sync"]["state"], "ok")
            self.assertEqual(checks["diagnostics:recording"]["state"], "ok")
            self.assertEqual(checks["accounts:fresh"]["state"], "failed")
            text = json.dumps(checks) + next(opts.directory.glob("system-*.jsonl")).read_text()
            self.assertNotIn("private-alias", text)
            self.assertNotIn("999.123", text)

    def test_real_finance_trace_required_during_active_paper_but_not_when_closed(self):
        os.environ.update(FERTILE_RUN_MODE="observation")
        opts = events.load(self.root)
        now = datetime.now(timezone.utc)
        ms = int(now.timestamp() * 1000)
        logs.cycle(opts, ms - 180000)
        check = {
            "healthwatch:runtime": {"state": "ok"},
            "paper:input": {"state": "ok"},
            "paper:radar": {"regular": True},
        }

        def probe():
            watch.diagnostic_sample(
                self.root,
                {"paper_trial": True, "paper_input": "minute"},
                check,
                now,
                time.monotonic(),
            )
            return check["diagnostics:finance"]["state"]

        self.assertEqual(probe(), "failed")
        path = opts.directory / f"finance-{ms // events.HOUR}.jsonl"

        def put(phase, key="a"):
            with path.open("ab") as file:
                path.chmod(0o600)
                file.write(
                    events.encoded(
                        dict(
                            v=1,
                            at_ms=ms,
                            mode="observation",
                            phase=phase,
                            code="published" if phase == "feed" else "checked",
                            trace=key * 32,
                        )
                    )
                )

        for phase in ("feed", "indicator", "decision"):
            put(phase)
        put("execution", "b")
        self.assertEqual(probe(), "failed")
        put("execution")
        self.assertEqual(probe(), "ok")
        self.assertTrue(check["diagnostics:finance"]["paper_recorded"])
        check["paper:radar"]["regular"] = False
        self.assertEqual(probe(), "skipped")
        self.assertFalse(
            events.finance_evidence(opts, ms, account_start=ms - 120000, reconcile=True)["complete"]
        )
        put("account")
        self.assertFalse(
            events.finance_evidence(opts, ms, account_start=ms - 120000, reconcile=True)["complete"]
        )
        put("reconciliation")
        self.assertTrue(
            events.finance_evidence(opts, ms, account_start=ms - 120000, reconcile=True)["complete"]
        )

    def test_malformed_and_missing_projections_do_not_count_as_success(self):
        for response in (
            (200, {}),
            (503, None),
            (200, dict(state="available", accounts=[])),
            (200, dict(state="available", accounts=[{"state": "ready"}])),
        ):
            with patch.object(watch, "http_json", return_value=response):
                self.assertEqual(
                    watch.account_checks("8081", 2)["accounts:fresh"]["state"], "failed"
                )


if __name__ == "__main__":
    unittest.main()
