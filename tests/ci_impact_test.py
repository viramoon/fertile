"""Replay real tree comparisons in disposable repositories with no network or submodules."""

from contextlib import chdir, redirect_stdout
from io import StringIO
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

import yaml

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "scripts"))
import ci_impact as ci
from release_control import CONTROL


def workflow(name):
    return yaml.load((ROOT / f".github/workflows/{name}.yml").read_bytes(), Loader=yaml.BaseLoader)


def git(*args):
    return ci.git(*args).decode().strip()


class Routing(unittest.TestCase):
    def setUp(self):
        self.enterContext(chdir(self.enterContext(tempfile.TemporaryDirectory())))
        git("init", "-q", "-b", "main")
        git("config", "user.email", "test@example.invalid")
        git("config", "user.name", "Fixture")
        git("config", "commit.gpgSign", "false")
        seed = self.commit()
        for module in ("finance", "web", "frontend"):
            git("update-index", "--add", "--cacheinfo", f"160000,{seed},{module}")
        for path in ("scripts/production_status.py", "scripts/contract-diff.sh", "AGENTS.md"):
            self.write(path)
        self.write("VERSION", "1.0.1\n")
        self.write("RELEASES.md", "Notes\n## v1.0.1\nprior\n")
        self.base = self.commit(seed)
        git("update-ref", "HEAD", self.base)

    def write(self, name, value="sample"):
        path = Path(name)
        path.parent.mkdir(exist_ok=True, parents=True)
        path.write_text(value)
        git("add", "--", name)

    def commit(self, *parents):
        args = [arg for sha in parents for arg in ("-p", sha)]
        return git("commit-tree", git("write-tree"), "-m", "fixture", *args)

    def event(self, branch="issue-184-ci"):
        head = self.commit(self.base)
        sha = self.commit(self.base, head)
        git("update-ref", "HEAD", sha)
        repo = {"full_name": "viramoon/fertile"}
        return {
            "action": "synchronize",
            "pull_request": {
                "base": {"ref": "main", "repo": repo, "sha": self.base},
                "head": {"ref": branch, "repo": repo, "sha": head},
            },
        }, sha

    def test_docs_and_skill_metadata_only(self):
        for path in ("AGENTS.md", ".agents/skills/example/SKILL.md", "docs/有 空格\n名.md"):
            self.write(path, "new")
        self.assertEqual(ci.plan("ci", "pull_request", *self.event()), ci.BASE)
        git("update-index", "--chmod=+x", "AGENTS.md")
        self.assertEqual(ci.plan("ci", "pull_request", *self.event()), ci.BASE | ci.HEAVY)

    def test_scheduler_pr_169_and_main_recheck(self):
        for path in (
            "docs/research-operations.md",
            "scripts/production_status.py",
            "tests/e2e_closed_loop_acceptance.py",
        ):
            self.write(path, "changed")
        event, sha = self.event()
        expected = {"static", "status"}
        self.assertEqual(ci.plan("ci", "pull_request", event, sha), ci.BASE | expected)
        push = {"before": self.base, "after": sha, "ref": "refs/heads/main"}
        self.assertEqual(ci.plan("ci", "push", push, sha), expected)
        self.assertEqual(ci.plan("release", "push", push, sha), set())
        event.update(action="edited", changes={"body": {"from": "old"}})
        self.assertEqual(ci.plan("ci", "pull_request", event, sha), ci.BASE)
        event["changes"]["base"] = {}
        self.assertEqual(ci.plan("ci", "pull_request", event, sha), ci.BASE | expected)

    def test_rename_both_ends_delete_and_mix(self):
        git("mv", "scripts/production_status.py", "notes.md")
        Path("docs").mkdir()
        git("mv", "notes.md", "docs/notes.md")
        git("mv", "AGENTS.md", "scripts/healthwatch.py")
        git("rm", "-q", "scripts/contract-diff.sh")
        expected = {"status", "static", "healthwatch", "integration"}
        self.assertEqual(ci.plan("ci", "pull_request", *self.event()), ci.BASE | expected)

    def test_locks_even_in_a_mixed_docs_pr_and_invalid_parents(self):
        self.write("deploy/nautilus-wheel.json")
        self.write("AGENTS.md", "ordinary")
        with self.assertRaisesRegex(ValueError, "ordinary PR"):
            ci.plan("ci", "pull_request", *self.event())
        with self.assertRaisesRegex(ValueError, "together"):
            ci.plan("ci", "pull_request", *self.event("issue-184-bumpversion"))
        event, sha = self.event()
        event["pull_request"]["base"]["sha"] = "0" * 40
        with self.assertRaisesRegex(ValueError, "parents"):
            ci.plan("ci", "pull_request", event, sha)

    def test_patch_release_and_final_sha_are_complete(self):
        self.write("VERSION", "1.0.2\n")
        self.write("RELEASES.md", "Notes\n## v1.0.2\nnew\n## v1.0.1\nprior\n")
        event, sha = self.event("issue-184-bumpversion")
        self.assertEqual(ci.plan("ci", "pull_request", event, sha), ci.BASE | ci.HEAVY)
        self.assertEqual(ci.plan("release", "pull_request", event, sha), ci.INSTALL)
        push = {"before": self.base, "after": sha, "ref": "refs/heads/main"}
        self.assertEqual(ci.plan("ci", "push", push, sha), ci.HEAVY - {"production"})
        self.assertEqual(ci.plan("release", "push", push, sha), ci.INSTALL)
        with self.assertRaises(ValueError):
            ci.plan("release", "push", push, self.base)

    def test_unknown_empty_missing_diff_and_failed_git(self):
        self.assertEqual(ci.plan("ci", "pull_request", *self.event()), ci.BASE | ci.HEAVY)
        self.assertEqual(ci.changed_checks("0" * 40), ci.HEAVY)
        with self.assertRaises(ValueError):
            ci.changed_checks("invalid")
        with patch.object(ci, "tree", side_effect=subprocess.CalledProcessError(1, "git")):
            with self.assertRaises(subprocess.CalledProcessError):
                ci.changed_checks(self.base)
        self.write("unmapped/guide.md")
        self.assertEqual(ci.plan("ci", "pull_request", *self.event()), ci.BASE | ci.HEAVY)

    def test_nightly_only_reuses_a_successful_night_for_the_same_sha(self):
        _, sha = self.event()
        with patch.object(ci, "nightly_done", return_value=False):
            self.assertEqual(ci.plan("ci", "schedule", {}, sha), ci.HEAVY)
        with patch.object(ci, "nightly_done", return_value=True):
            self.assertEqual(ci.plan("ci", "schedule", {}, sha), set())
            self.assertEqual(ci.plan("ci", "workflow_dispatch", {}, sha), ci.HEAVY)
            self.assertEqual(ci.plan("release", "workflow_dispatch", {}, sha), ci.INSTALL)
        run = {"head_sha": sha, "id": 1, "event": "schedule", "conclusion": "success"}
        with patch.dict(os.environ, GITHUB_REPOSITORY="example/project", GITHUB_RUN_ID="2"):
            for changes in (
                {},
                {"id": 2},
                {"head_sha": self.base},
                {"event": "pull_request"},
                {"conclusion": "cancelled"},
                {"conclusion": "failure"},
            ):
                with patch.object(
                    subprocess,
                    "check_output",
                    return_value=json.dumps({"workflow_runs": [run | changes]}),
                ):
                    self.assertEqual(ci.nightly_done(sha), not changes)


class Contracts(unittest.TestCase):
    def test_specialists_and_sensitive_paths(self):
        def jobs(path):
            return ci.impacts(path, {b"100644"})

        for path in ("scripts/contract-diff.sh", "tests/web-database.py"):
            self.assertEqual(jobs(path), {"static", "integration"})
        for path in ("scripts/backup_wal.py", "scripts/restore.sh", "tests/backup_restore.py"):
            self.assertTrue({"recovery", "production"} <= jobs(path))
        for path in (
            *CONTROL,
            *ci.LOCKS,
            "install.sh",
            "scripts/ci_impact.py",
            ".github/workflows/integration.yml",
            "scripts/host_subaccounts.py",
            "scripts/paper_trial.py",
            "scripts/setup-supervisor.sh",
            "scripts/prepare-web-db.sql",
            "scripts/check_bumpversion.py",
        ):
            self.assertEqual(jobs(path), ci.HEAVY, path)
        self.assertEqual(ci.impacts("docs/symlink.md", {b"120000"}), ci.HEAVY)

    def test_dag_requires_every_selected_job_and_isolates_reruns(self):
        caller = workflow("integration")
        group = caller["concurrency"]
        for key in (
            "github.repository",
            "github.workflow",
            "github.event.pull_request.number",
            "github.run_id",
            "github.run_attempt == 1",
            "metadata",
        ):
            self.assertIn(key, group["group"])
        self.assertEqual(
            group["cancel-in-progress"],
            "${{ github.event_name == 'pull_request' && github.event.action == 'synchronize' && github.run_attempt == 1 }}",
        )
        self.assertIn("edited", caller["on"]["pull_request"]["types"])
        self.assertIn("schedule", caller["on"])
        self.assertIn("PR metadata", caller["jobs"]["summary"]["name"])
        for scope, name, expected in (
            ("ci", "integration", ci.HEAVY | ci.BASE),
            ("release", "release-validation", ci.INSTALL),
        ):
            jobs = workflow(name)["jobs"]
            self.assertEqual(set(jobs), expected | {"plan", "summary"})
            self.assertEqual(set(jobs["summary"]["needs"]), expected | {"plan"})
            self.assertEqual(jobs["summary"]["if"], "always()")
            self.assertIn("summary " + scope, jobs["summary"]["steps"][-1]["run"])
            self.assertIn("plan " + scope, jobs["plan"]["steps"][-1]["run"])
            for job in expected:
                if job in ci.BASE:
                    self.assertEqual(jobs[job]["if"], "github.event_name == 'pull_request'")
                else:
                    self.assertEqual(jobs[job]["needs"], "plan")
                    self.assertEqual(
                        jobs[job]["if"], f"contains(fromJSON(needs.plan.outputs.checks), '{job}')"
                    )
                if "uses" in jobs[job]:
                    child = workflow(Path(jobs[job]["uses"]).stem)
                    self.assertIn("workflow_call", child["on"])
                    self.assertNotIn("pull_request", child["on"])
                    if job in ci.MULTI_JOB:
                        proof = child["on"]["workflow_call"]["outputs"]["checked"]["value"]
                        for key, value in child["jobs"].items():
                            self.assertIn(f"jobs.{key}.outputs.checked", proof)
                            self.assertEqual(value["steps"][-1]["id"], "complete")
                    for nested in child["jobs"].values():
                        if job != "production":
                            self.assertNotIn("if", nested)
                        self.assertNotIn("continue-on-error", nested)
        status = caller["jobs"]["status"]["steps"][-1]["run"]
        self.assertIn("test_dispatcher_status", status)
        self.assertIn("e2e_closed_loop_acceptance.py", status)

    def test_skipped_missing_cancelled_failed_and_fresh_rerun(self):
        self.enterContext(redirect_stdout(StringIO()))
        for scope, all_jobs, selected in (
            ("ci", ci.BASE | ci.HEAVY, ci.BASE | {"status", "static"}),
            ("ci", ci.BASE | ci.HEAVY, ci.BASE | ci.HEAVY),
            ("release", ci.INSTALL, ci.INSTALL),
        ):
            needs = {
                job: {"result": "success" if job in selected else "skipped"} for job in all_jobs
            }
            for child in selected & ci.MULTI_JOB:
                needs[child]["outputs"] = {"checked": "success"}
            needs["plan"] = {
                "result": "success",
                "outputs": {"checks": json.dumps(sorted(selected))},
            }
            ci.summarize(scope, needs)
            for child in selected & ci.MULTI_JOB:
                with self.assertRaises(ValueError):
                    ci.summarize(scope, needs | {child: {"result": "success"}})
            for job in needs:
                with self.assertRaises(ValueError):
                    ci.summarize(scope, {key: value for key, value in needs.items() if key != job})
                for result in {"cancelled", "skipped", "failure", "success"} - {
                    needs[job]["result"]
                }:
                    with self.subTest(job=job, result=result), self.assertRaises(ValueError):
                        ci.summarize(scope, needs | {job: needs[job] | {"result": result}})
            for bad in ("", "null", '["unknown"]'):
                with self.assertRaises(ValueError):
                    ci.summarize(
                        scope, needs | {"plan": {"result": "success", "outputs": {"checks": bad}}}
                    )
            ci.summarize(scope, needs)


if __name__ == "__main__":
    unittest.main()
