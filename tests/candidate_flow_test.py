"""Replay protected-branch events against real git trees and a local GitHub API fixture."""

from copy import deepcopy
from datetime import datetime, UTC
import json
import os
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parent))
import ci_impact_test as fixtures
import candidate_assets as assets
import candidate_flow as flow
import candidate_publish as publish
from release_control import REPOSITORY, archive_name
from release_identity import digest

git = fixtures.git
ci = fixtures.ci
TAG = "v1.1.0"
BRANCH = "release/1.1.0"
SHA = "2" * 40


def report():
    rows = [
        dict(
            name=name,
            run_id=42,
            head_sha=SHA,
            run_attempt=1,
            labels=["ubuntu-24.04", "x64"],
            status="completed",
            conclusion="skipped" if name in publish.EXCLUDED else "success",
        )
        for name in sorted(publish.MANDATORY | publish.EXCLUDED)
    ]
    return dict(jobs=rows, total_count=len(rows))


RUN = dict(id=42, head_sha=SHA, run_attempt=1)


class Events(unittest.TestCase):
    def setUp(self):
        self.repo = fixtures.Routing()
        self.repo.setUp()
        self.addCleanup(self.repo.doCleanups)
        self.repo.write(".github/workflows/" + flow.WORKFLOW)
        self.repo.write("VERSION", "1.0.2\n")
        self.repo.base = self.repo.commit(self.repo.base)
        self.repo.write("VERSION", "1.1.0\n")
        self.repo.write("RELEASES.md", "Notes\n## v1.1.0\nnew\n## v1.0.1\nprior\n")
        self.pr, self.sha = self.repo.event("issue-31-bumpversion")
        self.merge(self.pr, self.sha, "main", 31)
        git("update-ref", "refs/remotes/origin/main", self.sha)
        self.push = {
            "before": self.repo.base,
            "after": self.sha,
            "ref": "refs/heads/main",
        }
        self.enterContext(
            patch.dict(
                os.environ,
                GITHUB_SHA=self.sha,
                GITHUB_REF="refs/heads/main",
                GITHUB_OUTPUT=str(Path.cwd() / "output"),
            )
        )
        self.runs, self.labels = [], []
        self.tip = None
        self.protected = True
        self.enterContext(patch.object(flow, "api", self.api))

    def merge(self, event, sha, base, number):
        pr = event["pull_request"]
        pr["base"]["ref"] = base
        pr.update(merged_at="2026-01-01T00:00:00Z", merge_commit_sha=sha, number=number)
        self.prs = getattr(self, "prs", {}) | {sha: pr}

    def api(self, endpoint, data=None):
        if endpoint.startswith("commits/"):
            pr = self.prs[endpoint.split("/")[1]]
            return [pr] if pr["base"]["ref"] == "main" else []
        if endpoint.startswith("pulls?state=closed&base=release%2F"):
            return list(self.prs.values())
        if endpoint.startswith("issues/31/labels?"):
            return self.labels
        if endpoint.startswith("git/matching-refs/"):
            return (
                []
                if self.tip is None
                else [dict(ref="refs/heads/" + BRANCH, object={"sha": self.tip})]
            )
        if endpoint == "git/refs":
            self.assertIsNone(self.tip)
            self.assertEqual(data, {"ref": "refs/heads/" + BRANCH, "sha": self.sha})
            self.tip = data["sha"]
            return {}
        if endpoint == "branches/release%2F1.1.0":
            return dict(protected=self.protected, name=BRANCH, commit={"sha": self.tip})
        if endpoint.startswith("actions/workflows/" + flow.WORKFLOW + "/runs?"):
            rows = (
                self.runs[:1]
                if "?branch=" in endpoint
                else [row for row in self.runs if row["head_sha"] in endpoint]
            )
            return {"workflow_runs": rows}
        if endpoint == "actions/workflows/" + flow.WORKFLOW + "/dispatches":
            self.assertEqual(
                data,
                {"ref": BRANCH, "inputs": {"candidate": self.tip, "preparation": "31"}},
            )
            self.runs.insert(
                0,
                dict(
                    head_branch=BRANCH,
                    head_sha=self.tip,
                    id=len(self.runs) + 1,
                    run_attempt=1,
                    conclusion="failure",
                ),
            )
            return {}
        self.fail(endpoint)

    def test_only_matching_latest_reachable_annotated_tag_is_a_reference(self):
        record = dict(publish=TAG, dependency_sha256="a" * 64)
        previous = dict(
            record,
            publish="v1.0.2",
            commit=self.repo.base,
            validation_run="42",
            sha256sums="b" * 64,
        )
        self.assertIn("没有一致", publish.comparison(record))
        git("tag", "-a", "v1.0.2", self.repo.base, "-m", publish.message(previous, "99"))
        self.assertIn("v1.0.2", publish.comparison(record))
        self.assertIn("没有一致", publish.comparison(record | {"dependency_sha256": "c" * 64}))
        # A later release without this evidence cannot fall back to an older match.
        del previous["dependency_sha256"]
        legacy = publish.message(previous, "99")
        self.assertEqual(
            legacy,
            f"Fertile v1.0.2\n\n{self.repo.base}\nSHA256SUMS {'b' * 64}\nvalidation 42/1\napproval 99",
        )
        git("tag", "-a", "v1.0.3", self.repo.base, "-m", "legacy")
        self.assertIn("没有一致", publish.comparison(record))
        with self.assertRaises(ValueError):
            publish.message(previous | {"dependency_sha256": "invalid"}, "99")

    def test_failed_preparation_unrelated_push_repair_and_stale_approval(self):
        self.assertEqual(
            ci.plan("ci", "pull_request", self.pr, self.sha, candidates=True),
            ci.BASE | {"static", "status", "gateway", "healthwatch"},
        )
        self.assertEqual(
            ci.plan("release", "push", self.push, self.sha, candidates=True), set()
        )
        self.assertEqual(ci.plan("release", "push", self.push, self.sha), ci.INSTALL)
        for _ in range(2):
            flow.route(self.push, "push", "maintainer")
        self.assertEqual(len(self.runs), 1)
        self.assertEqual(self.runs[0]["conclusion"], "failure")
        self.repo.base = self.sha
        self.repo.write("docs/unrelated.md")
        main = self.repo.commit(self.sha)
        git("update-ref", "refs/remotes/origin/main", main)
        with patch.dict(os.environ, GITHUB_SHA=main):
            flow.route(
                self.push | dict(before=self.sha, after=main), "push", "maintainer"
            )
        self.assertEqual(len(self.runs), 1)
        git("reset", "-q", self.sha, "--", "docs/unrelated.md")
        self.repo.write("tests/browser.mjs")
        fix, self.tip = self.repo.event("issue-32-browser")
        self.merge(fix, self.tip, BRANCH, 32)
        self.assertEqual(
            ci.plan("ci", "pull_request", fix, self.tip, candidates=True),
            ci.BASE | {"static"},
        )
        with patch.dict(os.environ, GITHUB_SHA=self.tip):
            flow.route(
                dict(before=self.sha, after=self.tip, ref="refs/heads/" + BRANCH),
                "push",
                "maintainer",
            )
        self.assertEqual(Path("output").read_text(), f"sync={self.tip}\n")
        self.assertEqual(len(self.runs), 2)
        self.assertEqual(flow.current(TAG, self.tip, "2"), (self.sha, 31))
        with self.assertRaisesRegex(ValueError, "superseded"):
            publish.tag_object(
                dict(publish=TAG, commit=self.sha, validation_run="1"), "9", create=True
            )
        self.assertEqual(git("show", "HEAD:VERSION"), "1.1.0")

    def test_manual_revalidation_invalidates_earlier_attempt(self):
        flow.route(self.push, "push", "maintainer")
        event = dict(inputs=dict(tag=TAG, candidate=self.sha))
        with self.assertRaises(ValueError):
            flow.route(event, "workflow_dispatch", "maintainer")
        with self.assertRaises(ValueError):
            flow.route(
                dict(inputs=dict(tag=TAG, candidate=SHA)),
                "workflow_dispatch",
                "viramoon",
            )
        flow.route(event, "workflow_dispatch", "viramoon")
        with self.assertRaises(ValueError):
            flow.current(TAG, self.sha, "1")
        self.runs[0]["run_attempt"] = 2
        with self.assertRaises(ValueError):
            flow.current(TAG, self.sha, "2")
        self.protected = False
        with self.assertRaises(ValueError):
            flow.current(TAG, self.sha)
        self.protected = True
        self.labels.append({"name": "release-abandoned"})
        with self.assertRaises(ValueError):
            flow.current(TAG, self.sha)

    def test_reject_occupied_invalid_and_non_increasing(self):
        git("update-ref", "refs/tags/" + TAG, self.repo.base)
        with self.assertRaisesRegex(ValueError, "already exists"):
            ci.plan("ci", "pull_request", self.pr, self.sha, candidates=True)
        for version in ("1.1", "1.0.1", "1.0.2", "1.01.0"):
            self.repo.write("VERSION", version + "\n")
            with self.assertRaises(ValueError):
                ci.plan(
                    "ci",
                    "pull_request",
                    *self.repo.event("issue-31-bumpversion"),
                    candidates=True,
                )

    def test_freeze_and_foreign_branch(self):
        for path in ci.tree(self.sha).keys() & {
            "VERSION",
            "RELEASES.md",
            "finance",
            "web",
            "frontend",
        } | {
            "scripts/release_control.py",
            "tests/production-host.sh",
            "tests/production-host-builder.Dockerfile",
            "scripts/build-release.sh",
            "tests/production-guest.sh",
            "scripts/candidate_flow.py",
            "deploy/service.yaml",
            "contracts/finance.openapi.json",
            ".github/workflows/other.yml",
        }:
            with self.assertRaises(ValueError):
                flow.fix_paths([path, "docs/new.md"])
        for tag in ("v1.0", "1.0.1", "v1.0.0", "v01.0.1", "v1.0.1/other"):
            with self.assertRaises(ValueError):
                flow.branch_for(tag)
        with self.assertRaises(ValueError):
            flow.route(
                self.push | {"ref": "refs/heads/release/1.0.1"}, "push", "maintainer"
            )


class Evidence(unittest.TestCase):
    def test_workflow_matches_independent_inventory(self):
        wf = fixtures.workflow
        jobs = wf("candidate-acceptance")["jobs"]
        self.assertEqual(jobs["full"]["with"]["run_t7"], "true")
        self.assertEqual(jobs["full"]["needs"], "preflight")
        self.assertEqual(jobs["observation"]["needs"], "full")
        self.assertEqual(jobs["observation"]["runs-on"], "ubuntu-24.04")
        self.assertTrue(240 < int(jobs["observation"]["timeout-minutes"]) <= 360)
        self.assertEqual(
            set(jobs["evidence"]["needs"]), {"preflight", "full", "observation"}
        )
        names = set(jobs) - {"full"}
        for key, item in wf("integration")["jobs"].items():
            if key in {"docs", "data-policy"}:
                continue
            if "uses" in item:
                child = wf(Path(item["uses"]).stem)["jobs"]
                names.update(
                    "full / " + key + " / " + value.get("name", k)
                    for k, value in child.items()
                )
            else:
                names.add("full / " + ("Fertile checks" if key == "summary" else key))
        self.assertEqual(names, publish.MANDATORY)
        self.assertNotIn("workflow_dispatch", wf("supervisor")["on"])
        self.assertEqual(
            wf("healthwatch")["jobs"]["exercises"]["steps"][-1]["if"],
            "github.event_name == 'workflow_dispatch'",
        )
        self.assertNotIn("write", wf("candidate-acceptance")["permissions"].values())

    def test_each_job_required_in_one_successful_attempt(self):
        self.assertEqual(publish.jobs(RUN, report())["name"], "observation")
        for name in publish.MANDATORY:
            data = report()
            row = next(j for j in data["jobs"] if j["name"] == name)
            for change in [
                dict(conclusion=state)
                for state in ("skipped", "failure", "cancelled", "timed_out")
            ] + [
                dict(run_attempt=2),
                dict(run_id=7),
                dict(head_sha="9" * 40),
                dict(status="in_progress"),
            ]:
                with (
                    self.subTest(name=name, change=change),
                    self.assertRaises(ValueError),
                ):
                    original = row.copy()
                    row.update(change)
                    try:
                        publish.jobs(RUN, data)
                    finally:
                        row.update(original)
            data["jobs"].remove(row)
            data["total_count"] -= 1
            with self.assertRaises(ValueError):
                publish.jobs(RUN, data)
        data = report()
        data["jobs"].append(deepcopy(data["jobs"][0]))
        data["total_count"] += 1
        with self.assertRaises(ValueError):
            publish.jobs(RUN, data)

    def test_only_hosted_ubuntu_observation_is_eligible(self):
        for labels in (
            None,
            [],
            "ubuntu-24.04",
            ["ubuntu-latest"],
            ["Self-Hosted", "ubuntu-24.04"],
            ["ubuntu-24.04", "self-hosted"],
        ):
            data = report()
            row = next(job for job in data["jobs"] if job["name"] == "observation")
            if labels is None:
                del row["labels"]
            else:
                row["labels"] = labels
            with self.subTest(labels=labels), self.assertRaisesRegex(ValueError, "hosted"):
                publish.jobs(RUN, data)

    def test_only_new_owner_comment_on_preparation(self):
        record = dict(
            publish=TAG,
            commit=SHA,
            validation_run="42",
            attempt=1,
            sha256sums="a" * 64,
            samples_sha256="b" * 64,
            seconds=14400,
            stress=dict(
                speedup=60,
                simulated_seconds=864000,
                minutes=14400,
                events=864000,
                digest="c" * 64,
            ),
        )
        comment = dict(
            id=19,
            user=dict(login="viramoon", type="User"),
            author_association="OWNER",
            created_at="2026-01-02",
            updated_at="2026-01-02",
            issue_url=f"https://api.github.com/repos/{REPOSITORY}/issues/31",
            body=publish.PREFIX + json.dumps(record),
        )
        with (
            patch.object(
                publish, "context", return_value=({"updated_at": "2026-01-01"}, {}, 31)
            ),
            patch.object(flow, "api", return_value=comment) as api,
        ):
            self.assertEqual(publish.decision("19")[0], record)
            for fields in (
                {"seconds": 86400},
                {"completed_24h": True},
                {"observation": {"passed": True}},
                {"stress": None},
                {
                    "stress": record["stress"]
                    | dict(speedup=12, simulated_seconds=172800, minutes=2880, events=172800)
                },
                {"samples_sha256": "not a digest"},
            ):
                api.return_value = comment | {
                    "body": publish.PREFIX + json.dumps(record | fields)
                }
                with self.subTest(fields=fields), self.assertRaises(ValueError):
                    publish.decision("19")
            for change in [
                dict(id=18),
                dict(updated_at="2026-01-03"),
                dict(user=dict(type="Bot")),
                dict(author_association="MEMBER"),
                dict(issue_url=comment["issue_url"] + "0"),
                dict(created_at="2025", updated_at="2025"),
            ]:
                api.return_value = comment | change
                with self.assertRaises(ValueError):
                    publish.decision("19")

    def test_exact_tag_can_resume_but_never_move(self):
        record = dict(publish=TAG, commit=SHA, validation_run="42", sha256sums="b" * 64)
        info = dict(
            tag=TAG,
            object=dict(type="commit", sha=SHA),
            message=publish.message(record, "99"),
        )
        with (
            patch.object(flow, "current"),
            patch.object(flow, "ref", return_value=dict(type="tag", sha="a" * 40)),
            patch.object(flow, "api", return_value=info) as api,
        ):
            self.assertEqual(publish.tag_object(record, "99", create=True), "a" * 40)
            for change in (
                dict(commit="8" * 40),
                dict(sha256sums="3" * 64),
                dict(validation_run="43"),
            ):
                with self.assertRaises(ValueError):
                    publish.tag_object(record | change, "99", create=True)
            self.assertTrue(all(len(call.args) == 1 for call in api.call_args_list))

    def test_resume_exact_partial_draft_and_refuse_conflicts(self):
        folder = Path(self.enterContext(tempfile.TemporaryDirectory()))
        for name in (
            "install.sh",
            "SHA256SUMS",
            assets.BUNDLE,
            archive_name(TAG),
            "nautilus-source.tar.zst",
            "RELEASE-NOTES.md",
        ):
            (folder / name).write_text("sample")
        (folder / "manifest.json").write_text(
            json.dumps(
                {"review": {"security": {"checked_at": datetime.now(UTC).isoformat()}}}
            )
        )
        record = dict(
            publish=TAG,
            commit=SHA,
            validation_run="42",
            sha256sums=digest(folder / "SHA256SUMS"),
        )
        draft = {}
        uploaded = []

        def api(path, data=None, method=None):
            if path.startswith("releases?"):
                return [draft] if draft else []
            if path == "releases":
                draft.update(data, id=4)
            elif path == "releases/4" and method == "PATCH":
                draft.update(data)
            elif path.startswith("releases/4/assets"):
                return uploaded
            else:
                self.assertEqual(path, "releases/4")
            return draft.copy()

        def transfer(args, **kwargs):
            files = args[4:-2]
            self.assertNotIn("--clobber", args)
            self.assertFalse(
                set(path.name for path in files) & {i["name"] for i in uploaded}
            )
            for path in files:
                uploaded.append(
                    dict(
                        name=path.name,
                        digest="sha256:" + digest(path),
                        state="uploaded",
                    )
                )
                if len(uploaded) == 2:
                    raise InterruptedError

        with (
            patch.object(publish, "recheck", return_value=record),
            patch.object(flow, "api", api),
            patch.object(assets.subprocess, "run", side_effect=transfer) as upload,
        ):
            with self.assertRaises(InterruptedError):
                assets.promote(folder, record, "91")
            self.assertTrue(draft["draft"])
            assets.promote(folder, record, "91")
            self.assertFalse(draft["draft"])
            assets.promote(folder, record, "91")
            self.assertEqual(upload.call_count, 2)
            self.assertEqual(len(uploaded), 7)
            uploaded[0]["digest"] = "sha256:" + "a" * 64
            with self.assertRaises(ValueError):
                assets.promote(folder, record, "91")
            with self.assertRaises(ValueError):
                assets.promote(folder, record, "92")
            self.assertEqual(upload.call_count, 2)


if __name__ == "__main__":
    unittest.main()
