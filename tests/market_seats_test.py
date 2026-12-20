"""Private seat import uses synthetic symbols, grants, dates and budgets."""

from copy import deepcopy
from hashlib import sha256
import json
from pathlib import Path
import os
import subprocess
import sys
import tempfile
import unittest

import yaml

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))

import market_seats as seats


POLICY = {
    "apiVersion": "fertile.finance/market-seats/v1",
    "kind": "MarketSeats",
    "as_of": "2025-11-26",
    "budget": dict(
        lines=43,
        reserve=7,
        core=2,
        locked=5,
        expiring=2,
        premarket=20,
        flow=7,
        hold_minutes=12,
        replacement_margin=8,
    ),
    "core": ["FAKEA", "FAKE-B"],
}
CONFIG = """# No connection or account
locked: ["LOCK"]
core:
  - OLD
budget:
  reserve: 3
ib:
  access: {license: "private-test-grant", record_local: true}
  client_id: 96
  full_market:
    references: {PLACEHOLDER: 2025-11-26}
  scanner: {}
  venues: {ON: FAKE}
watch: [NO, '001', OFF]
theta: {history_only: true, access: {license: 'private-synthetic'}}
"""


class ImportTests(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.home = Path(folder.name).resolve()
        self.private = self.home / "private"
        self.private.mkdir(mode=0o700)
        self.snapshot = self.home / "snapshot.json"
        self.base = self.private / seats.BASE
        self.output = self.private / seats.CANDIDATE
        self.base.write_text(CONFIG)
        self.snapshot.write_bytes(json.dumps(POLICY).encode())
        self.snapshot.chmod(0o600)
        self.base.chmod(0o600)

    def invoke(self, *, lines=43, reserve=7, digest=None, accepted=False):
        before = self.base.read_bytes()
        result = subprocess.run(
            [
                sys.executable,
                "-B",
                seats.__file__,
                "--snapshot",
                str(self.snapshot),
                "--secrets",
                str(self.private),
                "--sha256",
                digest or sha256(self.snapshot.read_bytes()).hexdigest(),
                "--lines",
                str(lines),
                "--reserve",
                str(reserve),
            ],
            text=True,
            capture_output=True,
            timeout=20,
            stdin=subprocess.DEVNULL,
        )
        self.assertEqual(result.returncode, int(not accepted), result.stderr)
        self.assertEqual(self.base.read_bytes(), before)
        self.assertFalse(list(self.private.glob(".seats-*")))
        for text in (
            "FAKEA",
            "private-test-grant",
            "private-synthetic",
            "Traceback",
            str(self.home),
        ):
            self.assertNotIn(text, result.stdout + result.stderr)
        if accepted:
            self.assertEqual(self.output.stat().st_mode & 0o777, 0o600)
            self.assertEqual(self.output.stat().st_nlink, 1)
            return json.loads(result.stdout)
        self.assertEqual(result.stdout, "")
        self.assertIn("market seats rejected", result.stderr)
        return result.stderr

    def test_cli_preserves_local_fields_and_does_not_overwrite(self):
        result = self.invoke(accepted=True)
        self.assertEqual(
            result,
            dict(
                result="candidate_only",
                radar=36,
                reserve=7,
                scanner=20,
                core=2,
                as_of=POLICY["as_of"],
            ),
        )
        content = self.output.read_text()
        expected = yaml.safe_load(CONFIG)
        expected.update(core=POLICY["core"], budget=POLICY["budget"])
        self.assertEqual(yaml.safe_load(content), expected)
        self.assertIn("watch: [NO, '001', OFF]", content)
        self.assertIn("venues: {ON: FAKE}", content)
        self.assertIn("candidate_exists", self.invoke())
        self.assertEqual(self.output.read_text(), content)

    def test_strict_snapshot_and_quota(self):
        for bad in (
            {"kind": "Other"},
            {"apiVersion": "v1"},
            {"as_of": "2025-02-29"},
            {"as_of": "20251126"},
            {"ib": {}},
            {"watch": []},
            {"core": []},
            {"core": ["FAKE", "FAKE"]},
            {"core": ["a", "B"]},
            {"core": ["PART", "A..B"]},
            {"core": ["DU1234", "F"]},
            {"core": ["U1234", "F"]},
            {"core": ["V" * 25, "F"]},
            {"core": ["A:", "F"]},
            {"core": ["A", 1]},
            {"core": "AB"},
            {"budget": []},
        ):
            with self.subTest(bad=bad), self.assertRaises(ValueError):
                self.validate({**POLICY, **bad})
        for bad in (
            {"locked": 4},
            {"locked": 6},
            {"core": 3, "locked": 4},
            {"hold_minutes": True},
            {"replacement_margin": 1.0},
            {"replacement_margin": 101},
            {"hold_minutes": 391},
            {"other": 1},
            {"scanner": -1, "locked": 6},
            {"reserve": 0, "flow": 14},
        ):
            with self.subTest(bad=bad), self.assertRaises(ValueError):
                self.validate({**POLICY, "budget": {**POLICY["budget"], **bad}})
        for bad in (b'{"x":1,"x":1}', b'{"budget":{"lines":12,"lines":13}}', b"\xff", b"NaN"):
            with self.assertRaises(ValueError):
                seats.policy(bad, sha256(bad).hexdigest(), 43, 7)
        self.assertIn("snapshot_digest", self.invoke(digest="0" * 64))
        self.assertIn("line_budget", self.invoke(lines=42))
        self.assertIn("line_budget", self.invoke(reserve=8))
        self.assertFalse(self.output.exists())

    def validate(self, policy):
        raw = json.dumps(policy).encode()
        return seats.policy(raw, sha256(raw).hexdigest(), 43, 7)

    def test_flow_mappings_missing_sections_and_final_block_node(self):
        broker = {"access": {"license": "synthetic"}, "client_id": 96}
        for text in (
            json.dumps({"ib": broker}),
            json.dumps({"ib": broker, "core": ["OLD"], "budget": {}}),
            "---\nib: {client_id: 96, access: {}}\ncore: [OLD]\n...\n",
            "ib: {client_id: 96, access: {}, scanner: null}\ncore:\n  - OLD",
            "ib: {client_id: 96, access: {}}\nbudget:\n  lines: 15\n",
            "budget: {core: 1}\nib: {client_id: 96, access: {}}\n",
            "ib: {client_id: 96, access: {license: '假设'}}\r\ncore:\r\n  - OLD\r\n",
        ):
            with self.subTest(text=text):
                content, scanner = seats.prepare(text.encode(), POLICY)
                self.assertEqual(scanner, 0)
                expected = yaml.safe_load(text)
                expected.update(core=POLICY["core"], budget=POLICY["budget"])
                self.assertEqual(yaml.safe_load(content), expected)

    def test_indentless_core_from_default_yaml_dump(self):
        broker = {"access": {"license": "synthetic"}, "client_id": 96}
        base = {"core": ["OLD", "EXTRA"], "ib": broker}
        dumped = yaml.safe_dump(base)
        self.assertIn("core:\n- OLD", dumped)
        for text in (
            dumped,
            yaml.safe_dump({"ib": broker, "core": base["core"]}, sort_keys=False).rstrip(),
            "---\r\n" + dumped.replace("\n", "\r\n") + "...\r\n",
            "".join("  " + line for line in dumped.splitlines(keepends=True)),
            yaml.safe_dump(dict(base, budget={"reserve": 2})),
        ):
            with self.subTest(text=text):
                candidate, scanner = seats.prepare(text.encode(), POLICY)
                self.assertEqual(scanner, 0)
                self.assertEqual(
                    yaml.safe_load(candidate),
                    {"ib": broker, "core": POLICY["core"], "budget": POLICY["budget"]},
                )
        self.base.write_text(dumped)
        self.assertEqual(self.invoke(accepted=True)["core"], 2)
        self.assertEqual(yaml.safe_load(self.output.read_bytes())["core"], POLICY["core"])

    def test_bom_and_comments_before_local_grants(self):
        grant = yaml.safe_dump({"ib": {"access": {"license": "synthetic"}, "client_id": 96}})
        for old in (
            grant,
            "# keep local grant notes\n" + grant,
            "---\n# keep local grant notes\n" + grant + "...\n",
            "core:\n- OLD\n# keep local grant notes\n" + grant,
            "budget:\n  reserve: 3\n# keep local grant notes\n" + grant,
            "core:\n  - OLD\r\n# keep local grant notes\r\n" + grant,
        ):
            with self.subTest(text=old):
                content, _ = seats.prepare(old.encode("utf-8-sig"), POLICY)
                self.assertEqual(content, seats.prepare(old.encode(), POLICY)[0])
                expected = yaml.safe_load(old)
                expected.update(core=POLICY["core"], budget=POLICY["budget"])
                self.assertEqual(yaml.safe_load(content), expected)
                if "#" in old:
                    note_and_grant = old[old.index("#") : old.index("ib:") + len(grant)]
                    self.assertIn(note_and_grant.encode(), content)

    def test_missing_fields_preserve_final_block_scalar_without_newline(self):
        for style in ("|", ">", "|+", ">-"):
            for start in ("", "---\n", "# private\n--- # header\n"):
                for missing in ("", "core: [OLD]\n", "budget: {reserve: 3}\n"):
                    for body in (
                        f"ib:\n  client_id: 96\n  access:\n    license: {style}\n      synthetic",
                        "ib: {client_id: 96, access: {license: synthetic}}\n"
                        f"locked:\n  - {style}\n    KEEP",
                    ):
                        with self.subTest(style=style, start=start, missing=missing, body=body):
                            grant = "# local authorization\n" + body
                            original = start + missing + grant
                            content, _ = seats.prepare(original.encode(), POLICY)
                            expected = yaml.safe_load(original)
                            expected.update(core=POLICY["core"], budget=POLICY["budget"])
                            self.assertEqual(yaml.safe_load(content), expected)
                            self.assertIn(grant.encode(), content)
                            self.assertTrue(content.startswith(start.encode()))
                            self.assertEqual(seats.prepare(content, POLICY)[0], content)

    def test_refuse_ambiguous_yaml_and_impossible_scanner(self):
        for text in (
            CONFIG + "ib: {}\n",
            CONFIG.replace("client_id: 96", "client_id: 96,\n  client_id: 96"),
            CONFIG + "unexpected: 1\n",
            CONFIG + "---\nextra: 1\n",
            CONFIG + "sessions: &name {}\n",
            CONFIG + "sessions: !custom {}\n",
            CONFIG + "sessions: {<<: {}}\n",
            CONFIG.replace("scanner: {}", "scanner: false"),
            "local: {}",
            "ib: {}",
            "ib: ~",
            "ib: {client_id: 96, access: {}}\ncore: 1\n",
        ):
            with self.subTest(text=text), self.assertRaises((ValueError, yaml.YAMLError)):
                seats.prepare(text.encode(), POLICY)
        with self.assertRaisesRegex(ValueError, "candidate_size"):
            seats.prepare((CONFIG + "# " + "x" * seats.RADAR_LIMIT).encode(), POLICY)
        explicit = deepcopy(POLICY)
        explicit["budget"].update(premarket=15, scanner=5)
        self.assertEqual(seats.prepare(CONFIG.encode(), self.validate(explicit))[1], 5)
        with self.assertRaisesRegex(ValueError, "scanner_disabled"):
            seats.prepare(CONFIG.replace("scanner: {}", "").encode(), explicit)
        short = deepcopy(POLICY)
        short["budget"].update(locked=17, premarket=8)
        with self.assertRaisesRegex(ValueError, "scanner_capacity"):
            seats.prepare(CONFIG.encode(), self.validate(short))

    def test_fail_closed_on_file_attacks_permissions_and_bad_yaml(self):
        self.snapshot.chmod(0o640)
        self.assertIn("private_file", self.invoke())
        self.snapshot.chmod(0o600)
        self.private.chmod(0o750)
        self.assertIn("private_directory", self.invoke())
        self.private.chmod(0o700)
        alias = self.home / "alias"
        os.link(self.base, alias)
        self.assertIn("private_file", self.invoke())
        alias.unlink()
        alias.symlink_to(self.private)
        with self.assertRaises(OSError), seats.directory(alias):
            self.fail("followed a directory symlink")
        alias.unlink()
        self.base.rename(alias)
        self.base.symlink_to(alias)
        self.invoke()
        self.base.unlink()
        alias.rename(self.base)
        self.output.symlink_to(self.base)
        self.assertIn("candidate_exists", self.invoke())
        self.assertTrue(self.output.is_symlink())
        self.output.unlink()
        self.base.write_text("ib: [private-test-grant")
        self.invoke()
        self.assertFalse(self.output.exists())
        self.base.write_text(CONFIG)
        with (
            seats.directory(self.private) as folder,
            self.assertRaisesRegex(ValueError, "base_changed"),
        ):
            seats.stage(folder, b"other", b"candidate")
        self.assertFalse(self.output.exists())
        self.assertFalse(list(self.private.glob(".seats-*")))


if __name__ == "__main__":
    unittest.main()
