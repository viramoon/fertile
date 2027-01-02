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

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))
sys.path.insert(0, str(Path(__file__).resolve().parent))

import admin_transaction as trx
import approved_wheels as wheels
import candidate_publish as publish
import release_approval as approval
import release_bundle as bundle
import release_identity as identity
import release_notices as notices
import release_observe_test as observations
from release_control import REPOSITORY, archive_name
from release_identity import digest
from release_observe import OBSERVATION_PLATFORM, summarize
from release_wheels import compatible_platform, inventory as wheel_inventory
import verify_candidate as candidate

ROOT = Path(__file__).resolve().parents[1]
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
                "finance_commit": "f" * 40,
                "target": {"os": "Linux", "arch": "x86_64"},
                "dependency_sha256": {"finance/Cargo.lock": SUM},
                "release_id": SUM,
                "nautilus": {"sha256": WHEEL},
                "build_source": {"github_run_id": "314"},
            },
            "sha256": SUM,
            "acceptance": {"result_sha256": SUM},
            "files": {
                "notices/" + name: {"size": 10, "sha256": SUM}
                for name in ("third-party.json", "NOTICE", "GPL-3", "LGPL-3")
            },
            "wheelhouse": [{"sha256": WHEEL, "license": "MIT", "license_files": []}],
            "review": {
                "adverse": [],
                "finance_advisories": ["RUSTSEC-TEST"],
                "security": {
                    "checked_at": datetime.now(UTC).isoformat(),
                    "database": "b" * 40,
                    "status": "review_required",
                    "in_build_tree": 1,
                    "finance_vulnerabilities": 1,
                    "finance_warnings": {},
                    "warnings": {},
                    "advisories": [{"id": "RUSTSEC-TEST", "in_build_tree": True}],
                    "python": [{"id": "PYSEC-TEST"}],
                    "registry": {
                        "finance": {"registry_packages": 1, "yanked": []},
                        "nautilus": {"registry_packages": 1, "yanked": []},
                    },
                },
            },
        }
        self.rows = [reading(i) for i in range(0, 86401, 300)]
        self.observation = {
            "platform": OBSERVATION_PLATFORM,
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

    def test_withdrawals_need_decisions_even_if_advisories_were_resolved(self):
        scan = self.metadata["review"]["security"]["registry"]
        for project in ("nautilus", "finance"):
            scan[project]["yanked"].append({"name": "example", "version": "1.0"})
            self.decision.update(approval.intent(self.metadata, SUM))
            with self.assertRaisesRegex(ValueError, "missing or unrelated"):
                approval.decision(self.metadata, SUM, self.decision)
            self.decision["advisories"][f"yanked:{project}:example@1.0"] = {
                "decision": "mitigated",
                "reason": "test only",
            }
            approval.decision(self.metadata, SUM, self.decision)
        del scan["finance"]
        with self.assertRaisesRegex(ValueError, "coverage"):
            approval.expected_issues(self.metadata["review"])

    def test_wheel_license_needs_real_files_or_metadata(self):
        wheel = Path(self.enterContext(TemporaryDirectory())) / "sample.whl"

        def inspect(declaration, content=b""):
            with ZipFile(wheel, "w") as archive:
                archive.writestr(
                    "sample.dist-info/METADATA", f"Name: sample\nVersion: 1.0\n{declaration}\n"
                )
                archive.writestr("sample.dist-info/licenses/", b"")
                archive.writestr("sample.dist-info/licenses/COPYING", content)
            return wheel_inventory(wheel)

        self.assertEqual(inspect("License-Expression: Apache-2.0")["license"], "Apache-2.0")
        self.assertIn("MIT", inspect("Classifier: License :: OSI Approved :: MIT License")["license"])
        self.assertEqual(
            inspect("", b"license")["license_files"], ["sample.dist-info/licenses/COPYING"]
        )
        for missing in ("", "License: UNKNOWN", "Classifier: Programming Language :: Python"):
            with self.subTest(missing=missing), self.assertRaisesRegex(ValueError, "missing license"):
                inspect(missing)

    def test_registry_coverage_is_bound_to_each_real_package_version_and_lock(self):
        with TemporaryDirectory() as temp, patch.object(bundle, "REPO", Path(temp)):
            security = {
                "registry": {},
                "locks": {},
                "warnings": {},
                "finance_warnings": {},
            }
            for project, name in bundle.RUST_LOCKS.items():
                lock = Path(temp, "finance", name)
                lock.parent.mkdir(parents=True, exist_ok=True)
                lock.write_text(
                    '[[package]]\nname="local"\nversion="1.0.0"\n'
                    f'[[package]]\nname="{project}-dep"\nversion="2.0.0"\n'
                    'source="registry+https://github.com/rust-lang/crates.io-index"\n'
                )
                security["locks"][name] = digest(lock)
                security["registry"][project] = {"registry_packages": 1, "yanked": []}
            bundle.registry_coverage(security)
            scan = security["registry"]["finance"]
            for key, value in (
                ("registry_packages", 0),
                ("registry_packages", 2),
                ("yanked", [{"name": "finance-dep", "version": "2.0.0"}]),
            ):
                with (
                    patch.dict(scan, {key: value}),
                    self.assertRaisesRegex(ValueError, "coverage"),
                ):
                    bundle.registry_coverage(security)
            security["finance_warnings"]["yanked"] = 1
            scan["yanked"] = [{"name": "nautilus-dep", "version": "2.0.0"}]
            with self.assertRaisesRegex(ValueError, "coverage"):
                bundle.registry_coverage(security)
            scan["yanked"][0]["name"] = "finance-dep"
            bundle.registry_coverage(security)
            security["locks"]["Cargo.lock"] = SUM
            with self.assertRaisesRegex(ValueError, "coverage"):
                bundle.registry_coverage(security)

    def test_git_package_evidence_matches_the_exact_finance_lock(self):
        rev = "a" * 40
        source = f"git+https://github.com/viramoon/rust-ibapi.git?rev={rev}#{rev}"
        sdk = {"name": "ibapi", "version": "3.2.0", "source": source}
        with TemporaryDirectory() as temp, patch.object(bundle, "REPO", Path(temp)):
            security = {"registry": {}, "locks": {}, "warnings": {}, "finance_warnings": {}}
            for project, name in bundle.RUST_LOCKS.items():
                lock = Path(temp, "finance", name)
                lock.parent.mkdir(parents=True, exist_ok=True)
                contents = (
                    '[[package]]\nname="dep"\nversion="1.0.0"\n'
                    'source="registry+https://github.com/rust-lang/crates.io-index"\n'
                )
                if project == "finance":
                    contents += f'[[package]]\nname="ibapi"\nversion="3.2.0"\nsource="{source}"\n'
                lock.write_text(contents)
                security["locks"][name] = digest(lock)
                security["registry"][project] = {"registry_packages": 1, "yanked": []}
            with self.assertRaisesRegex(ValueError, "coverage"):
                bundle.registry_coverage(security)
            scan = security["registry"]["finance"]
            scan["git_packages"] = [sdk]
            bundle.registry_coverage(security)
            scan["git_packages"] = [sdk | {"source": source.replace(rev, "b" * 40)}]
            with self.assertRaisesRegex(ValueError, "coverage"):
                bundle.registry_coverage(security)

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
            ("platform", OBSERVATION_PLATFORM | {"distribution": "debian"}),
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

    def replay_summary(self):
        report = self.observation.copy()
        del report["completed_24h"]
        return report | {
            "seconds": 14400,
            "samples": 241,
            "interval": 60,
            "max_gap": 60,
            "cpu_ticks": dict.fromkeys(trx.CORE, 14400),
            "completed_4h": True,
            "stress": {
                "speedup": 60,
                "simulated_seconds": 864000,
                "minutes": 14400,
                "events": 864000,
                "digest": "d" * 64,
            },
        }

    def test_manual_and_candidate_evidence_cannot_be_interchanged(self):
        report = self.replay_summary()
        replay = approval.candidate_confirmation(self.metadata, SUM, report) | {
            "observation": report
        }
        approval.decision(self.metadata, SUM, replay, candidate=True)
        with self.assertRaises(ValueError):
            approval.decision(
                self.metadata,
                SUM,
                self.decision | {"observation": report},
                candidate=True,
            )
        with self.assertRaises(ValueError):
            approval.decision(self.metadata, SUM, self.decision, candidate=True)
        with patch.dict(os.environ, FERTILE_CANDIDATES="enabled"):
            with self.assertRaises(ValueError):
                approval.decision(self.metadata, SUM, replay)
        for extra in ({"stress": report["stress"]}, {"completed_4h": True}):
            with self.assertRaises(ValueError):
                approval.observation(self.metadata, self.observation | extra)

    def test_confirmation_cannot_turn_incomplete_or_failed_checks_into_approval(self):
        report = self.replay_summary()
        record = approval.candidate_confirmation(self.metadata, SUM, report)
        review = self.metadata["review"]
        scan = review["security"]
        now = datetime.now(UTC)
        for target, override in (
            (review, {"adverse": [{"name": "example"}]}),
            (scan, {"checked_at": (now - timedelta(days=7)).isoformat()}),
            (scan, {"checked_at": (now + timedelta(hours=1)).isoformat()}),
            (scan, {"checked_at": "2026-01-01T00:00:00"}),
            (scan, {"registry": {"finance": scan["registry"]["finance"]}}),
            (scan, {"in_build_tree": 0}),
            (scan, {"status": "failed"}),
            (scan, {"status": "no_known_vulnerabilities"}),
            (scan, {"database": "bad"}),
            (scan, {"finance_vulnerabilities": 0}),
            (self.metadata, {"files": {}}),
            (self.metadata, {"wheelhouse": []}),
            (self.metadata, {"wheelhouse": [{"license": " ", "license_files": []}]}),
        ):
            with self.subTest(override=override), patch.dict(target, override):
                with self.assertRaises(ValueError):
                    approval.candidate_confirmation(self.metadata, SUM, report)
                with self.assertRaises(ValueError):
                    approval.decision(
                        self.metadata,
                        SUM,
                        record | {"observation": report},
                        candidate=True,
                    )

    def test_unchanged_evidence_does_not_reuse_approval(self):
        scan = self.metadata["review"]["security"]
        scan["python"].append({"id": "GHSA-TEST"})
        report = self.replay_summary()
        previous = approval.candidate_confirmation(self.metadata, SUM, report)
        scan["checked_at"] = (datetime.now(UTC) - timedelta(minutes=1)).isoformat()
        scan["python"].reverse()
        current = approval.candidate_confirmation(self.metadata, SUM, report)
        self.assertEqual(previous["dependency_sha256"], current["dependency_sha256"])
        self.assertNotEqual(previous["review_sha256"], current["review_sha256"])
        with self.assertRaises(ValueError):
            approval.decision(
                self.metadata, SUM, previous | {"observation": report}, candidate=True
            )
        for target, change in (
            (scan, {"database": SHA}),
            (scan, {"python": [{"id": "GHSA-NEW"}]}),
            (
                self.metadata["release"],
                {"dependency_sha256": {"finance/Cargo.lock": WHEEL}},
            ),
            (self.metadata["release"]["nautilus"], {"sha256": SUM}),
            (self.metadata["files"]["notices/NOTICE"], {"sha256": WHEEL}),
            (self.metadata["wheelhouse"][0], {"license": "Apache-2.0"}),
        ):
            with self.subTest(change=change), patch.dict(target, change):
                self.assertNotEqual(
                    approval.dependency_evidence(self.metadata),
                    current["dependency_sha256"],
                )
                with self.assertRaises(ValueError):
                    approval.decision(
                        self.metadata,
                        SUM,
                        current | {"observation": report},
                        candidate=True,
                    )

    def test_retired_48h_replay_is_ineligible_even_with_four_real_hours(self):
        report = self.replay_summary()
        report["stress"].update(
            speedup=12, simulated_seconds=172800, minutes=2880, events=172800
        )
        with self.assertRaisesRegex(ValueError, "60x"):
            approval.decision(
                self.metadata, SUM, self.decision | {"observation": report}, candidate=True
            )

    def test_candidate_requires_real_time_complete_replay_and_same_bytes(self):
        report = self.replay_summary()
        approval.observation(
            self.metadata,
            report | {"seconds": 14465, "samples": 242, "max_gap": 70},
            candidate=True,
        )
        for key, value in (
            ("completed_24h", False),
            ("completed_4h", 1),
            ("seconds", 14399.999),
            ("seconds", 14465.001),
            ("seconds", 172800),
            ("seconds", 864000),
            ("samples", 240),
            ("samples", 243),
            ("interval", 61),
            ("max_gap", 70.001),
            ("max_gap", 0),
            ("stress", None),
            ("samples_sha256", "g" * 64),
            ("fertile", "f" * 40),
            ("platform", OBSERVATION_PLATFORM | {"release": "22.04"}),
            ("archive_sha256", WHEEL),
            ("wheel_sha256", SUM),
            ("result_sha256", WHEEL),
            ("recoveries", 1),
            ("errors", 1),
            ("passed", False),
        ):
            with self.subTest(field=key, value=value), self.assertRaises(ValueError):
                approval.observation(self.metadata, report | {key: value}, candidate=True)
        stress = report["stress"]
        for key, value in (
            ("speedup", 1),
            ("speedup", 12),
            ("simulated_seconds", 863999),
            ("events", 864001),
            ("minutes", 14399),
            ("minutes", 14400.0),
            ("digest", "A" * 64),
            ("digest", "a" * 63),
            ("extra", 0),
        ):
            with self.subTest(field=key, value=value), self.assertRaises(ValueError):
                approval.observation(
                    self.metadata, report | {"stress": stress | {key: value}}, candidate=True
                )

    def test_candidate_draft_and_publication_bind_recomputed_evidence(self):
        folder = Path(self.enterContext(TemporaryDirectory()))
        security = self.metadata["review"]["security"]
        security["registry"]["nautilus"]["yanked"] = [{"name": "example", "version": "1.0"}]
        security["warnings"]["yanked"] = 1
        original = copy.deepcopy(self.metadata["review"])
        self.metadata["release"]["build_source"]["github_run_attempt"] = "1"
        timeline = observations.Observation()
        timeline.setUp()
        self.addCleanup(timeline.doCleanups)
        timeline.metadata = self.metadata
        timeline.bound = identity.fingerprint(self.metadata)
        timeline.write([timeline.sample(i) for i in range(241)])
        report = json.loads(timeline.summary.read_bytes())
        job = {"started_at": timeline.origin.isoformat(), "completed_at": timeline.end.isoformat()}
        (folder / "manifest.json").write_text(json.dumps(self.metadata))
        for name in ("install.sh", "RELEASE-NOTES.md"):
            (folder / name).write_text("test")
        (folder / "SHA256SUMS").write_text(
            "".join(
                f"{digest(folder / name)}  {name}\n"
                for name in ("manifest.json", "install.sh", "RELEASE-NOTES.md")
            )
        )
        output = folder / "step.md"
        with (
            patch.dict(
                os.environ, GITHUB_SHA=SHA, GITHUB_RUN_ID="314", GITHUB_STEP_SUMMARY=str(output)
            ),
            patch.object(publish, "context", return_value=({}, job, 31)),
        ):
            publish.draft(folder, timeline.path)
        draft = output.read_text()
        self.assertIn("4 小时真实压测", draft)
        self.assertIn("60 倍速回放 10 天的合成报价", draft)
        self.assertIn("撤回版本 1 个", draft)
        self.assertNotIn("填完空字段", draft)
        self.assertEqual(self.metadata["review"], original)
        record = json.loads(draft.split(publish.PREFIX)[1].split("~~~")[0])
        for key in ("samples_sha256", "seconds", "stress"):
            self.assertEqual(record[key], report[key])
        for key in ("license_review", "security_review", "advisories"):
            self.assertNotIn(key, record)
        self.assertEqual(record["review_sha256"], identity.fingerprint(original))
        self.assertEqual(record["dependency_sha256"], approval.dependency_evidence(self.metadata))

        def extract(number, sha, directory):
            self.assertEqual((number, sha), ("314", SHA))
            for path in (timeline.summary, timeline.log):
                (directory / path.name).write_bytes(path.read_bytes())

        with (
            patch.object(publish.flow, "git", return_value=SHA),
            patch.object(approval, "verify", return_value=self.metadata),
            patch.object(publish, "extract_observation", side_effect=extract),
        ):
            publish.inspect(folder, record, job)
            for change in (
                {"review_sha256": WHEEL},
                {"dependency_sha256": SUM},
                {"license_review": "unbound"},
                {"advisories": {}},
                {"attempt": 2},
            ):
                with self.subTest(change=change), self.assertRaises(ValueError):
                    publish.inspect(folder, record | change, job)
            for change in (
                {"samples_sha256": WHEEL},
                {"seconds": 14401},
                {"stress": report["stress"] | {"digest": WHEEL}},
            ):
                with self.subTest(change=change), self.assertRaisesRegex(
                    ValueError, "different observation"
                ):
                    publish.inspect(folder, record | change, job)
            # A correct owner decision cannot replace a missing or altered raw sample.
            lines = timeline.log.read_bytes().splitlines(keepends=True)
            timeline.log.write_bytes(b"".join(lines[:11] + lines[12:]))
            with self.assertRaises(ValueError):
                publish.inspect(folder, record, job)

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

    def test_production_evidence_requires_one_complete_attempt(self):
        run = {"id": 314, "run_attempt": 2, "head_sha": SHA}
        jobs = [
            dict(name=name, run_id=314, run_attempt=2, head_sha=SHA, conclusion="success")
            for name in ("plan", "candidate", "source-install (debian)", "source-install (ubuntu)", "Production checks")
        ]

        def validate(entries):
            approval.approved_jobs(run, {"jobs": entries, "total_count": len(entries)})

        validate(jobs)
        for index in (1, 2, 3):
            with self.assertRaises(ValueError):
                validate(jobs[:index] + jobs[index+1:])
        for changes in (
            {"run_attempt": 1}, {"run_id": 315}, {"head_sha": "b" * 40},
            {"conclusion": "cancelled"}, {"conclusion": "skipped"}, {"conclusion": "failure"},
        ):
            with self.subTest(changes=changes), self.assertRaises(ValueError):
                validate([*jobs[:3], jobs[3] | changes, jobs[-1]])
        with self.assertRaises(ValueError):
            validate([*jobs, jobs[1]])
        with self.assertRaises(ValueError):
            approval.approved_jobs(run, {"jobs": jobs, "total_count": len(jobs)+1})

    def test_production_report_matches_each_workflow_job_exactly_once(self):
        workflow = yaml.safe_load((ROOT / ".github/workflows/release-validation.yml").read_text())
        run = {"id": 314, "run_attempt": 2, "head_sha": SHA}
        entries = [
            dict(name=job.get("name", key), run_id=314, run_attempt=2, head_sha=SHA,
                 status="completed", conclusion="success")
            for key, job in workflow["jobs"].items()
        ]

        def check(jobs):
            approval.approved_jobs(run, {"jobs": jobs, "total_count": len(jobs)})

        check(entries[::-1])
        for index, entry in enumerate(entries):
            others = entries[:index] + entries[index + 1:]
            for case, jobs in {
                "missing": others,
                "duplicate": entries + [entry],
                "replaced": others + [others[0]],
                "renamed": others + [entry | {"name": "renamed"}],
                "extra": entries + [entry | {"name": "extra"}],
                "timed_out": others + [entry | {"conclusion": "timed_out"}],
                "in_progress": others + [entry | {"status": "in_progress"}],
            }.items():
                with self.subTest(job=entry["name"], case=case), self.assertRaises(ValueError):
                    check(jobs)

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
            if module is approval:
                with self.assertRaises(ValueError):
                    check(run | {"event": "schedule"})
                with self.assertRaises(ValueError):
                    check(run | {"path": ".github/workflows/integration.yml"})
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

    def test_workspace_imports_require_the_same_local_research_components(self):
        release = self.base / "release"
        checkout = self.base / "checkout"
        package = Path("finance/python/fertile_finance/runtime/unified")
        deployed = release / "fertile/deploy/services.yaml"
        deployed.parent.mkdir(parents=True)
        deployed.write_bytes((ROOT / "deploy/services.yaml").read_bytes())
        files = [
            *identity.RESEARCH_TOOLS.values(),
            *(
                f"finance/python/fertile_finance/{name}"
                for name in identity.RESEARCH_MODULES + identity.LAB_VIEW_MODULES
            ),
        ]
        for name in files:
            for target in (release / name, checkout / name.removeprefix("fertile/")):
                target.parent.mkdir(parents=True, exist_ok=True)
                target.write_text("fixture")
        (release / identity.RESEARCH_TOOLS["macro"]).chmod(0o755)

        def workspace(text):
            for folder in (release, checkout):
                (folder / package / "workspace.py").write_text(text)

        def valid():
            identity.verify_research_tools(release)
            identity.verify_research_tools(release, checkout=checkout)

        def missing(module):
            for source in (None, checkout):
                with self.assertRaisesRegex(ValueError, f"missing research component: .*/{module}.py"):
                    identity.verify_research_tools(release, checkout=source)

        legacy = (
            '"""Examples: from . import declarations"""\n'
            "# from .validation import overlap\n"
            "raise RuntimeError('never load a candidate')\n"
        )
        workspace(legacy)
        valid()
        direct = "from . import (bindings,\n declarations as records,)\n"
        lazy = "def inspect():\n    from .validation import fold_capacity as capacity\n"
        for module, snippet in (("declarations", direct), ("validation", lazy)):
            with self.subTest(module=module):
                workspace(legacy + snippet)
                path = release / package / (module + ".py")
                saved = checkout / package / path.name
                saved.write_text("fixture")
                missing(module)
                path.touch()
                missing(module)
                path.unlink()
                path.symlink_to(saved)
                missing(module)
                path.unlink()
                path.write_text("stale")
                with self.assertRaisesRegex(ValueError, "research component mismatch"):
                    identity.verify_research_tools(release, checkout=checkout)
                path.write_bytes(saved.read_bytes())
                valid()
                path.unlink()
        workspace(legacy + direct + lazy)
        for module in ("declarations", "validation"):
            (release / package / (module + ".py")).write_text("fixture")
        valid()
        workspace("from . import (")
        with self.assertRaisesRegex(ValueError, "invalid research component: .*workspace.py"):
            identity.verify_research_tools(release)

    def test_option_reader_follows_workspace_data_and_evidence_imports(self):
        package = self.base / "runtime"
        unified = package / "unified"
        unified.mkdir(parents=True)
        old = (
            "# from . import option_observations\n"
            "from ..elsewhere import option_observations\n"
            "raise RuntimeError('never import a candidate')\n"
        )
        entries = [unified / name for name in ("workspace.py", "data.py", "evidence.py")]
        for entry in entries:
            entry.write_text(old)
        self.assertEqual(identity._workspace_dependencies(package), ())
        reader = "runtime/unified/option_observations.py"
        for entry, statement in zip(entries, (
            "from . import option_observations",
            "from . import (bindings,\n option_observations as options,)",
            "def audit():\n    from .option_observations import read as observe",
        )):
            with self.subTest(entry=entry.name):
                entry.write_text(old + statement)
                self.assertEqual(identity._workspace_dependencies(package), (reader,))
                entry.write_text("from . import (")
                with self.assertRaisesRegex(ValueError, "invalid research component: .*" + entry.name):
                    identity._workspace_dependencies(package)
                entry.write_text(old)
        for entry in entries:
            entry.write_text("from . import option_observations")
        self.assertEqual(identity._workspace_dependencies(package), (reader,))

    def test_research_tools_are_complete_executable_and_same_revision(self):
        release = self.base / "release"
        checkout = self.base / "checkout"
        declared = "fertile/deploy/services.yaml"
        contents = (ROOT / declared.removeprefix("fertile/")).read_bytes()
        (release / declared).parent.mkdir(parents=True)
        (release / declared).write_bytes(contents)
        paths = [
            *identity.RESEARCH_TOOLS.values(),
            *(f"finance/python/fertile_finance/{module}" for module in identity.RESEARCH_MODULES),
        ]
        for name in paths:
            for target in (release / name, checkout / name.removeprefix("fertile/")):
                target.parent.mkdir(parents=True, exist_ok=True)
                target.write_text("fixture")
        macro = release / "finance/scripts/finance-macro"
        with self.assertRaisesRegex(ValueError, "not executable"):
            identity.verify_research_tools(release)
        macro.chmod(0o755)
        identity.verify_research_tools(release, checkout=checkout)
        for name in paths:
            path = release / name
            with self.subTest(component=name):
                path.write_text("different")
                with self.assertRaisesRegex(ValueError, "component mismatch"):
                    identity.verify_research_tools(release, checkout=checkout)
                path.unlink()
                with self.assertRaisesRegex(ValueError, "missing research component"):
                    identity.verify_research_tools(release)
                path.write_text("fixture")
                if path == macro:
                    macro.chmod(0o755)
        # A new reader cannot silently fall back to an earlier deployment
        # when a complete set of optional files was lost during packaging.
        package = Path("finance/python/fertile_finance")
        ledger = release / package / "runtime/unified/ledger.py"
        ledger.parent.mkdir(parents=True, exist_ok=True)
        ledger.write_text("reading_projection")
        with self.assertRaisesRegex(ValueError, "missing research component"):
            identity.verify_research_tools(release)
        ledger.unlink()
        for entry, marker, extras in (
            ("runtime/strategy_lab.py", "study-curve", identity.LAB_VIEW_MODULES),
            ("runtime/research/colab_dispatcher.py", "dispatch_views", identity.RESEARCH_VIEW_MODULES),
            ("runtime/research/task_storage.py", "market_policy", identity.CONTRACT_MODULES),
            # The fixtures above pass without these imports or their targets.
            # Enable each separately, including both lazy Workspace imports.
            (
                "runtime/research/exchange.py",
                "from .publish import authorize",
                ("runtime/research/publish.py",),
            ),
            (
                "runtime/strategy_library.py",
                "from ..core.atomic_file import rename_new",
                ("core/atomic_file.py",),
            ),
            (
                "runtime/unified/workspace.py",
                "from .panel import compare",
                ("runtime/unified/panel.py",),
            ),
            (
                "runtime/unified/workspace.py",
                "from .data_requests import DataRequests",
                ("runtime/unified/data_requests.py",),
            ),
            (
                "runtime/unified/workspace.py",
                "from .mirror import mirror",
                ("runtime/unified/mirror.py",),
            ),
            (
                "runtime/unified/evidence.py",
                "def inspect():\n    from . import option_observations as options",
                ("runtime/unified/option_observations.py",),
            ),
            (
                "runtime/unified/option_observations.py",
                "from ...data_layer.option_history.products import PRODUCTS",
                ("data_layer/option_history/products.py",),
            ),
            (
                "runtime/unified/data.py",
                "from ...data_layer.history_partitions import sessions",
                ("data_layer/history_partitions.py",),
            ),
            (
                "runtime/unified/data_requests.py",
                "from ...data_layer.market_requirements import requirements\n"
                "from ..research.data_request import DataPlan\n"
                "from ..research.data_only import check_receipt\n"
                "from ..research.market_quality import check_bar",
                (
                    "data_layer/market_requirements.py",
                    "runtime/research/data_request.py",
                    "runtime/research/data_only.py",
                    "runtime/research/market_quality.py",
                ),
            ),
            (
                "runtime/unified/data_requests.py",
                "from ...data_layer.market_requirements import requirements\n"
                "from ..research.data_request import MarketRequest\n"
                "from ..research.market_requests import check_receipt",
                (
                    "runtime/research/market_requests.py",
                    "data_layer/option_history/market.py",
                    "data_layer/option_history/daily_evidence.py",
                    "data_layer/option_history/demands.py",
                    "data_layer/reference_demand.py",
                ),
            ),
            (
                "runtime/research/data_only.py",
                "from .market_inputs import MarketPreparer",
                ("runtime/research/market_inputs.py",),
            ),
            (
                "data_layer/market_requirements.py",
                "from .research_bars import Sources\nfrom . import source_plan as plan\n"
                "from .task_demands import Blocked\nfrom ..core.market_protocol import Kind\n"
                "from . import *\nif False:\n    from .unused import optional\n"
                "raise AssertionError('inspection must not run this module')",
                (
                    "data_layer/research_bars.py",
                    "data_layer/source_plan.py",
                    "data_layer/task_demands.py",
                    "core/market_protocol.py",
                ),
            ),
            (
                "data_layer/research_bars.py",
                "from .history_archive import History\nfrom . import ingest_continuity as feed\n"
                "from .ingest_index import Index\nfrom .ingest_minutes import ledger\n"
                "from .market_requirements import shared",
                (
                    "data_layer/history_archive.py",
                    "data_layer/ingest_continuity.py",
                    "data_layer/ingest_index.py",
                    "data_layer/ingest_minutes.py",
                ),
            ),
            (
                "data_layer/task_demands.py",
                "from .option_history import bars",
                ("data_layer/option_history/bars.py",),
            ),
            (
                "data_layer/option_history/bars.py",
                "from ..history_archive import History\nfrom .rows import count",
                ("data_layer/option_history/rows.py",),
            ),
            (
                "runtime/unified/feedback.py",
                "from ..research.market_reasons import REASONS",
                ("runtime/research/market_reasons.py",),
            ),
            (
                "runtime/research/colab_bootstrap.py",
                "colab_session_worker.py",
                ("runtime/research/colab_session_worker.py",),
            ),
            (
                "runtime/research/colab_dispatcher.py",
                "shard_compute",
                ("runtime/research/shard_compute.py", "runtime/research/shard_worker.py"),
            ),
            (
                "runtime/research/colab_dispatcher.py",
                "execution_trace",
                ("runtime/research/execution_trace.py", "runtime/research/events.py"),
            ),
            (
                "runtime/research/events.py",
                "from .journal import _check_results",
                ("runtime/research/journal.py",),
            ),
            (
                "runtime/research/journal.py",
                "from .machine import Machine",
                ("runtime/research/machine.py",),
            ),
            ("runtime/research/colab_dispatcher.py", "neural_shard", identity.NEURAL_SHARD_MODULES),
            ("runtime/unified/__main__.py", "simulate-neural", identity.NEURAL_SIM_MODULES),
            ("runtime/research/neural_shard.py", "market_identity", identity.MARKET_IDENTITY_MODULES),
        ):
            for target in (release, checkout):
                (target / package / entry).write_text(marker)
            with self.assertRaisesRegex(ValueError, "missing research component"):
                identity.verify_research_tools(release)
            for name in extras:
                if name != entry:
                    for target in (release, checkout):
                        path = target / package / name
                        path.parent.mkdir(parents=True, exist_ok=True)
                        path.write_text("fixture")
            identity.verify_research_tools(release, checkout=checkout)
            for name in extras:
                if name == entry:
                    continue
                with self.subTest(component=name):
                    path = release / package / name
                    path.write_text("mismatched")
                    with self.assertRaisesRegex(ValueError, "component mismatch"):
                        identity.verify_research_tools(release, checkout=checkout)
                    path.unlink()
                    with self.assertRaisesRegex(ValueError, "missing research component"):
                        identity.verify_research_tools(release)
                    path.write_text("fixture")
        # The policy and task reader might both be gone. The account worker
        # still needs that same policy to reserve cash on its first order.
        (release / package / "runtime/subaccount_coordinator.py").write_text("market_policy")
        for name in ("core/market_policy.py", "core/market_policy.json", "runtime/research/task_storage.py"):
            (release / package / name).unlink()
        with self.assertRaisesRegex(ValueError, "missing research component: .*market_policy.json"):
            identity.verify_research_tools(release)
        (release / declared).write_text('{"research_tools": {}}')
        with self.assertRaisesRegex(ValueError, "inventory"):
            identity.verify_research_tools(release)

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
            self.assertEqual(
                row, {"bytes": asset.stat().st_size, "sha256": digest(asset)}
            )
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
            ("RW 0", "RWE 0"),
            ("2.36", "2.37"),
            ("ELF64", "ELF32"),
            ("X86-64", "AArch64"),
            ("BIND_NOW", ""),
            ("GNU_RELRO", ""),
            ("lib64", "opt"),
            ("BIND_NOW", "BIND_NOW\n(RUNPATH) [/build]"),
            ("BIND_NOW", "BIND_NOW\n(NEEDED) Shared library: [liblocal.so]"),
        ]:
            with (
                self.subTest(new=new),
                patch.object(
                    candidate.subprocess,
                    "check_output",
                    return_value=listing.replace(old, new),
                ),
                self.assertRaisesRegex(ValueError, "incompatible service ELF"),
            ):
                candidate.service_linkage(binary)

    def test_path_marker_split_across_blocks(self):
        stream = BytesIO(b"x" * (1024**2 - 3) + b"/home/runner/checkout/src")
        with self.assertRaisesRegex(ValueError, "build path"):
            candidate.inspect_stream(stream, "binary")

    def test_interrupted_action_download_restarts_without_appending_or_logging_urls(
        self,
    ):
        path = self.base / "download"
        writes = [b"a longer partial body", b"valid"]

        def interrupted(command, *, stdout, stderr, timeout):
            stdout.write(writes.pop(0))
            return wheels.subprocess.CompletedProcess(
                command, int(bool(writes)), stderr=b"private"
            )

        with (
            patch.object(wheels.time, "sleep"),
            patch.object(wheels.subprocess, "run", side_effect=interrupted),
        ):
            wheels.archive_file("artifacts/23/zip", path)
        self.assertEqual(path.read_bytes(), b"valid")
        with (
            patch.object(wheels.time, "sleep"),
            patch.object(
                wheels.subprocess,
                "run",
                side_effect=wheels.subprocess.TimeoutExpired(
                    ["gh"], 900, stderr=b"temporary-signed-url"
                ),
            ) as fetch,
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


class LibraryNotices(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(TemporaryDirectory()))
        self.finance = self.root / "finance"
        self.finance.mkdir()
        self.cargo = self.root / "cargo"
        self.enterContext(patch.object(notices, "REPO", self.root))
        self.enterContext(patch.dict(os.environ, CARGO_HOME=str(self.cargo)))
        self.url = f"https://github.com/viramoon/rust-ibapi.git?rev={SHA}"
        self.source = f"git+{self.url}#{SHA}"
        self.checkout = self.cargo / "git/checkouts/ibapi/selected"
        self.checkout.mkdir(parents=True)
        self.license = self.checkout / "LICENSE"
        self.license.write_text("Synthetic MIT license")
        self.package = {
            "name": "ibapi",
            "version": "3.2.0",
            "license": "MIT",
            "manifest_path": str(self.checkout / "Cargo.toml"),
            "source": self.source,
        }

    def inventory(self, location=None, *, include_registry=False):
        def cargo(cwd, tool, action, *args):
            self.assertEqual(tool, "cargo")
            self.assertIn("--locked", args)
            if action == "metadata":
                self.assertEqual(cwd, self.finance)
                self.assertIn("--offline", args)
                return json.dumps({"packages": [self.package]})
            self.assertEqual(action, "tree")
            if cwd == self.root / notices.UPSTREAM and include_registry:
                return "ibapi v3.2.0 MIT\n"
            if cwd != self.finance:
                return ""
            return f"ibapi v3.2.0 ({location or self.url + '#' + SHA[:8]}) MIT\n"

        with patch.object(notices, "command", side_effect=cargo):
            return notices.rust(self.root / "notices", {"compiler": {"cargo": "cargo build --lib"}})

    def test_ibapi_license_follows_metadata_not_registry_or_another_checkout(self):
        for stale in ("registry/src/index.crates.io-test/ibapi-3.2.0", "git/checkouts/ibapi/stale"):
            directory = self.cargo / stale
            directory.mkdir(parents=True)
            (directory / "LICENSE").write_text("stale")
        with patch.object(notices, "IBAPI_LICENSE", digest(self.license)):
            row, registry = self.inventory(include_registry=True)
        self.assertEqual(row["source"], self.source)
        self.assertEqual(row["used_by"], ["finance"])
        self.assertEqual(row["license"], "MIT")
        self.assertEqual(row["files"], ["LICENSE"])
        copied = self.root / "notices" / row["notice_path"] / "LICENSE"
        self.assertEqual(copied.read_bytes(), self.license.read_bytes())
        self.assertEqual(
            registry["source"], "registry+https://github.com/rust-lang/crates.io-index"
        )
        self.assertEqual(registry["used_by"], [notices.UPSTREAM])
        self.assertEqual(registry["notice_path"], "cargo/ibapi-3.2.0")
        registry_copy = self.root / "notices" / registry["notice_path"] / "LICENSE"
        self.assertEqual(registry_copy.read_text(), "stale")

    def test_ibapi_rejects_mismatched_pin_unapproved_source_and_changed_license(self):
        for source in (self.source[:-1] + "b", self.source.replace("viramoon", "unknown")):
            self.package["source"] = source
            with self.subTest(source=source), self.assertRaisesRegex(ValueError, "ibapi source"):
                self.inventory()
        self.package["source"] = self.source
        with self.assertRaisesRegex(ValueError, "ibapi license"):
            self.inventory()

    def test_legacy_finance_path_dependency(self):
        vendored = self.finance / "third_party/ibapi"
        vendored.parent.mkdir()
        self.checkout.rename(vendored)
        self.package.update(source=None, manifest_path=str(vendored / "Cargo.toml"))
        with patch.object(notices, "IBAPI_LICENSE", digest(vendored / "LICENSE")):
            (row,) = self.inventory(vendored)
        self.assertEqual(row["source"], "finance/third_party/ibapi")

    def test_nautilus_notice_identifies_the_pinned_submodule_repository(self):
        for owner in ("nautechsystems", "viramoon", "unknown"):
            url = f"https://github.com/{owner}/nautilus_trader"
            (self.finance / ".gitmodules").write_text(
                f'[submodule "vendor/nautilus_trader"]\nurl = {url}.git\n'
            )
            if owner == "unknown":
                with self.assertRaisesRegex(ValueError, "Nautilus"):
                    notices.nautilus_source(SHA)
            else:
                self.assertEqual(notices.nautilus_source(SHA), f"{url}/tree/{SHA}")

    def test_library_archive_includes_finance_source_configuration(self):
        with patch.object(notices, "command", side_effect=[SHA, "", ""]):
            paths = dict(notices.source_files({"nautilus_commit": SHA}, self.root / "notices"))
        self.assertEqual(paths["finance/.gitmodules"], self.finance / ".gitmodules")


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
            "uv.lock",
            "patches/index.json",
            "toolchain.env",
            "vendor/upstream",
            "scripts/build.sh",
            ".github/workflows/nautilus-wheel.yml",
            "tests/golden.json",
            "crates/finance-ib/Cargo.toml",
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
            [
                "git",
                "-C",
                self.repo,
                "-c",
                "user.name=Test",
                "-c",
                "user.email=test@example.invalid",
                *args,
            ],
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
        for diff in (
            {"changed": []},
            {"unchanged_tree_sha256": SUM},
            {"producer": self.second},
        ):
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
            with (
                self.subTest(name=name),
                self.assertRaisesRegex(ValueError, "new Wheel"),
            ):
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


class RuntimeLayout(unittest.TestCase):
    def test_comparison_has_its_own_replay_parent_before_first_start(self):
        with TemporaryDirectory() as tmp:
            toolchain = Path(tmp) / "candidate"
            compare = Path(tmp) / "comparison"
            toolchain.mkdir()
            compare.mkdir()

            def prepare():
                subprocess.run(
                    [
                        "bash",
                        "-euc",
                        'source scripts/runtime-root.sh; fertile_prepare_runtime_dirs "$1"',
                        "layout",
                        compare,
                    ],
                    cwd=ROOT,
                    env={**os.environ, "FERTILE_ROOT": str(toolchain)},
                    check=True,
                )

            prepare()
            for name in ("logs", "run", "data"):
                self.assertTrue((compare / name).is_dir())
                self.assertFalse((toolchain / name).exists())
            replay = compare / "data/replay"
            self.assertFalse(replay.exists())
            replay.mkdir()
            (replay / "fixture").write_text("retained")
            prepare()
            self.assertEqual((replay / "fixture").read_text(), "retained")


class Readiness(unittest.TestCase):
    def test_managed_status_is_read_by_service_user_and_still_validated(self):
        with TemporaryDirectory() as tmp, patch.object(trx.host, "ROOT", Path(tmp)):
            (Path(tmp) / "secrets").mkdir()
            (Path(tmp) / "secrets/production.enabled").write_bytes(b"production-v1\n")
            service = dict(pid=42, state="RUNNING", release=str(trx.release(SHA)), live=200, ready=200)
            info = dict(systemd="active", services={name: service for name in trx.CORE})
            state = dict(
                web=dict(version="1.0.2", commit=SHA),
                database=dict(ok=True),
                finance=dict(ok=True, circuit="closed"),
                market=dict(source="replay", instrument_count=1, fresh=True, state="ready"),
            )
            with (
                patch.object(trx, "status", return_value=info),
                patch.object(trx.os, "geteuid", return_value=1000),
                patch.object(trx.host, "helper", return_value=json.dumps(state)) as helper,
                patch.object(trx, "build_opener") as anonymous,
            ):
                self.assertEqual(trx.probe(SHA, "1.0.2", SHA), info)
                helper.assert_called_once_with("web-status", "8090", capture=True, timeout=15)
                state["market"]["fresh"] = False
                helper.return_value = json.dumps(state)
                with self.assertRaises(ValueError):
                    trx.probe(SHA, "1.0.2", SHA)
                anonymous.assert_not_called()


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


class UbuntuBuild(unittest.TestCase):
    def setUp(self):
        self.target = dict(identity.DEBIAN_ABI, arch="x86_64", os="Linux", abi="cp312")
        self.producer = {
            "target": self.target,
            "toolchain": {"ld": "debian", "native_packages": ["debian"], "rust": "same"},
            "mode": "release",
            "sha256": {"uv.lock": SUM},
            "high_precision": True,
        }
        self.consumer = {
            **self.producer,
            "target": self.target | identity.UBUNTU_BUILDER,
            "toolchain": {"ld": "ubuntu", "native_packages": ["ubuntu"], "rust": "same"},
        }

    def test_native_wheel_inputs_stay_bound_across_distributions(self):
        original = copy.deepcopy(self.producer)
        wheels.match_consumer(self.producer, self.consumer)
        self.assertEqual(self.producer, original)
        for field, value in (
            ("mode", "ci-pr"),
            ("high_precision", False),
            ("sha256", {"uv.lock": WHEEL}),
            ("target", self.consumer["target"] | {"abi": "cp311"}),
            ("target", self.consumer["target"] | {"release": "22.04"}),
            ("toolchain", self.consumer["toolchain"] | {"rust": "different"}),
        ):
            with self.subTest(field=field), self.assertRaises(ValueError):
                wheels.match_consumer(self.producer, self.consumer | {field: value})
        with self.assertRaises(ValueError):
            wheels.match_consumer(self.consumer, self.consumer)

    def test_consumer_verifies_exact_pin_and_never_regenerates_the_producer_key(self):
        with TemporaryDirectory() as folder:
            checkout = Path(folder)
            proof = {"inputs": self.producer, "sha256": WHEEL}
            receipt = checkout / "build.json"
            receipt.write_text(json.dumps(proof))
            expected = digest(receipt)
            selected = {"manifest_sha256": expected, "build_id": SUM, "sha256": WHEEL}
            pin = {"finance": SHA, "wheels": {"release": selected}}
            env = {"BUILD_MODE": "release", "FINANCE_WHEEL_MANIFEST_SHA256": expected}
            with (
                patch.dict(os.environ, env),
                patch.object(wheels.subprocess, "check_output", return_value=SHA),
                patch.object(wheels.importlib, "import_module") as load,
                patch.object(sys, "path", list(sys.path)),
            ):
                module = load.return_value
                module.inputs.return_value = self.consumer
                wheels.consume(checkout, pin)
                module.verify.assert_called_once_with(checkout, SUM, self.producer, expected)
                receipt.write_text(json.dumps(proof | {"sha256": SUM}))
                with self.assertRaisesRegex(ValueError, "unapproved"):
                    wheels.consume(checkout, pin)
                self.assertEqual(module.verify.call_count, 1)

    def test_ubuntu_build_records_its_own_toolchain_and_target_abi(self):
        def packages(ver):
            return [f"{name}:amd64\t{ver}-1" for name in identity.NATIVE_PACKAGES]

        builder = dict(
            identity.UBUNTU_BUILDER,
            arch="x86_64",
            gcc="12.4.0",
            ld="GNU ld",
            native_packages=packages("2.39"),
            sysroot_packages=packages("2.36"),
        )
        identity.verify_builder(builder, self.target)
        for change in (
            {"distribution": "debian"},
            {"release": "22.04"},
            {"arch": "aarch64"},
            {"native_packages": packages("2.36")},
            {"sysroot_packages": packages("2.39")},
            {"sysroot_packages": packages("2.36")[:-1]},
        ):
            with self.subTest(change=change), self.assertRaises(ValueError):
                identity.verify_builder(builder | change, self.target)
        with self.assertRaises(ValueError):
            identity.verify_builder(builder, self.target | {"libc": "glibc 2.39"})

    def test_postgres_and_offline_dependencies_respect_runtime_floor(self):
        for name in ("any", "manylinux2014_x86_64", "manylinux_2_36_x86_64"):
            self.assertTrue(compatible_platform(name))
        for name in ("linux_x86_64", "manylinux_2_37_x86_64", "manylinux_2_28_aarch64"):
            self.assertFalse(compatible_platform(name))
        listing = (
            "Class: ELF64\nMachine: Advanced Micro Devices X86-64\n"
            "Name: GLIBC_2.36\n(RUNPATH) [$ORIGIN/../lib]"
        )
        path = Path("psql")
        with patch.object(candidate.subprocess, "check_output", return_value=listing) as output:
            candidate.postgres_linkage(path)
            for marker in ("Name: GLIBC_2.38", "GLIBC_PRIVATE", "(RUNPATH) [/build]"):
                output.return_value = listing + "\n" + marker
                with self.subTest(marker=marker), self.assertRaises(ValueError):
                    candidate.postgres_linkage(path)

    def test_builder_is_ubuntu_and_both_guests_must_install_its_bytes(self):
        workflow = yaml.safe_load((ROOT / ".github/workflows/release-validation.yml").read_text())
        steps = workflow["jobs"]["candidate"]["steps"]
        commands = "\n".join(step.get("run", "") for step in steps)
        self.assertIn("docker build -t fertile-release-builder - < tests/production-host-builder.Dockerfile", commands)
        self.assertEqual(commands.count("bash scripts/validate-candidate.sh"), 1)
        self.assertIn("for host in ubuntu debian; do", commands)
        self.assertIn('bash tests/production-host.sh "$host" offline', commands)
        spec = (ROOT / "tests/production-host-builder.Dockerfile").read_text()
        base = [line.split()[1] for line in spec.splitlines() if line.startswith("FROM ")]
        self.assertRegex(base[-1], r"^ubuntu:24\.04@sha256:[a-f0-9]{64}$")
        self.assertIn("ubuntu) base=" + base[-1], (ROOT / "tests/production-host.sh").read_text())


class Workflow(unittest.TestCase):
    def test_full_audit_is_fresh_read_only_and_outside_the_builder(self):
        workflow = (ROOT / ".github/workflows/release-validation.yml").read_text()
        validation = yaml.safe_load(workflow)
        job = validation["jobs"]["candidate"]
        steps = job["steps"]
        self.assertNotIn("env", validation)
        self.assertNotIn("env", job)
        self.assertEqual(workflow.count("${{ github.token }}"), 2)
        auth = [step for step in steps if "GH_TOKEN" in step.get("env", {})]
        scan, wheels = auth
        self.assertEqual(scan["env"], {"GH_TOKEN": "${{ github.token }}"})
        self.assertEqual(
            scan["run"],
            'BASH_ENV="$GITHUB_WORKSPACE/tests/candidate-audit-env.sh" '
            'exec bash finance/scripts/nautilus-audit.sh "$RUNNER_TEMP/nautilus-audit"',
        )
        self.assertIn("approved_wheels.py fetch", wheels["run"])
        setup, bind = (
            next(s for s in steps if s.get("id") == key) for key in ("audit_setup", "audit")
        )
        checks = next(s for s in steps if "check-submodules.sh" in s.get("run", ""))
        build = next(s for s in steps if "docker run" in s.get("run", ""))
        order = [steps.index(s) for s in (checks, setup, scan, bind, wheels, build)]
        self.assertEqual(order, sorted(order))
        for text in (
            "tests/candidate_audit_test.py",
            "tests/candidate-audit-tools.sh",
            "tests/candidate_audit.py tools",
            'mkdir -m 700 "$RUNNER_TEMP/nautilus-audit"',
        ):
            self.assertIn(text, setup["run"])
        self.assertEqual(
            bind["env"], {"AUDIT_STARTED": "${{ steps.audit_setup.outputs.started }}"}
        )
        self.assertIn('tests/candidate_audit.py bind "$RUNNER_TEMP/nautilus-audit"', bind["run"])
        self.assertEqual(build["env"], {"AUDIT_DIGEST": "${{ steps.audit.outputs.digest }}"})
        self.assertIn('-v "$RUNNER_TEMP/nautilus-audit:/audit:ro" -e AUDIT_DIGEST', build["run"])
        self.assertNotIn("TOKEN", build["run"])
        builder = (ROOT / "scripts/validate-candidate.sh").read_text()
        self.assertEqual(builder.count("tests/candidate_audit.py verify /audit"), 2)
        self.assertIn("--audit /audit --output /output/candidate", builder)
        self.assertNotIn("nautilus-audit.sh", builder)

    def test_lightweight_review_cannot_replace_the_complete_artifact(self):
        work = ROOT / ".github/workflows"
        validation = yaml.safe_load((work / "release-validation.yml").read_text())
        publish = yaml.safe_load((work / "release.yml").read_text())
        steps = validation["jobs"]["candidate"]["steps"]
        uploads = [
            step["with"]
            for step in steps
            if step.get("uses", "").startswith("actions/upload-artifact@")
        ]
        full, review = uploads
        self.assertEqual(full["name"], "fertile-candidate")
        self.assertEqual(review["name"], "fertile-candidate-review")
        self.assertEqual(
            review["path"].splitlines(),
            [
                full["path"] + key
                for key in ("manifest.json", "SHA256SUMS", "RELEASE-NOTES.md")
            ],
        )
        for job in ("authorization", "promote"):
            inputs = [
                step["with"]
                for step in publish["jobs"][job]["steps"]
                if step.get("uses", "").startswith("actions/download-artifact@")
            ]
            self.assertEqual([item["name"] for item in inputs], [full["name"]])
            self.assertEqual(inputs[0]["run-id"], "${{ inputs.validation_run }}")

    def test_version_push_requires_validation_and_only_dispatch_can_publish(
        self,
    ):
        workflows = ROOT / ".github/workflows"
        validation = yaml.safe_load((workflows / "release-validation.yml").read_text())
        self.assertEqual(validation[True]["push"]["branches"], ["main"])
        self.assertEqual(validation[True]["push"]["paths"], ["VERSION", "RELEASES.md"])
        self.assertEqual(set(validation[True]), {"workflow_call", "push", "workflow_dispatch"})
        ci = yaml.safe_load((workflows / "integration.yml").read_text())
        self.assertNotIn("paths", ci[True]["pull_request"])
        call = ci["jobs"]["production"]
        self.assertEqual(call["uses"], "./.github/workflows/release-validation.yml")
        self.assertEqual(call["if"], "contains(fromJSON(needs.plan.outputs.checks), 'production')")
        self.assertEqual(validation["jobs"]["summary"]["if"], "always()")
        self.assertEqual(validation["jobs"]["summary"]["needs"], ["plan", "candidate", "debian", "ubuntu"])
        for name in ("candidate", "debian", "ubuntu"):
            job = validation["jobs"][name]
            self.assertEqual(job["needs"], "plan")
            self.assertEqual(job["if"], f"contains(fromJSON(needs.plan.outputs.checks), '{name}')")
            if name != "candidate":
                self.assertEqual(job["name"], f"source-install ({name})")
                self.assertEqual(job["env"]["HOST"], name)
                self.assertIn('tests/production-host.sh "$HOST" source', job["steps"][-1]["run"])
        self.assertEqual(
            validation["permissions"], {"actions": "read", "contents": "read"}
        )
        for job in validation["jobs"].values():
            self.assertFalse(job.get("continue-on-error"))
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

    def test_drive_format_migration_release_gate_blocks_missing_evidence(self):
        import drive_migration

        spec = drive_migration.build_release_drive_format_spec(ROOT)
        self.assertTrue(drive_migration.validate_release_gate(spec, repo_root=ROOT)["passed"])
        for mutate in (
            lambda s: s.update(predecessors=[]),
            lambda s: s["predecessors"][0].update(artifact_sha256="bad"),
            lambda s: s.update(adjacent_steps=[]),
            lambda s: s["verification"].update(fresh_host_phased_restore_drill=False),
        ):
            broken = copy.deepcopy(spec)
            mutate(broken)
            with self.assertRaises(drive_migration.MigrationError):
                drive_migration.validate_release_gate(broken, repo_root=ROOT)

    def test_drive_drill_is_identical_in_source_and_deployed_tree(self):
        import drive_migration as dm

        source = dm.build_release_drive_format_spec(ROOT)
        with TemporaryDirectory() as directory:
            release = Path(directory)
            app = release / "fertile"
            # The deployment archive contains no tests/ or source checkout.
            for rel in (
                "VERSION",
                "scripts/drive_migration.py",
                "scripts/host_migration.py",
                "deploy/drive_format_migration_drill.py",
            ):
                target = app / rel
                target.parent.mkdir(parents=True, exist_ok=True)
                target.write_bytes((ROOT / rel).read_bytes())
            packaged = identity.drive_format_spec(release)
            self.assertEqual(packaged, source)
            self.assertTrue(dm.validate_release_gate(packaged, repo_root=app)["passed"])
            self.assertTrue(dm.validate_release_gate(packaged, repo_root=ROOT)["passed"])

            for field, value in (
                ("ci_suite", "VERSION"),
                ("ci_suite_sha256", "0" * 64),
                ("ci_suite_present", False),
            ):
                broken = copy.deepcopy(packaged)
                broken["verification"][field] = value
                with self.subTest(field=field), self.assertRaises(dm.MigrationError):
                    dm.validate_release_gate(broken, repo_root=app)

            drill = app / "deploy/drive_format_migration_drill.py"
            drill.write_bytes(drill.read_bytes() + b"\n")
            with self.assertRaises(dm.MigrationError):
                dm.validate_release_gate(packaged, repo_root=app)
            with self.assertRaises(dm.MigrationError):
                dm.validate_release_gate(identity.drive_format_spec(release), repo_root=ROOT)
            drill.write_bytes(b"")
            with self.assertRaises(dm.MigrationError):
                dm.validate_release_gate(identity.drive_format_spec(release), repo_root=app)
            drill.unlink()
            with self.assertRaises(dm.MigrationError):
                dm.validate_release_gate(identity.drive_format_spec(release), repo_root=app)
            drill.symlink_to(ROOT / "deploy/drive_format_migration_drill.py")
            with self.assertRaises(dm.MigrationError):
                dm.validate_release_gate(packaged, repo_root=app)


if __name__ == "__main__":
    unittest.main()
