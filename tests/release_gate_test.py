"""Test the release boundaries independently of network access and live credentials."""

import copy
from datetime import UTC, datetime, timedelta
from io import BytesIO
import json
import os
from pathlib import Path
import subprocess
import sys
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch
from zipfile import ZipFile

import yaml

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "scripts"))

import admin_transaction as trx
import approved_wheels as wheels
import release_approval as approval
from release_control import REPOSITORY, archive_name
from release_identity import digest
from release_observe import summarize
import verify_candidate as candidate

SHA = "a" * 40
SUM = "c" * 64
WHEEL = "b" * 64


def reading(second):
    return {
        "seconds": second,
        "healthy": True,
        "probe_ns": 1000 + second,
        "process": {
            name: {
                "pid": index + 1,
                "cpu_ticks": second,
                "rss_kib": 100,
                "start_ticks": 21,
            }
            for index, name in enumerate(trx.CORE)
        },
    }


class Approval(unittest.TestCase):
    def setUp(self):
        self.metadata = {
            "release": {
                "fertile": SHA,
                "fertile_version": "1.0.0",
                "release_id": SUM,
                "nautilus": {"sha256": WHEEL},
                "build_source": {"github_run_id": "314"},
            },
            "sha256": SUM,
            "acceptance": {"result_sha256": SUM},
            "review": {
                "adverse": [],
                "finance_advisories": ["RUSTSEC-TEST"],
                "security": {
                    "checked_at": datetime.now(UTC).isoformat(),
                    "advisories": [{"id": "RUSTSEC-TEST"}],
                    "python": [{"id": "PYSEC-TEST"}],
                },
            },
        }
        self.rows = [reading(i) for i in range(0, 86401, 300)]
        self.observation = {
            "fertile": SHA,
            "release_id": SUM,
            "archive_sha256": SUM,
            "wheel_sha256": WHEEL,
            "result_sha256": SUM,
            "samples_sha256": SUM,
            **summarize(self.rows, 86400, 300),
        }
        self.decision = {
            **approval.intent(self.metadata, SUM),
            "observation": self.observation,
            "license_review": "test only",
            "security_review": "test only",
            "advisories": {
                key: {"decision": "mitigated", "reason": "synthetic decision"}
                for key in ("RUSTSEC-TEST", "PYSEC-TEST")
            },
        }

    def test_draft_requires_fresh_audit_and_each_disposition(self):
        approval.decision(self.metadata, SUM, self.decision)
        for override in [
            {"advisories": {}},
            {"license_review": " "},
            {"security_review": ""},
            {"sha256sums": WHEEL},
            {"commit": "e" * 40},
            {"review_sha256": SUM},
        ]:
            with self.subTest(override=override), self.assertRaises(ValueError):
                approval.decision(self.metadata, SUM, self.decision | override)
        self.decision["advisories"]["PYSEC-TEST"]["reason"] = " "
        with self.assertRaisesRegex(ValueError, "unresolved"):
            approval.decision(self.metadata, SUM, self.decision)
        old = datetime.now(UTC) - timedelta(days=8)
        self.metadata["review"]["security"]["checked_at"] = old.isoformat()
        self.decision.update(approval.intent(self.metadata, SUM))
        with self.assertRaisesRegex(ValueError, "stale"):
            approval.decision(self.metadata, SUM, self.decision)

    def test_one_day_means_continuous_observation_of_exact_bytes(self):
        self.assertTrue(self.observation["passed"])
        self.assertEqual(self.observation["cpu_ticks"], dict.fromkeys(trx.CORE, 86400))
        for key, value in (
            ("wheel_sha256", SUM),
            ("archive_sha256", WHEEL),
            ("result_sha256", WHEEL),
            ("seconds", 86399.999),
            ("errors", 1),
            ("recoveries", 1),
            ("samples", 3),
            ("max_gap", 601),
            ("cpu_ticks", {}),
            ("probe_ns", dict(p50=9, p95=8, p99=99)),
        ):
            with self.subTest(field=key), self.assertRaises(ValueError):
                approval.observation(self.metadata, self.observation | {key: value})

    def test_missing_samples_pid_changes_and_recoveries_fail(self):
        for case in ("short", "stalled", "restart", "recovery"):
            rows = copy.deepcopy(self.rows)
            if case == "short":
                rows.pop()
            elif case == "stalled":
                del rows[10:12]
            elif case == "restart":
                rows[-1]["process"]["web"]["pid"] = 500
            else:
                rows[3]["healthy"] = False
            report = summarize(rows, 86400, 300)
            with self.subTest(case=case):
                self.assertFalse(report["passed"])
                if case == "recovery":
                    self.assertEqual((report["errors"], report["recoveries"]), (1, 1))
                if case == "restart":
                    self.assertEqual(report["restarts"]["web"], 1)

    def test_only_original_owner_comment_after_the_integrated_run(self):
        completed = "2026-01-01T00:00:00Z"
        comment = {
            "user": {"login": REPOSITORY.split("/")[0], "type": "User"},
            "author_association": "OWNER",
            "issue_url": "https://api.github.com/repos/" + REPOSITORY + "/issues/1",
            "created_at": "2026-02-01T00:00:00Z",
            "updated_at": "2026-02-01T00:00:00Z",
            "body": json.dumps(self.decision),
        }
        pr = {"merged": True, "merge_commit_sha": SHA, "base": {"ref": "main"}}
        with patch.object(approval, "api", return_value=pr):
            self.assertEqual(
                approval.approval_comment(comment, SHA, completed), self.decision
            )
            for changes in [
                {"author_association": "COLLABORATOR"},
                {"updated_at": completed},
                {"issue_url": "https://api.github.com/repos/other/repo/issues/1"},
                {"created_at": completed, "updated_at": completed},
            ]:
                with self.assertRaises(ValueError):
                    approval.approval_comment(comment | changes, SHA, completed)
            with self.assertRaises(ValueError):
                approval.approval_comment(comment, "e" * 40, completed)

    def test_historical_tag_cannot_be_published(self):
        with (
            patch.dict(
                os.environ,
                GITHUB_SHA=SHA,
                GITHUB_REPOSITORY=REPOSITORY,
                GITHUB_REF="refs/tags/v1.0.0",
            ),
            patch.object(Path, "read_text", return_value="1.0.0\n"),
        ):
            with self.assertRaisesRegex(ValueError, "historical"):
                approval.authorize(ROOT, "314", "1", "publish v1.0.0 " + SHA)

    def test_only_successful_main_runs_for_each_project(self):
        for module, repo, workflow in (
            (approval, REPOSITORY, "release-validation"),
            (wheels, wheels.PROJECT, "nautilus-wheel"),
        ):

            def check(info):
                if module is approval:
                    approval.approved_run(info, SHA, 314)
                else:
                    wheels.run_identity(info, SHA)

            run = {
                "id": 314,
                "run_attempt": 1,
                "path": f".github/workflows/{workflow}.yml",
                "head_repository": {"full_name": repo},
                "repository": {"full_name": repo},
                "head_sha": SHA,
                "head_branch": "main",
                "event": "push",
                "status": "completed",
                "conclusion": "success",
            }
            check(run)
            for changes in [
                {"head_sha": "f" * 40},
                {"event": "pull_request"},
                {"conclusion": "skipped"},
                {"head_repository": {"full_name": "other/other"}},
                {"head_branch": "dev"},
            ]:
                with self.assertRaises(ValueError):
                    check(run | changes)


class Transport(unittest.TestCase):
    def setUp(self):
        temp = TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.base = Path(temp.name)

    def test_exact_assets_and_digests(self):
        version = "v1.0.0"
        names = [
            "RELEASE-NOTES.md",
            "install.sh",
            "manifest.json",
            "nautilus-source.tar.zst",
            archive_name(version),
        ]
        for name in names:
            (self.base / name).write_text(name)
        (self.base / "SHA256SUMS").write_text(
            "".join(f"{digest(self.base / n)}  {n}\n" for n in names)
        )
        self.assertEqual(set(candidate.files(self.base, version)), set(names))
        inventory = candidate.inventory(self.base)
        self.assertEqual(set(inventory), {*names, "SHA256SUMS"})
        for name, row in inventory.items():
            asset = self.base / name
            self.assertEqual(row, {"bytes": asset.stat().st_size, "sha256": digest(asset)})
        extra = self.base / "production.env"
        extra.touch()
        with self.assertRaisesRegex(ValueError, "unexpected assets"):
            candidate.files(self.base, version)
        extra.unlink()
        (self.base / "install.sh").write_text("substituted")
        with self.assertRaisesRegex(ValueError, "checksum"):
            candidate.files(self.base, version)

    def test_service_linkage_does_not_require_builder_libraries(self):
        listing = """Class: ELF64
Machine: Advanced Micro Devices X86-64
[Requesting program interpreter: /lib64/ld-linux-x86-64.so.2]
GNU_STACK 0 0 0 0 0 RW 0
GNU_RELRO
BIND_NOW
(NEEDED) Shared library: [libc.so.6]
Name: GLIBC_2.36
"""
        binary = self.base / "web"
        with patch.object(candidate.subprocess, "check_output", return_value=listing):
            candidate.service_linkage(binary)
        for old, new in [
            ("RW 0", "RWE 0"), ("2.36", "2.37"), ("ELF64", "ELF32"),
            ("X86-64", "AArch64"), ("BIND_NOW", ""), ("GNU_RELRO", ""),
            ("lib64", "opt"), ("BIND_NOW", "BIND_NOW\n(RUNPATH) [/build]"),
            ("BIND_NOW", "BIND_NOW\n(NEEDED) Shared library: [liblocal.so]"),
        ]:
            with (
                self.subTest(new=new),
                patch.object(candidate.subprocess, "check_output", return_value=listing.replace(old, new)),
                self.assertRaisesRegex(ValueError, "incompatible service ELF"),
            ):
                candidate.service_linkage(binary)

    def test_path_marker_split_across_blocks(self):
        stream = BytesIO(b"x" * (1024**2 - 3) + b"/home/runner/checkout/src")
        with self.assertRaisesRegex(ValueError, "build path"):
            candidate.inspect_stream(stream, "binary")

    def test_interrupted_action_download_restarts_without_appending_or_logging_urls(self):
        path = self.base / "download"
        writes = [b"a longer partial body", b"valid"]

        def interrupted(command, *, stdout, stderr, timeout):
            stdout.write(writes.pop(0))
            return wheels.subprocess.CompletedProcess(command, int(bool(writes)), stderr=b"private")

        with (
            patch.object(wheels.time, "sleep"),
            patch.object(wheels.subprocess, "run", side_effect=interrupted),
        ):
            wheels.archive_file("artifacts/23/zip", path)
        self.assertEqual(path.read_bytes(), b"valid")
        with (
            patch.object(wheels.time, "sleep"),
            patch.object(wheels.subprocess, "run", side_effect=wheels.subprocess.TimeoutExpired(
                ["gh"], 900, stderr=b"temporary-signed-url"
            )) as fetch,
            self.assertRaisesRegex(ValueError, "Actions download failed") as failure,
        ):
            wheels.archive_file("artifacts/24/zip", self.base / "failed")
        self.assertEqual(fetch.call_count, 3)
        self.assertNotIn("temporary-signed-url", str(failure.exception))

    def test_action_artifact_integrity_and_path_traversal(self):
        archive = self.base / "314.zip"
        with ZipFile(archive, "w") as zipfile:
            for name in ("source-commit", "SHA256SUMS", "build.json", "../escape.whl"):
                zipfile.writestr(name, b"invalid")
        row = {
            "id": 314,
            "size_in_bytes": archive.stat().st_size,
            "digest": "sha256:" + digest(archive),
        }
        with self.assertRaisesRegex(ValueError, "unsafe artifact"):
            wheels.download(row, self.base / "nautilus-release", archives=self.base)
        self.assertFalse((self.base / "escape.whl").exists())
        with self.assertRaisesRegex(ValueError, "integrity"):
            wheels.download(
                row | {"digest": "sha256:" + SUM},
                self.base / "tampered",
                archives=self.base,
            )

    def test_reject_evidence_only_for_real_builds(self):
        expected = {"wheels": {mode: {"sha256": SUM} for mode in wheels.MODES}}
        with (
            patch.object(wheels, "proposal", return_value=expected),
            self.assertRaises(ValueError),
        ):
            wheels.bind_reports({}, self.base)


class WheelReuse(unittest.TestCase):
    def setUp(self):
        temp = TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        base = Path(temp.name)
        self.repo = base / "finance"
        self.repo.mkdir()
        self.git("init", "-q")
        override = patch.object(wheels, "REPO", base)
        override.start()
        self.addCleanup(override.stop)
        self.service = "crates/finance-ib/src/lib.rs"
        self.manual = "docs/history.md"
        self.protected = [
            "uv.lock", "patches/index.json", "toolchain.env", "vendor/upstream",
            "scripts/build.sh", ".github/workflows/nautilus-wheel.yml",
            "tests/golden.json", "crates/finance-ib/Cargo.toml",
        ]
        for name in [*self.protected, self.service, self.manual]:
            path = self.repo / name
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text("baseline")
        self.first = self.commit()
        (self.repo / self.service).write_text("new service")
        (self.repo / self.manual).write_text("new manual")
        self.second = self.commit()

    def git(self, *args):
        return subprocess.check_output(
            ["git", "-C", self.repo, "-c", "user.name=Test", "-c", "user.email=test@example.invalid", *args],
            text=True,
        ).strip()

    def commit(self):
        self.git("add", "-A")
        self.git("commit", "-qm", "synthetic fixture")
        return self.git("rev-parse", "HEAD")

    def test_original_receipt_and_exact_consumer_are_both_required(self):
        approval = {"finance": self.first, "repository": wheels.PROJECT, "run": 7}
        self.assertEqual(wheels.for_consumer(approval, self.first), approval)
        with self.assertRaisesRegex(ValueError, "stale"):
            wheels.wheel_producer(approval, self.second)
        pin = wheels.for_consumer(approval, self.second)
        self.assertEqual(wheels.wheel_producer(pin, self.second), self.first)
        self.assertEqual(pin["finance"], self.second)
        self.assertEqual(pin["reuse"]["changed"], [self.service, self.manual])
        self.assertEqual(approval["finance"], self.first)
        self.assertEqual(pin["run"], approval["run"])
        for diff in ({"changed": []}, {"unchanged_tree_sha256": SUM}, {"producer": self.second}):
            with self.subTest(diff=diff), self.assertRaises(ValueError):
                wheels.wheel_producer(pin | {"reuse": pin["reuse"] | diff}, self.second)
        with self.assertRaisesRegex(ValueError, "ancestor"):
            wheels.service_change(self.second, self.first)
        with self.assertRaisesRegex(ValueError, "invalid"):
            wheels.service_change("HEAD", self.second)

    def test_no_reuse_for_new_paths_modes_or_native_inputs(self):
        for name in self.protected:
            path = self.repo / name
            path.write_text("other")
            with self.subTest(name=name), self.assertRaisesRegex(ValueError, "new Wheel"):
                wheels.service_change(self.first, self.commit())
            path.write_text("baseline")
        (self.repo / self.service).chmod(0o755)
        with self.assertRaisesRegex(ValueError, "new Wheel"):
            wheels.service_change(self.first, self.commit())
        (self.repo / self.service).chmod(0o644)
        (self.repo / "docs/extra.md").touch()
        with self.assertRaisesRegex(ValueError, "file set"):
            wheels.service_change(self.first, self.commit())
        (self.repo / "docs/extra.md").unlink()
        (self.repo / self.service).unlink()
        with self.assertRaisesRegex(ValueError, "file set"):
            wheels.service_change(self.first, self.commit())


class Readiness(unittest.TestCase):
    def test_replay_requires_fresh_non_empty_market_and_matching_binary(self):
        info = {
            "systemd": "active",
            "services": {
                name: dict(
                    pid=42,
                    state="RUNNING",
                    release=str(trx.release(SHA)),
                    live=200,
                    ready=200,
                )
                for name in trx.CORE
            },
        }
        market = dict(source="replay", instrument_count=1, fresh=True, state="ready")
        web = dict(version="1.0.0", commit=SHA)
        state = dict(
            web=web,
            database={"ok": True},
            finance={"ok": True, "circuit": "closed"},
            market=market,
        )
        with (
            patch.object(trx, "status", return_value=info),
            patch.object(trx.host, "public_config", return_value={}),
            patch.object(trx.os, "geteuid", return_value=1000),
            patch.object(trx, "build_opener") as opener,
        ):

            def probe(data):
                opener.return_value.open.return_value = BytesIO(
                    json.dumps(data).encode()
                )
                return trx.probe(SHA, "1.0.0", SHA)

            self.assertEqual(probe(state), info)
            for change in [
                {"market": market | {"source": "ibkr"}},
                {"market": market | {"fresh": False}},
                {"market": market | {"instrument_count": 0}},
                {"market": market | {"state": "starting"}},
                {"web": web | {"commit": "b" * 40}},
                {"database": {"ok": False}},
            ]:
                with self.subTest(change=change), self.assertRaises(ValueError):
                    probe(state | change)


class Workflow(unittest.TestCase):
    def test_every_sensitive_input_requires_validation_and_only_dispatch_can_publish(
        self,
    ):
        workflows = ROOT / ".github/workflows"
        validation = yaml.safe_load((workflows / "release-validation.yml").read_text())
        self.assertEqual(validation[True]["push"]["branches"], ["main"])
        paths = validation[True]["pull_request"]["paths"]
        self.assertEqual(validation[True]["push"]["paths"], paths)
        self.assertTrue(
            {
                "finance",
                "frontend",
                "web",
                "VERSION",
                "scripts/**",
                "deploy/**",
                ".github/workflows/**",
                "install.sh",
                "RELEASES.md",
            }
            <= set(paths)
        )
        self.assertEqual(
            validation["permissions"], {"actions": "read", "contents": "read"}
        )
        for job in validation["jobs"].values():
            self.assertNotIn("if", job)
            for step in job["steps"]:
                self.assertFalse(step.get("continue-on-error"))
                self.assertNotIn("if", step)
        publish = yaml.safe_load((workflows / "release.yml").read_text())
        self.assertEqual(set(publish[True]), {"workflow_dispatch"})
        promote = publish["jobs"]["promote"]
        self.assertEqual(promote["needs"], "authorization")
        self.assertEqual(promote["environment"], "production")
        self.assertNotIn(
            "write", publish["jobs"]["authorization"]["permissions"].values()
        )
        self.assertEqual(promote["permissions"]["id-token"], "write")
        for wf in (validation, publish):
            for job in wf["jobs"].values():
                for step in job["steps"]:
                    if "uses" in step:
                        self.assertRegex(
                            step["uses"], r"^actions/[a-z-]+@[a-f0-9]{40}$"
                        )


if __name__ == "__main__":
    unittest.main()
