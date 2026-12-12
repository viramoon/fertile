"""Offline checks for batched release previews. No GitHub token or local tags needed."""

from contextlib import redirect_stdout
import importlib.util
import io
import json
from pathlib import Path
import subprocess
import unittest
from unittest.mock import patch


ROOT = Path(__file__).resolve().parents[1]
SPEC = importlib.util.spec_from_file_location("preview", ROOT / "scripts/release-preview.py")
assert SPEC and SPEC.loader
preview = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(preview)
SHA = "1" * 40
OTHER = "2" * 40


def connection(nodes, cursor=None):
    return {"nodes": nodes, "pageInfo": {"hasNextPage": cursor is not None, "endCursor": cursor}}


def pull(number, repo="viramoon/web", branch="main", state="MERGED"):
    return {
        "number": number,
        "url": f"https://github.com/{repo}/pull/{number}",
        "state": state,
        "baseRefName": branch,
        "baseRepository": {"nameWithOwner": repo},
    }


def issue(number):
    return {"url": f"https://github.com/viramoon/web/issues/{number}"}


class PreviewTests(unittest.TestCase):
    def api(self, response):
        def run(command, **kwargs):
            self.assertEqual(command, ["gh", "api", "graphql", "--input", "-"])
            self.assertTrue(kwargs["check"])
            self.assertGreater(kwargs["timeout"], 0)
            body = json.loads(kwargs["input"])
            return subprocess.CompletedProcess(
                command, 0, stdout=json.dumps(response(body["query"], body["variables"]))
            )

        mock = patch.object(preview.subprocess, "run", side_effect=run)
        self.addCleanup(mock.stop)
        return mock.start()

    def test_mixed_pages_are_independent_and_pulls_are_sorted_and_unique(self):
        def response(query, variables):
            self.assertIn("associatedPullRequests(first:100", query)
            self.assertNotIn(SHA, query)
            self.assertEqual(variables["repo"], "web")
            rows = {}
            for index in range(2):
                if f"id{index}" not in variables:
                    continue
                oid = variables[f"id{index}"]
                after = variables[f"after{index}"]
                if oid == OTHER:
                    self.assertIsNone(after)
                    page = connection([pull(7), pull(3, branch="dev"), pull(1, repo="other/web")])
                elif after is None:
                    page = connection([pull(7)], 'next "page"')
                else:
                    self.assertEqual(after, 'next "page"')
                    self.assertNotIn(after, query)
                    page = connection([pull(5, state="OPEN")])
                rows[f"item{index}"] = {"oid": oid, "associatedPullRequests": page}
            return {"data": {"repository": rows}}

        gh = self.api(response)
        found = preview.associated_pulls("web", [SHA, OTHER])
        self.assertEqual([item["number"] for item in found], [5, 7])
        self.assertEqual(gh.call_count, 2)

    def test_issue_pages_keep_api_order_without_duplicate_links(self):
        def response(query, variables):
            self.assertIn("closingIssuesReferences(first:100", query)
            page = (
                connection([issue(11), issue(12)])
                if variables["after0"]
                else connection([issue(15), issue(11)], "next")
            )
            return {
                "data": {"repository": {"item0": {"number": 9, "closingIssuesReferences": page}}}
            }

        gh = self.api(response)
        found = preview.closing_issues("web", [9])
        self.assertEqual(found, {9: [issue(number)["url"] for number in (15, 11, 12)]})
        self.assertEqual(gh.call_count, 2)

    def test_empty_batches_make_no_network_requests(self):
        gh = self.api(lambda *_: self.fail("unexpected API call"))
        self.assertEqual(preview.associated_pulls("web", []), [])
        self.assertEqual(preview.closing_issues("web", []), {})
        gh.assert_not_called()

    def test_batch_boundary_and_empty_connections(self):
        def response(query, variables):
            keys = [key for key in variables if key.startswith("id")]
            self.assertLessEqual(len(keys), preview.BATCH_SIZE)
            return {
                "data": {
                    "repository": {
                        f"item{i}": {
                            "number": variables[f"id{i}"],
                            "closingIssuesReferences": connection([]),
                        }
                        for i in range(len(keys))
                    }
                }
            }

        gh = self.api(response)
        numbers = list(range(1, 2 * preview.BATCH_SIZE + 2))
        self.assertEqual(preview.closing_issues("web", numbers), dict.fromkeys(numbers, []))
        self.assertEqual(gh.call_count, 3)

    def test_missing_or_malformed_responses_fail_closed(self):
        item = {"oid": SHA, "associatedPullRequests": connection([pull(4)])}
        good = {"repository": {"item0": item}}
        cases = [
            {"errors": [{"message": "partial"}], "data": good},
            {"data": None},
            {"data": {"repository": None}},
            {"data": {"repository": {}}},
        ]
        for bad in [
            None,
            {**item, "oid": OTHER},
            {**item, "associatedPullRequests": None},
            {**item, "associatedPullRequests": connection([None])},
            {**item, "associatedPullRequests": connection([{**pull(1), "state": "UNKNOWN"}])},
            {**item, "associatedPullRequests": connection([pull(2), pull(2, state="OPEN")])},
            {**item, "associatedPullRequests": connection([{**pull(1), "url": pull(2)["url"]}])},
            {**item, "associatedPullRequests": connection([{**pull(1), "baseRepository": None}])},
            {**item, "associatedPullRequests": {"nodes": [], "pageInfo": {}}},
            {**item, "associatedPullRequests": connection([], "surplus")},
        ]:
            cases.append({"data": {"repository": {"item0": bad}}})
        for answer in cases:
            with self.subTest(answer=answer):
                self.api(lambda *_: answer)
                with self.assertRaises(ValueError):
                    preview.associated_pulls("web", [SHA])

    def test_issue_missing_url_or_number_mismatch_is_an_error(self):
        for number, node in ((9, {}), (9, {"url": ""}), (9, {"url": "invalid"}), (10, issue(2))):
            with self.subTest(number=number, node=node):
                self.api(
                    lambda *_: {
                        "data": {
                            "repository": {
                                "item0": {
                                    "number": number,
                                    "closingIssuesReferences": connection([node]),
                                }
                            }
                        }
                    }
                )
                with self.assertRaises(ValueError):
                    preview.closing_issues("web", [9])

    def test_process_failures_and_truncated_json_are_not_empty_results(self):
        for error in (subprocess.TimeoutExpired("gh", 45), subprocess.CalledProcessError(1, "gh")):
            with (
                self.subTest(error=error),
                patch.object(preview.subprocess, "run", side_effect=error) as run,
                self.assertRaises(type(error)),
            ):
                preview.associated_pulls("web", [SHA])
            self.assertEqual(run.call_args.kwargs["timeout"], preview.REQUEST_TIMEOUT)
        with (
            patch.object(
                preview.subprocess,
                "run",
                return_value=subprocess.CompletedProcess(["gh"], 0, stdout='{"data":'),
            ),
            self.assertRaises(ValueError),
        ):
            preview.closing_issues("web", [1])

    def test_cursor_cycle_is_bounded(self):
        cursors = iter(("one", "two", "one"))
        gh = self.api(
            lambda *_: {
                "data": {
                    "repository": {
                        "item0": {
                            "oid": SHA,
                            "associatedPullRequests": connection([pull(4)], next(cursors)),
                        }
                    }
                }
            }
        )
        with self.assertRaises(ValueError):
            preview.associated_pulls("web", [SHA])
        self.assertEqual(gh.call_count, 3)

    def test_transport_failure_and_timeout_never_print_partial_preview(self):
        def run(*args):
            if "rev-parse" in args:
                return SHA if args[-1] == "HEAD" else "false"
            if "tag" in args:
                return ""
            if "show" in args:
                return "1.0.2"
            if "ls-tree" in args:
                return f"160000 commit {SHA} {args[-1]}"
            if "rev-list" in args:
                return SHA
            self.fail(args)

        for exc in (subprocess.TimeoutExpired("gh", 30), subprocess.CalledProcessError(1, "gh")):
            out = io.StringIO()
            with (
                self.subTest(exc=exc),
                patch.object(preview, "run", side_effect=run),
                patch.object(Path, "exists", return_value=True),
                patch.object(preview, "associated_pulls", side_effect=[[], exc]),
                redirect_stdout(out),
                self.assertRaises(subprocess.SubprocessError),
            ):
                preview.preview()
            self.assertEqual(out.getvalue(), "")

    def test_output_uses_original_state_and_issue_format(self):
        history = {
            ("rev-parse", "--is-shallow-repository"): "false",
            ("show", "HEAD:VERSION"): "1.2.3",
            ("tag", "--merged", "HEAD", "--sort=-version:refname"): "no-tag\nv1.2.2",
            ("rev-parse", "HEAD"): SHA,
        }

        def run(_, *args):
            if args[0] == "-C":
                if args[2] == "rev-list":
                    self.assertEqual(args[3], f"{OTHER}..{SHA}")
                    return SHA if args[1] == "web" else ""
                return "false"
            return history[args]

        def response(query, variables):
            if "associatedPullRequests" in query:
                return {
                    "data": {
                        "repository": {
                            "item0": {
                                "oid": SHA,
                                "associatedPullRequests": connection(
                                    [pull(4, state="CLOSED"), pull(2), pull(6, state="OPEN")]
                                ),
                            }
                        }
                    }
                }
            rows = {}
            for i, number in enumerate([2, 4, 6]):
                self.assertEqual(variables[f"id{i}"], number)
                rows[f"item{i}"] = {
                    "number": number,
                    "closingIssuesReferences": connection([issue(1)] if number == 2 else []),
                }
            return {"data": {"repository": rows}}

        def mocked(command, **kwargs):
            if command[0] == "git":
                self.assertEqual(command[-4:], ["merge-base", "--is-ancestor", OTHER, SHA])
                self.assertTrue(kwargs["check"])
                return subprocess.CompletedProcess(command, 0)
            body = json.loads(kwargs["input"])
            return subprocess.CompletedProcess(
                command, 0, stdout=json.dumps(response(body["query"], body["variables"]))
            )

        out = io.StringIO()
        with (
            patch.object(Path, "exists", return_value=True),
            patch.object(preview, "run", side_effect=run),
            patch.object(
                preview, "gitlink", side_effect=lambda ref, _: SHA if ref == "HEAD" else OTHER
            ),
            patch.object(preview.subprocess, "run", side_effect=mocked),
            redirect_stdout(out),
        ):
            preview.preview()
        lines = out.getvalue().splitlines()
        self.assertIn("比较基线 v1.2.2", lines)
        self.assertEqual(
            [line for line in lines if line.startswith("- https:")],
            [
                f"- {pull(2)['url']} (merged) · {issue(1)['url']}",
                f"- {pull(4)['url']} (closed) · 无关联关闭 issue",
                f"- {pull(6)['url']} (open) · 无关联关闭 issue",
            ],
        )
        self.assertEqual(lines.count("- 0 个新增提交，GitHub 未返回关联 PR。"), 2)


if __name__ == "__main__":
    unittest.main()
