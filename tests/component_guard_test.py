"""Run shared policy vectors against the two independently shipped guards."""

import importlib.util
import json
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
        import sys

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
        for token in ("IB_", "IBKR_", "THETADATA", "private-accounts", "market-wal", "4001", "4004"):
            self.assertNotIn(token, unit_text)

        self.assertEqual(
            prd.validate_environment({"FERTILE_ROOT": "/var/lib/fertile", "PATH": "/usr/bin"}),
            {"FERTILE_ROOT": "/var/lib/fertile", "PATH": "/usr/bin"},
        )
        for bad_env in (
            {"IB_ALLOWED_ACCOUNT": "DU123456"},
            {"IBKR_PASSWORD": "secret"},
            {"THETADATA_API_KEY": "secret"},
            {"FINANCE_ACCOUNTS_FILE": "/var/lib/fertile/secrets/accounts.json"},
            {"FINANCE_MARKET_RADAR_FILE": "/var/lib/fertile/secrets/market-radar.yaml"},
            {"DATABASE_URL": "postgres://localhost/web"},
            {"CUSTOM_PATH": "/var/lib/fertile/data/private-accounts"},
            {"CUSTOM_PORT": "127.0.0.1:4004"},
            {"CUSTOM_HOLD": "/mnt/holdout_vault"},
        ):
            with self.subTest(bad_env=bad_env), self.assertRaises(prd.DispatcherIsolationError):
                prd.validate_environment(bad_env)


if __name__ == "__main__":
    unittest.main()
