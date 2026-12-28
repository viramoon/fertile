"""Replay real tree comparisons in disposable repositories with no network or submodules."""

from contextlib import chdir, redirect_stdout
from io import StringIO
import json
from pathlib import Path
import shlex
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

import yaml

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "scripts"))
import ci_impact as ci
from check_bumpversion import LOCKS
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
        self.assertEqual(ci.plan("ci", "pull_request", *self.event()), ci.BASE | {"static"})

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
        self.assertEqual(ci.plan("ci", "push", push, sha), ci.BASE | expected)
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
        expected = {"status", "static", "healthwatch"}
        self.assertEqual(ci.plan("ci", "pull_request", *self.event()), ci.BASE | expected)

    def assert_routes(self, *groups):
        event, sha = self.event()
        push = {"before": self.base, "after": sha, "ref": "refs/heads/main"}
        expected = ci.BASE | {"static", *groups}
        self.assertEqual(ci.plan("ci", "pull_request", event, sha), expected)
        self.assertEqual(ci.plan("ci", "push", push, sha), expected)
        self.assertEqual(ci.plan("release", "push", push, sha), set())

    def test_one_specialist_input_at_a_time_on_pr_and_main(self):
        inputs = {
            "healthwatch": (
                "deploy/healthwatch.yaml", "deploy/service.yaml",
                "deploy/supervisor-requirements.txt", "tests/backup_schedule.py",
                "tests/account_services_test.py", "tests/option_history_test.py",
                "tests/paper_trial_test.py",
            ),
            "gateway": (
                "deploy/ibgateway/loopback.c", "deploy/ibkr.env.example",
                "scripts/ibkr_config.py", "deploy/toolchain.env",
            ),
            "status": ("tests/host_research_test.py", "tests/production_test.py"),
        }
        for paths in inputs.values():
            for path in paths:
                self.write(path)
        self.base = self.commit(self.base)
        for group, paths in inputs.items():
            for path in paths:
                with self.subTest(path=path):
                    git("read-tree", self.base)
                    self.write(path, "changed")
                    self.assert_routes(group)

    def test_removed_gateway_input_and_renamed_config_keep_old_and_new_routes(self):
        self.write("deploy/ibkr.env.example")
        self.write("deploy/healthwatch.yaml")
        self.base = self.commit(self.base)
        git("update-ref", "HEAD", self.base)
        git("rm", "-q", "deploy/ibkr.env.example")
        self.assert_routes("gateway")
        self.base = git("rev-parse", "HEAD")
        Path("deploy/ibgateway").mkdir()
        git("mv", "deploy/healthwatch.yaml", "deploy/ibgateway/new.conf")
        self.assert_routes("healthwatch", "gateway")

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
        self.assertEqual(ci.plan("ci", "pull_request", event, sha), ci.BASE | (ci.FULL - {"production"}))
        with self.assertRaisesRegex(ValueError, "final main"):
            ci.plan("release", "pull_request", event, sha)
        push = {"before": self.base, "after": sha, "ref": "refs/heads/main"}
        self.assertEqual(ci.plan("ci", "push", push, sha), ci.BASE | {"static"})
        self.assertEqual(ci.plan("release", "push", push, sha), ci.INSTALL)
        with self.assertRaises(ValueError):
            ci.plan("release", "push", push, self.base)

    def test_unknown_empty_missing_diff_and_failed_git(self):
        self.assertEqual(ci.plan("ci", "pull_request", *self.event()), ci.BASE | {"static"})
        with self.assertRaises(ValueError):
            ci.changed_checks("0" * 40)
        with self.assertRaises(ValueError):
            ci.changed_checks("invalid")
        with patch.object(ci, "tree", side_effect=subprocess.CalledProcessError(1, "git")):
            with self.assertRaises(subprocess.CalledProcessError):
                ci.changed_checks(self.base)
        self.write("unmapped/guide.md")
        self.assertEqual(ci.plan("ci", "pull_request", *self.event()), ci.BASE | {"static"})

    def test_only_explicit_dispatch_can_request_full_outside_version_cycle(self):
        _, sha = self.event()
        with self.assertRaises(ValueError):
            ci.plan("ci", "schedule", {}, sha)
        self.assertEqual(ci.plan("ci", "workflow_dispatch", {}, sha), ci.FULL)
        self.assertEqual(ci.plan("release", "workflow_dispatch", {}, sha), ci.INSTALL)

    def test_main_rejects_partial_or_mixed_release_and_missing_base(self):
        self.write("VERSION", "1.0.2\n")
        push = {"before": self.base, "ref": "refs/heads/main"}
        _, sha = self.event()
        for scope in ("ci", "release"):
            with self.assertRaisesRegex(ValueError, "together"):
                ci.plan(scope, "push", push | {"after": sha}, sha)
            with self.assertRaisesRegex(ValueError, "invalid push"):
                ci.plan(scope, "push", push | {"before": "0" * 40, "after": sha}, sha)
        self.write("RELEASES.md", "Notes\n## v1.0.2\nnew\n## v1.0.1\nprior\n")
        self.write("scripts/unrelated.py")
        _, sha = self.event()
        with self.assertRaisesRegex(ValueError, "unrelated"):
            ci.plan("release", "push", push | {"after": sha}, sha)

    def test_daily_mixed_changes_and_new_tests_stay_light_on_pr_and_main(self):
        for path in (
            ".github/workflows/integration.yml",
            ".github/workflows/python-static.yml",
            "deploy/setup/index.html",
            "scripts/host_setup.py",
            "scripts/production_service.py",
            "scripts/research_index.py",
            "scripts/supervision.py",
            "tests/supervision_plan.py",
            "tests/new_test.py",
        ):
            self.write(path)
        event, sha = self.event()
        expected = ci.BASE | {"static", "status"}
        self.assertEqual(ci.plan("ci", "pull_request", event, sha), expected)
        for branch in ("main", "ha-runthrough"):
            push = {"before": self.base, "after": sha, "ref": "refs/heads/" + branch}
            self.assertEqual(ci.plan("ci", "push", push, sha), expected)
            if branch == "main":
                self.assertEqual(ci.plan("release", "push", push, sha), set())


class Contracts(unittest.TestCase):
    def test_specialist_routes_match_workflow_inputs_in_both_directions(self):
        caller = workflow("integration")["jobs"]
        self.assertEqual(set(ci.GROUPS), {"gateway", "healthwatch", "status"})
        for group, paths in ci.GROUPS.items():
            with self.subTest(group=group):
                job = caller[group]
                if "uses" in job:
                    source = Path(job["uses"])
                    self.assertIn(source.as_posix(), paths)
                    (job,) = workflow(source.stem)["jobs"].values()
                inputs = {
                    token.removeprefix("./")
                    for step in job["steps"]
                    for token in shlex.split(step.get("run", ""), comments=True)
                    if token.removeprefix("./").startswith(("tests/", "deploy/", "scripts/"))
                }
                # Extra test paths would select a job that never runs the test.
                self.assertEqual(
                    {p for p in inputs if p.startswith("tests/")},
                    ci.WORKFLOW_TESTS[group],
                )
                for path in paths | inputs:
                    self.assertTrue((ROOT / path).is_file(), path)
                    self.assertIn(group, ci.impacts(path, {b"100644"}), path)

    def test_specialists_and_sensitive_paths(self):
        def jobs(path):
            return ci.impacts(path, {b"100644"})

        for path in ("scripts/contract-diff.sh", "tests/web-database.py"):
            self.assertEqual(jobs(path), {"static"})
        for path in ("scripts/backup_wal.py", "scripts/restore.sh", "tests/backup_restore.py"):
            self.assertEqual(jobs(path), {"static"})
        for path in (
            *CONTROL,
            *LOCKS,
            "install.sh",
            "scripts/ci_impact.py",
            ".github/workflows/integration.yml",
            "scripts/host_subaccounts.py",
            "scripts/paper_trial.py",
            "scripts/setup-supervisor.sh",
            "scripts/prepare-web-db.sql",
            "scripts/check_bumpversion.py",
        ):
            self.assertIn("static", jobs(path), path)
            self.assertLessEqual(jobs(path), {"static", "status"}, path)
        self.assertEqual(ci.impacts("docs/symlink.md", {b"120000"}), {"static"})
        self.assertEqual(jobs("scripts/ibgateway.py"), {"static", "gateway"})
        self.assertEqual(jobs("scripts/healthwatch.py"), {"static", "healthwatch"})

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
        self.assertNotIn("schedule", caller["on"])
        self.assertIn("PR metadata", caller["jobs"]["summary"]["name"])
        for scope, name, expected in (
            ("ci", "integration", ci.FULL | ci.BASE),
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
                    self.assertEqual(jobs[job]["if"], "github.event_name == 'pull_request' || github.event_name == 'push'")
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

    def test_summary_checks_base_and_production_plans_even_when_results_match(self):
        self.enterContext(redirect_stdout(StringIO()))

        def check(scope, selected):
            jobs = ci.BASE | ci.FULL if scope == "ci" else ci.INSTALL
            needs = {
                job: {"result": "success" if job in selected else "skipped"} for job in jobs
            }
            for job in ci.MULTI_JOB & selected:
                needs[job]["outputs"] = {"checked": "success"}
            needs["plan"] = {
                "result": "success",
                "outputs": {"checks": json.dumps(sorted(selected))},
            }
            ci.summarize(scope, needs)

        check("ci", ci.BASE)
        check("ci", ci.FULL)
        check("ci", ci.BASE | (ci.FULL - {"production"}))
        for scope, selected in (
            ("ci", {"static"}),
            ("ci", ci.BASE - {"docs"}),
            ("ci", ci.BASE - {"data-policy"}),
            ("release", set()),
            ("release", {"candidate", "debian"}),
        ):
            with self.subTest(scope=scope, selected=selected), self.assertRaises(ValueError):
                check(scope, selected)

    def test_duplicate_plan_entries_cannot_share_a_single_result(self):
        for scope, jobs in (("ci", ci.BASE | ci.FULL), ("release", ci.INSTALL)):
            selected = sorted(jobs)
            selected.append(selected[0])
            needs = {
                job: {"result": "success", "outputs": {"checked": "success"}}
                for job in jobs
            }
            needs["plan"] = {"result": "success", "outputs": {"checks": json.dumps(selected)}}
            with self.subTest(scope=scope), self.assertRaisesRegex(ValueError, "invalid check plan"):
                ci.summarize(scope, needs)

    def test_skipped_missing_cancelled_failed_and_fresh_rerun(self):
        self.enterContext(redirect_stdout(StringIO()))
        for scope, all_jobs, selected in (
            ("ci", ci.BASE | ci.FULL, ci.BASE | {"status", "static"}),
            ("ci", ci.BASE | ci.FULL, ci.BASE | ci.FULL),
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
