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


if __name__ == "__main__":
    unittest.main()
