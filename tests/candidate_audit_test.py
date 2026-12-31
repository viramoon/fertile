"""Exercise the exact Finance audit in a temporary checkout with offline transports."""

from email.message import Message
from io import BytesIO
import json
import os
from pathlib import Path
import runpy
import shutil
import subprocess
import sys
import tempfile
import time
import tomllib
import unittest
from unittest.mock import patch
import urllib.request
from urllib.response import addinfourl

sys.path.insert(0, str(Path(__file__).resolve().parent))
import candidate_audit as audit

sys.path.insert(0, str(audit.ROOT / "scripts"))
import release_approval
import release_bundle

MARKER = "synthetic-read-marker"
STABLE = {
    "tag_name": "v1.231.0",
    "draft": False,
    "prerelease": False,
    "published_at": "2026-12-20T01:23:45Z",
}
PREVIEW = STABLE | {
    "tag_name": "v1.232.0-rc.1",
    "prerelease": True,
    "published_at": "2024-02-29T00:12:34.123456789+08:00",
}


def offline(handler, request):
    if request.get_header("Authorization") != "Bearer " + MARKER:
        raise AssertionError("missing read authorization")
    with Path(os.environ["TRACE"]).open("a") as trace:
        print(request.full_url, file=trace)
    headers = Message()
    status = int(os.environ["STATUS"])
    if status == 302:
        headers.add_header("Location", "https://example.invalid/redirect")
    body = os.environ.get("LATEST", json.dumps(STABLE)).encode()
    if request.full_url.endswith("?per_page=30"):
        status = int(os.environ.get("RECENT_STATUS", status))
        body = os.environ.get("RECENT", "[]").encode()
    result = addinfourl(BytesIO(body), headers, request.full_url, status)
    result.msg = "fixture"
    return result


# The script and its two Python programs are unmodified. Stub public transports
# and scanner executables in the temporary checkout only, never in the real audit.
STUB = r"""#!/bin/bash
set -eu
[[ ! -v GH_TOKEN && ! -v GITHUB_TOKEN && ! -v audit_read && ! -v BASH_ENV ]]
[[ $* != *synthetic-read-marker* ]]
name=${0##*/}
echo "$name $1" >> "$TRACE"
case "$name" in
  python3)
    if [[ $1 == -ISB ]]; then
      exec "$PY" -ISB "$HARNESS" query "$2" "$3" "$4"
    fi
    exec "$PY" "$@" ;;
  git)
    if [[ $1 == config ]]; then exec /usr/bin/git "$@"; fi
    if [[ $1 == rev-parse ]]; then echo "$PIN"; exit; fi
    case "${3:-}" in
      config) exec /usr/bin/git "$@" ;;
      rev-parse) echo "$PIN" ;;
      ls-remote) echo "$PIN refs/tags/v1.231.0"; echo "$PIN refs/tags/v1.232.0-rc.1" ;;
      ls-tree) echo pyproject.toml ;;
      show) printf '[project]\nversion="1.231.0"\n' ;;
    esac ;;
  curl) : ;;
  tar) cp "$RUNNER_TEMP/audit-tools/bin/cargo-audit" "${!#}/cargo-audit" ;;
  sha256sum) cat >/dev/null ;;
  cargo)
    if [[ $1 == tree ]]; then echo 'fixture v1.0.0'; fi ;;
  cargo-audit)
    if [[ $2 == --version ]]; then echo 'cargo-audit 0.23.0'; exit; fi
    count=1
    if [[ ${!#} == Cargo.lock ]]; then count=$FINANCE_PACKAGES; fi
    echo '{"vulnerabilities":{"count":0,"list":[],"found":false},"lockfile":{"dependency-count":'"$count"'},
      "database":{"advisory-count":1},"settings":{"ignore":[]},"warnings":{}}' ;;
  uv)
    if [[ $1 == --version ]]; then echo "uv $UV"; exit; fi
    [[ ! -v FAIL_SCAN ]]
    echo '{"vulnerabilities":[],"adverse_statuses":[],
      "summary":{"vulnerabilities":0,"adverse_statuses":0,"audited_packages":1}}' ;;
  *) exit 2 ;;
esac
"""


class CandidateAudit(unittest.TestCase):
    def setUp(self):
        versions = audit.pins()
        work = tempfile.TemporaryDirectory()
        self.addCleanup(work.cleanup)
        root = Path(work.name)
        self.root = root
        self.output = root / "nautilus-audit"
        self.output.mkdir()
        self.trace = root / "calls"
        self.trace.touch()
        for file in [
            "tests/candidate-audit-env.sh",
            "tests/candidate_audit.py",
            "deploy/toolchain.env",
            "finance/toolchain.env",
            "finance/.gitmodules",
            "finance/Cargo.toml",
            "finance/patches/nautilus.json",
            *("finance/scripts/" + name for name in audit.SCRIPTS),
        ]:
            (root / file).parent.mkdir(parents=True, exist_ok=True)
            shutil.copyfile(audit.ROOT / file, root / file)
        for path in ["Cargo.lock", "vendor/nautilus_trader/Cargo.lock", "uv.lock"]:
            lock = root / "finance" / path
            lock.parent.mkdir(parents=True, exist_ok=True)
            lock.write_text(
                '[[package]]\nname="fixture"\nversion="1.0.0"\n'
                'source="registry+https://github.com/rust-lang/crates.io-index"\n'
            )
        manifest = tomllib.loads((root / "finance/Cargo.toml").read_text())
        sdk = manifest["workspace"].get("dependencies", {}).get("ibapi")
        if sdk:
            with (root / "finance/Cargo.lock").open("a") as lockfile:
                lockfile.write(
                    '[[package]]\nname="ibapi"\nversion="3.2.0"\n'
                    f'source="git+{sdk["git"]}?rev={sdk["rev"]}#{sdk["rev"]}"\n'
                )
        tools = root / "audit-tools"
        (tools / "bin").mkdir(parents=True)
        (tools / "rust-version").write_text(versions["RUST_VERSION"])
        for name in ("python3", "git", "curl", "sha256sum", "tar", "cargo", "cargo-audit", "uv"):
            binary = tools / "bin" / name
            binary.write_text(STUB)
            binary.chmod(0o700)
        self.env = dict(
            PY=sys.executable,
            HARNESS=str(Path(__file__).resolve()),
            TRACE=str(self.trace),
            PATH="/usr/bin:/bin",
            HOME=str(root),
            RUNNER_TEMP=str(root),
            GITHUB_WORKSPACE=str(root),
            GITHUB_SHA="a" * 40,
            GITHUB_RUN_ID="42",
            GITHUB_RUN_ATTEMPT="2",
            STATUS="200",
            PIN=versions["NAUTILUS_COMMIT"],
            FINANCE_PACKAGES="2" if sdk else "1",
            UV=versions["UV_VERSION"],
        )

    def assess(self, *, success=False, **overrides):
        command = (
            'BASH_ENV="$GITHUB_WORKSPACE/tests/candidate-audit-env.sh" '
            'exec bash finance/scripts/nautilus-audit.sh "$RUNNER_TEMP/nautilus-audit"'
        )
        result = subprocess.run(
            ["bash", "-ec", command],
            cwd=self.root,
            capture_output=True,
            text=True,
            env=self.env | {"GH_TOKEN": MARKER} | overrides,
            timeout=15,
        )
        self.assertNotIn(MARKER, result.stdout + result.stderr + self.trace.read_text())
        for file in self.output.iterdir():
            self.assertNotIn(MARKER.encode(), file.read_bytes())
        self.assertEqual(result.returncode == 0, success, result.stderr)
        return result.stderr

    def test_actual_shell_and_finance_scripts_confine_authorization(self):
        started = int(time.time())
        self.assess(success=True)
        calls = self.trace.read_text().splitlines()
        self.assertEqual(
            [line for line in calls if line.startswith("https://")],
            [audit.RELEASES + "/latest", audit.RELEASES + "?per_page=30"],
        )
        self.assertEqual(calls.count("cargo fetch"), 2)
        self.assertEqual(calls.count("cargo-audit audit"), 3)
        self.assertIn("uv audit", calls)
        with patch.dict(os.environ, self.env, clear=True):
            expected = audit.binding(self.output, started=started)
            with self.assertRaisesRegex(ValueError, "stale"):
                audit.binding(self.output, started=started + 86400)
            for key in ("GITHUB_SHA", "GITHUB_RUN_ID", "GITHUB_RUN_ATTEMPT"):
                with patch.dict(os.environ, {key: "b" * 40 if key == "GITHUB_SHA" else "3"}):
                    self.assertNotEqual(audit.binding(self.output), expected)
            os.environ["AUDIT_DIGEST"] = expected
            with patch.object(sys, "argv", ["test", "verify", str(self.output)]):
                with self.assertRaisesRegex(ValueError, "read-only"):
                    audit.main()
                with patch.object(audit.os, "statvfs") as statvfs:
                    statvfs.return_value.f_flag = os.ST_RDONLY
                    audit.main()
                    (self.output / "compiled-tree.txt").write_text("modified")
                    with self.assertRaisesRegex(ValueError, "modified"):
                        audit.main()
                    (self.output / "compiled-tree.txt").unlink()
                    with self.assertRaisesRegex(ValueError, "incomplete"):
                        audit.main()

    def package(self):
        identity = {
            "nautilus_commit": self.env["PIN"],
            "dependency_sha256": {
                "finance/" + name: audit.digest(self.root / "finance" / name)
                for name in (*release_bundle.RUST_LOCKS.values(), "uv.lock")
            },
        }
        with patch.object(release_bundle, "REPO", self.root):
            return release_bundle.audit_summary(self.output, identity)

    def check_review(self, recent, *, preview=False):
        started = int(time.time())
        self.assess(success=True, RECENT=json.dumps(recent))
        evidence = {p.name: p.read_bytes() for p in self.output.iterdir()}
        self.assertEqual(set(evidence), set(audit.REPORTS))
        original = json.loads(evidence["upstream.json"])
        self.assertEqual("preview" in original, preview)
        self.assertEqual(self.trace.read_text().count("https://"), 2)
        with (
            patch.dict(os.environ, self.env, clear=True),
            patch.object(sys, "argv", ["test", "verify", str(self.output)]),
            patch.object(audit.os, "statvfs") as statvfs,
        ):
            os.environ["AUDIT_DIGEST"] = audit.binding(self.output, started=started)
            statvfs.return_value.f_flag = os.ST_RDONLY
            audit.main()
            review = json.loads(json.dumps(self.package()))
        self.assertEqual(review["upstream"]["preview"], original.get("preview"))
        for key in ("pinned", "stable", "auto_upgrade"):
            self.assertEqual(review["upstream"][key], original[key])
        self.assertEqual(release_approval.expected_issues(review), [])
        release = {
            "fertile_version": "1.0.0",
            "fertile": self.env["GITHUB_SHA"],
            "build_source": {"github_run_id": self.env["GITHUB_RUN_ID"]},
        }
        intent = release_approval.intent({"review": review, "release": release}, "a" * 64)
        self.assertEqual(intent["review_sha256"], release_approval.fingerprint(review))
        self.assertEqual({p.name: p.read_bytes() for p in self.output.iterdir()}, evidence)

    def test_packaged_review_binds_the_checkout_and_official_release_source(self):
        self.assess(success=True)
        path = self.output / "upstream.json"
        report = json.loads(path.read_bytes())
        review = self.package()["upstream"]
        official = "https://github.com/nautechsystems/nautilus_trader.git"
        self.assertEqual(review["source_url"], report.get("source_url", official))
        self.assertEqual(review["upstream_url"], official)
        for field in ("source_url", "upstream_url"):
            path.write_text(json.dumps(report | {field: "https://example.invalid/other.git"}))
            with self.assertRaisesRegex(ValueError, "declared source"):
                self.package()

    def test_empty_recent_list_is_explicit_in_the_packaged_review(self):
        self.check_review([])

    def test_packaging_blocks_hidden_findings_and_adverse_statuses(self):
        self.assess(success=True, RECENT="[]")
        package = {"name": "fixture", "version": "1"}
        for filename, field, extra, error in (
            (
                "nautilus-rustsec.json",
                "vulnerabilities",
                {"advisory": {"id": "RUSTSEC-TEST"}, "package": package},
                "advisories differ",
            ),
            (
                "uv-audit.json",
                "vulnerabilities",
                {"id": "PYSEC-TEST", "dependency": package},
                "advisories differ",
            ),
            ("uv-audit.json", "adverse_statuses", package, "adverse package"),
        ):
            with self.subTest(filename=filename, field=field):
                path = self.output / filename
                original = path.read_bytes()
                data = json.loads(original)
                entries = data[field]
                if isinstance(entries, dict):
                    entries = entries["list"]
                entries.append(extra)
                path.write_text(json.dumps(data))
                with self.assertRaisesRegex(ValueError, error):
                    self.package()
                path.write_bytes(original)

    def test_stable_only_is_distinct_from_an_invalid_or_missing_snapshot(self):
        self.check_review([{"tag_name": "v1.231.0", "draft": False, "prerelease": False}])
        path = self.output / "upstream.json"
        original = json.loads(path.read_bytes())
        for key in ("pinned", "stable"):
            path.write_text(json.dumps({k: v for k, v in original.items() if k != key}))
            with self.assertRaisesRegex(ValueError, "invalid upstream"):
                self.package()
        for bad in (None, [], {}, {"tag": "v1.232.0-rc.1", "commit": "bad"}, original["stable"]):
            path.write_text(json.dumps(original | {"preview": bad}))
            with self.assertRaisesRegex(ValueError, "invalid upstream preview"):
                self.package()

    def test_preview_survives_packaging_intact(self):
        # A draft, a nonmatching tag and a later match aren't selected.
        # Their timestamps can be absent or null.
        self.check_review(
            [
                PREVIEW | {"draft": True, "published_at": None},
                {"tag_name": "experimental", "draft": False, "prerelease": True},
                PREVIEW,
                PREVIEW | {"tag_name": "v2.0.0rc11", "published_at": None},
            ],
            preview=True,
        )
        review = self.package()["upstream"]
        for name, fixture in (("stable", STABLE), ("preview", PREVIEW)):
            self.assertEqual(review[name]["published_at"], fixture["published_at"])

    def reject_review(self, key):
        message = f"invalid upstream {key} snapshot"
        with (
            patch.dict(os.environ, self.env, clear=True),
            self.assertRaisesRegex(ValueError, message),
        ):
            audit.binding(self.output)
        with self.assertRaisesRegex(ValueError, message):
            self.package()

    def test_selected_stable_object_timestamp_never_reaches_approval(self):
        self.assess(success=True, LATEST=json.dumps(STABLE | {"published_at": {}}))
        self.reject_review("stable")

    def test_selected_preview_array_timestamp_never_reaches_approval(self):
        self.assess(success=True, RECENT=json.dumps([PREVIEW | {"published_at": []}]))
        self.reject_review("preview")

    def test_selected_publication_time_requires_real_date_time_and_offset(self):
        self.assess(success=True, RECENT=json.dumps([PREVIEW]))
        path = self.output / "upstream.json"
        source = json.loads(path.read_bytes())
        for key in ("stable", "preview"):
            row = source[key].copy()
            del row["published_at"]
            path.write_text(json.dumps(source | {key: row}))
            self.reject_review(key)
            for value in (
                None,
                True,
                1,
                {},
                [],
                "",
                "fixture",
                "2026-01-01",
                "2026-02-29T12:00:00Z",
                "2026-03-01T24:00:00Z",
                "2026-03-01T12:00:00",
                "2026-03-01T12:00:00+00:60",
                "2026-03-01T12:00:00+24:00",
                "2026-03-01T12:00:00Z\n",
            ):
                with self.subTest(key=key, value=value):
                    path.write_text(json.dumps(source | {key: row | {"published_at": value}}))
                    self.reject_review(key)
            for stamp in ("2025-01-01T00:00:00-03:30", "2024-02-29t11:30:00.1z"):
                path.write_text(json.dumps(source | {key: row | {"published_at": stamp}}))
                self.assertEqual(self.package()["upstream"][key]["published_at"], stamp)

    def test_snapshot_tags_follow_the_pinned_finance_patterns(self):
        self.assess(success=True, RECENT=json.dumps([PREVIEW]))
        path = self.output / "upstream.json"
        source = json.loads(path.read_bytes())
        scripts = audit.FINANCE / "scripts"
        with patch.object(sys, "path", [str(scripts), *sys.path]):
            finance = runpy.run_path(str(scripts / "nautilus_upstream.py"))
        for key in ("stable", "preview"):
            for tag in (
                "v",
                "vgarbage",
                "v1.232.0-xyz",
                "v1.232.0",
                "v01.2.0",
                "v1.2.3rc11",
                "v1.232.0-rc.1",
                "v01.2.03alpha.4",
                "v1.2.3-beta4",
                "v1.2.3rc",
                "v1.2.3-rc1\n",
                "v1.2.3４",
            ):
                with self.subTest(key=key, tag=tag):
                    row = source[key] | {"tag": tag}
                    row["url"] = row["url"].rsplit("/", 1)[0] + "/" + tag
                    path.write_text(json.dumps(source | {key: row}))
                    if finance[key.upper()].fullmatch(tag):
                        self.assertEqual(self.package()["upstream"][key]["tag"], tag)
                    else:
                        self.reject_review(key)

    def test_second_query_must_return_a_complete_list(self):
        for status, body in (("403", "[]"), ("206", "[]"), ("200", "{}"), ("200", "[{}]")):
            with self.subTest(status=status, body=body):
                self.trace.write_text("")
                self.assess(RECENT_STATUS=status, RECENT=body)
                self.assertEqual(self.trace.read_text().count("https://"), 2)
                self.assertNotIn("curl", self.trace.read_text())
                self.assertFalse(any(self.output.iterdir()))

    def test_rate_limit_and_redirect_fail_without_retry_or_security_digest(self):
        for code, error in (("403", "HTTP Error 403"), ("302", "redirect refused")):
            with self.subTest(code=code):
                self.trace.write_text("")
                self.assertIn(error, self.assess(STATUS=code))
                calls = self.trace.read_text()
                self.assertEqual(calls.count("https://"), 1)
                self.assertNotIn("curl", calls)
                self.assertFalse(any(self.output.iterdir()))

    def test_missing_authorization_modified_script_and_old_directory_fail_closed(self):
        self.assess(GH_TOKEN="")
        self.assertFalse(self.trace.read_text())
        (self.output / "old").touch()
        self.assess()
        (self.output / "old").unlink()
        (self.root / "finance/scripts/nautilus_inputs.py").write_text("# modified")
        self.assertIn("Finance audit changed", self.assess())
        self.assertNotIn("https://", self.trace.read_text())

    def test_modified_source_declaration_stops_before_upstream_calls(self):
        (self.root / "finance/.gitmodules").write_text("# unreviewed source")
        self.assertIn("Finance source changed", self.assess())
        self.assertNotIn("https://", self.trace.read_text())

    def test_toolchain_and_executable_mismatches_are_rejected(self):
        with patch.object(audit.subprocess, "check_output", return_value="Python 0.0.0"):
            with self.assertRaisesRegex(ValueError, "unexpected audit tool version"):
                audit.tools(self.root / "audit-tools")
        with (self.root / "finance/toolchain.env").open("a") as config:
            config.write("\nUV_VERSION=0.0.0\n")
        self.assertIn("Finance toolchain mismatch", self.assess())
        self.assertNotIn("https://", self.trace.read_text())

    def test_partial_scan_is_not_a_candidate(self):
        self.assess(FAIL_SCAN="1")
        self.assertTrue((self.output / "upstream.json").exists())
        with self.assertRaisesRegex(ValueError, "incomplete"):
            audit.binding(self.output)


if __name__ == "__main__":
    if sys.argv[1:2] == ["query"]:
        sys.argv = sys.argv[2:]
        with patch.object(urllib.request.HTTPSHandler, "https_open", offline):
            runpy.run_path(sys.argv[0], run_name="__main__")
    else:
        unittest.main()
