"""Run shared policy vectors against the two independently shipped guards."""

import importlib.util
import json
import sys
import tempfile
from pathlib import Path
import unittest
from unittest.mock import patch


ROOT = Path(__file__).resolve().parents[1]
COMPONENTS = ("finance", "web")


def load_guard(component):
    path = ROOT / component / "scripts/data_guard.py"
    spec = importlib.util.spec_from_file_location(f"{component}_guard", path)
    assert spec is not None and spec.loader is not None
    guard = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(guard)
    return guard


def read_rules(guard, rules):
    # Supply the same in-memory Git blob without installing hooks or modifying
    # either checkout. Exercise the normal policy loader in each repository.
    raw = json.dumps(rules).encode()
    entry = guard.Entry(mode=b"100644", oid=b"0" * 40)
    with (
        patch.object(guard, "blob_size", return_value=len(raw)),
        patch.object(guard, "blob", return_value=raw),
    ):
        return guard.load_rules({guard.RULES: entry})


class ComponentGuardTests(unittest.TestCase):
    def test_shared_rule_boundaries(self):
        valid = {
            "version": 1,
            "max_blob_bytes": 8,
            "blocked_path_components": ["Archive"],
            "blocked_suffixes": [".tmp"],
            "blocked_magic": [{"offset": 6, "hex": "ab00"}],
            "fixture_paths": ["tests/synthetic"],
            "fixture_suffixes": [".txt"],
        }
        invalid = [
            {"version": True},
            {"max_blob_bytes": True},
            {"max_blob_bytes": 0},
            {"max_blob_bytes": 16 * 1024 * 1024 + 1},
            {"blocked_path_components": ["Archive", "archive"]},
            {"blocked_path_components": ["nested/archive"]},
            {"blocked_suffixes": ["tmp"]},
            {"blocked_magic": [{"offset": 7, "hex": "ab00"}]},
            {"blocked_magic": [{"offset": 0, "hex": "abc"}]},
            {"fixture_paths": ["../outside"]},
            {"fixture_paths": ["tests//synthetic"]},
            {"fixture_paths": ["tests\\synthetic"]},
            {"unknown": []},
        ]
        for component in COMPONENTS:
            guard = load_guard(component)
            with self.subTest(component=component):
                parsed = read_rules(guard, valid)
                self.assertEqual(parsed.blocked_path_components, {"archive"})
                self.assertEqual(parsed.blocked_magic, ((6, bytes.fromhex("ab00")),))
            for change in invalid:
                with self.subTest(component=component, change=change):
                    with self.assertRaises(guard.GuardError):
                        read_rules(guard, valid | change)

    def test_hook_installers_stay_in_sync(self):
        installers = [
            (ROOT / component / "scripts/install-data-guard-hooks.sh").read_bytes()
            for component in COMPONENTS
        ]
        self.assertEqual(*installers)


class ResearchDispatcherIsolationTests(unittest.TestCase):
    def test_dispatcher_manifest_systemd_unit_and_env_guard_isolate_trading_secrets(self):
        sys.path.insert(0, str(ROOT / "scripts"))
        try:
            import production_research_dispatcher as prd
            import systemd_units as units
        finally:
            sys.path.pop(0)

        manifest = json.loads((ROOT / "deploy/services.yaml").read_text())
        rows = {row["name"]: row for row in manifest["services"]}
        row = rows["finance-research-dispatcher"]
        self.assertEqual(row["enable_setting"], "FERTILE_ENABLE_RESEARCH_DISPATCHER")
        self.assertEqual(row["nice"], 10)
        self.assertEqual(row["io_scheduling_class"], "best-effort")
        self.assertFalse(row.get("ib"))
        self.assertNotIn("env_file", row)
        volumes = row["volumes"]
        self.assertEqual(volumes["${research}"], "ro")
        self.assertEqual(volumes["${root}/tools/colab"], "ro")
        for forbidden in (
            "private-accounts",
            "private-strategies",
            "private-subaccounts",
            "market-wal",
            "market-radar",
            "decisions",
            "postgres",
            "secrets",
            "ibgateway",
        ):
            self.assertNotIn(forbidden, json.dumps(volumes))

        rendered = units.render(
            Path("/var/lib/fertile"),
            "a" * 40,
            "fertile",
            "fertile",
            include_optional=True,
            settings={},
            mounts=set(),
        )
        units.validate_units(rendered)
        unit_text = rendered["fertile-finance-research-dispatcher.service"]
        self.assertIn("User=fertile\n", unit_text)
        self.assertIn("NoNewPrivileges=yes\n", unit_text)
        self.assertIn("Nice=10\n", unit_text)
        self.assertIn("IOSchedulingClass=best-effort\n", unit_text)
        self.assertIn("IOSchedulingPriority=7\n", unit_text)
        self.assertIn("ProtectSystem=strict\n", unit_text)
        self.assertIn("RestrictAddressFamilies=AF_INET AF_INET6\n", unit_text)
        self.assertIn("IPAddressDeny=localhost link-local\n", unit_text)
        self.assertIn('TemporaryFileSystem="/var/lib/fertile:ro"', unit_text)
        self.assertIn('"-/var/lib/fertile/secrets/research-dispatcher.json"', unit_text)
        self.assertIn(
            'BindPaths="-/var/lib/fertile/data/research-dispatcher" '
            '"-/var/lib/fertile/run/research-dispatcher"', unit_text
        )
        for token in ("IB_", "IBKR_", "THETADATA", "private-accounts", "market-wal", "4001", "4004"):
            self.assertNotIn(token, unit_text)

        self.assertEqual(
            prd.validate_environment({"FERTILE_ROOT": "/var/lib/fertile", "PATH": "/usr/bin"}),
            {"FERTILE_ROOT": "/var/lib/fertile", "PATH": "/usr/bin"},
        )
        for bad_env in (
            {"IB_ALLOWED_ACCOUNT": "<synthetic-account>"},
            {"IBKR_PASSWORD": "secret"},
            {"THETADATA_API_KEY": "secret"},
            {"FINANCE_ACCOUNTS_FILE": "/var/lib/fertile/secrets/accounts.json"},
            {"FINANCE_MARKET_RADAR_FILE": "/var/lib/fertile/secrets/market-radar.yaml"},
            {"DATABASE_URL": "postgres://localhost/web"},
            {"PGHOST": "local"},
            {"FERTILE_DATA_ROOT": "/var/lib/fertile/data"},
            {"RCLONE_CONFIG": "other.conf"},
            {"CUSTOM_PATH": "/var/lib/fertile/data/private-accounts"},
            {"CUSTOM_PORT": "127.0.0.1:4004"},
            {"CUSTOM_HOLD": "/mnt/holdout_vault"},
        ):
            with self.subTest(bad_env=bad_env), self.assertRaises(prd.DispatcherIsolationError):
                prd.validate_environment(bad_env)


    def test_dispatcher_profile_rejects_scope_expansion_and_health_bypass(self):
        with patch.object(sys, "path", [str(ROOT / "scripts"), str(ROOT / "finance/python"), *sys.path]):
            import production_research_dispatcher as prd

            with tempfile.TemporaryDirectory() as work:
                root = Path(work).resolve()
                secrets = root / "secrets"
                secrets.mkdir(mode=0o700)
                path = secrets / "research-dispatcher.json"
                remote = secrets / "research-dispatcher-rclone.conf"
                base = {
                    "schema": "production-research-dispatcher.v1",
                    "colab_account_email": "worker@example.test",
                }
                ini = "".join(
                    f"[research-{role}]\ntype = drive\nroot_folder_id = test-folder-{role}\n"
                    f"scope = {scope}\ntoken = synthetic\n"
                    for role, scope in (("dev", "drive.readonly"), ("in", "drive.readonly"), ("out", "drive.file"))
                )
                for item in (remote, path):
                    item.touch(mode=0o600)
                env = {"FERTILE_ROOT": str(root)}
                path.write_text(json.dumps(base))
                remote.write_text(ini)
                profile = prd.load_dispatcher_config(path, env)
                self.assertEqual(profile["state_root"].stat().st_mode & 0o777, 0o700)
                with self.assertRaisesRegex(prd.DispatcherIsolationError, "isolated_systemd_unit"):
                    prd.build_runtime(profile)

                for bad_config in (
                    {"state_root": str(root / "data/market-wal")},
                    {"health_status_file": str(root / "health.json")},
                    {"local_research_in": str(root)},
                    {"policy_grant_file": str(secrets / "web.env")},
                    {"require_production_health": False},
                    {"unscoped_credentials": "forbidden"},
                ):
                    path.write_text(json.dumps(base | bad_config))
                    with self.subTest(bad_config=bad_config), self.assertRaises(prd.DispatcherIsolationError):
                        prd.load_dispatcher_config(path, env)
                self.assertFalse((root / "data/market-wal").exists())
                for invalid in (
                    ini.replace("drive.readonly", "drive", 1),
                    ini.replace("test-folder-out", "test-folder-in"),
                    ini + "service_account_file = /unrelated/key.json\n",
                    ini + "[other]\ntype = drive\n",
                ):
                    remote.write_text(invalid)
                    with self.assertRaises(prd.DispatcherIsolationError):
                        prd.validate_rclone_remotes(remote)

                health = prd.ProductionHealth(path, {}, offline=True)
                valid = {
                    "healthy": True, "observed_at": 1000, "ingest_backlog_count": 0,
                    "ingest_backlog_tripped": False, "trading_health_alert": False,
                }
                for sample in (
                    {"observed_at": 1000}, valid | {"healthy": "false"},
                    valid | {"trading_health_alert": True}, valid | {"ingest_backlog_count": 51},
                    valid | {"observed_at": 1001}, valid | {"observed_at": 699},
                ):
                    path.write_text(json.dumps(sample))
                    self.assertTrue(health.check_health(now_ts=1000).should_pause_new_allocations)
                path.write_text(json.dumps(valid))
                self.assertFalse(health.check_health(now_ts=1000).should_pause_new_allocations)


if __name__ == "__main__":
    unittest.main()
