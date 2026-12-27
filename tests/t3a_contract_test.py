"""Check the PR gate and the quality response schema at the locked web revision."""

import json
import os
from pathlib import Path
import shlex
import subprocess
import sys
import tempfile
import unittest
import venv

from data_policy_workflows_test import ROOT, step_script


W2A = "9132c5dc2e40f94d96151fbcc2989abbbb53d778"
QUALITY_GAPS = "/api/v1/quality/gaps"
WATERMARK_FIELDS = {"local_durable", "projected", "remote_verified", "source_latest"}
OBSERVATION_FIELDS = {"channel", "instrument_id", "epoch", "seq", "exchange_ts", "receive_ts"}


def write_python_launcher(directory, executable):
    launcher = directory / "python"
    # Run Python from its original path so it finds the virtualenv's pyvenv.cfg.
    launcher.write_text(f'#!/bin/sh\nexec {shlex.quote(str(executable))} "$@"\n', encoding="utf-8")
    launcher.chmod(0o700)
    return launcher


def resolve(document, schema):
    if "$ref" in schema:
        prefix = "#/components/schemas/"
        reference = schema["$ref"]
        if not reference.startswith(prefix):
            raise ValueError(f"expected a local schema reference, got {reference}")
        return document["components"]["schemas"][reference.removeprefix(prefix)]
    return schema


def response_schema(document, path):
    response = document["paths"][path]["get"]["responses"]["200"]
    return resolve(document, response["content"]["application/json"]["schema"])


def nullable_schema(document, schema):
    options = schema["oneOf"]
    non_null = [option for option in options if option.get("type") != "null"]
    if len(options) != 2 or len(non_null) != 1:
        raise ValueError("expected one null schema and one value schema")
    return resolve(document, non_null[0])


def quality_watermarks(document):
    page = response_schema(document, QUALITY_GAPS)
    coverage = resolve(document, page["properties"]["coverage"]["items"])
    return nullable_schema(document, coverage["properties"]["watermarks"])


class T3aContractTests(unittest.TestCase):
    def test_docs_pr_gate_rejects_refs_only(self):
        script = step_script("docs-check", "docs", "检查文档与 PR 描述")
        details = "Refs #44\n\n## 测试结果\n合成检查。"
        with tempfile.TemporaryDirectory() as directory:
            write_python_launcher(Path(directory), sys.executable)
            env = {**os.environ, "PATH": f"{directory}:{os.environ['PATH']}",
                   "HEAD_REF": "issue-44-contracts-gitlinks-e2e"}
            for body, expected in ((details, 1), (f"Closes #53\n{details}", 0)):
                with self.subTest(expected=expected):
                    result = subprocess.run(
                        ["bash", "-e", "-o", "pipefail", "-c", script], cwd=ROOT,
                        env={**env, "PR_BODY": body}, capture_output=True, text=True, timeout=15,
                    )
                    self.assertEqual(result.returncode, expected, result.stderr)
                    if expected:
                        self.assertIn("PR 描述缺少 Closes #<号>", result.stderr)

    def test_docs_pr_gate_limits_refs_only_to_the_exact_w17_update(self):
        script = step_script("docs-check", "docs", "检查文档与 PR 描述")
        body = "Refs #44\n\n## 测试结果\n合成检查。"
        old = "87283ffa99ad36d1d57bdd44867741bc23eab247"
        new = "9bab40608606489b3ef2ffaaab05e496d2fc3f3d"
        with tempfile.TemporaryDirectory() as directory:
            directory = Path(directory)
            write_python_launcher(directory, sys.executable)
            checkout = directory / "checkout"
            subprocess.run(["git", "clone", "--quiet", "--no-hardlinks", str(ROOT), str(checkout)],
                           check=True, capture_output=True, text=True, timeout=15)

            def git(*args):
                return subprocess.run(
                    ["git", "-c", "user.name=Synthetic Test", "-c", "user.email=test@example.invalid",
                     "-c", "commit.gpgsign=false", *args], cwd=checkout,
                    check=True, capture_output=True, text=True, timeout=15,
                ).stdout.strip()

            original = git("rev-parse", "HEAD")

            # Recreate the prior, independently reviewed W17 scope in the synthetic base only.
            approval = ".github/gitlink-approval.json"
            plan = {
                "branch": "issue-44-web-w17-gitlink", "label": "W17", "issue": 44, "module": "web",
                "old": old, "new": new,
                "paths": [".github/workflows/docs-check.yml", "tests/t3a_contract_test.py", "contracts/README.md"],
            }

            def synthetic_merge(prior, target, *, mode="160000", extra="contracts/README.md", reviewed=True):
                git("reset", "--hard", original)
                git("update-index", "--cacheinfo", f"160000,{prior},web")
                (checkout / approval).write_text(json.dumps(plan), encoding="utf-8")
                if reviewed:
                    git("add", "--", approval)
                base = git("commit-tree", git("write-tree"), "-p", original, "-m", "Synthetic base")
                git("update-index", "--cacheinfo", f"{mode},{target},web")
                path = checkout / extra
                path.write_text(path.read_text(encoding="utf-8") + "\n", encoding="utf-8")
                git("add", "--", extra, approval)
                tree = git("write-tree")
                tip = git("commit-tree", tree, "-p", base, "-m", "Synthetic change")
                merge = git("commit-tree", tree, "-p", base, "-p", tip, "-m", "Synthetic merge")
                git("reset", "--hard", merge)
                return base

            def check(base, description, expected_error=None, *, trusted="true", branch=plan["branch"]):
                env = {**os.environ, "PATH": f"{directory}:{os.environ['PATH']}",
                       "HEAD_REF": branch, "BASE_SHA": base, "PR_BODY": description, "TRUSTED_TARGET": trusted}
                result = subprocess.run(["bash", "-e", "-o", "pipefail", "-c", script], cwd=checkout,
                                        env=env, capture_output=True, text=True, timeout=15)
                self.assertEqual(result.returncode, int(expected_error is not None), result.stderr)
                if expected_error is not None:
                    self.assertIn(expected_error, result.stderr)

            base = synthetic_merge(old, new)
            check(base, body)
            check(base, body.replace("#44", "#45"), "缺少 Refs #44")
            check(base, f"{body}\nFixes viramoon/fertile#44", "W17 PR 只引用 issue")
            check(base, "Refs #44", "PR 描述缺少测试结果")
            check(original, body, "W17 PR 基准与检出提交不符")
            check(base[:7], body, "W17 PR 缺少基准提交")
            for closer in ("Closes #44", "fix: #44", "ReSoLvEd owner/repo#44",
                           "Fixes https://github.com/viramoon/fertile/issues/44"):
                check(base, f"{body}\n{closer}", "W17 PR 只引用 issue")
            check(base, body, "PR 描述缺少 Closes", trusted="false")
            check(base, body, "PR 描述缺少 Closes", branch="issue-44-other-gitlink")
            check(synthetic_merge(old, new, reviewed=False), body, "PR 描述缺少 Closes")
            check(synthetic_merge(old, new, extra=approval), body, "W17 PR 变更超出允许路径")
            check(synthetic_merge(old, "1" * 40), body, "W17 PR 的 web gitlink 不符")
            check(synthetic_merge("2" * 40, new), body, "W17 PR 的 web gitlink 不符")
            check(synthetic_merge(new, old), body, "W17 PR 的 web gitlink 不符")
            blob = git("rev-parse", "HEAD:README.md")
            check(synthetic_merge(old, blob, mode="100644"), body, "W17 PR 的 web gitlink 不符")
            check(synthetic_merge(old, new, extra="README.md"), body, "W17 PR 变更超出允许路径")

    def test_docs_python_launcher_preserves_virtualenv(self):
        with tempfile.TemporaryDirectory() as directory:
            directory = Path(directory)
            virtualenv = directory / "docs venv"
            venv.create(virtualenv, symlinks=True)
            launcher = write_python_launcher(directory, virtualenv / "bin/python")
            result = subprocess.run([launcher, "-s", "-c", "import sys; print(sys.prefix)"],
                                    check=True, capture_output=True, text=True, timeout=15)
            self.assertEqual(Path(result.stdout.strip()).resolve(), virtualenv.resolve())

    def assert_quality_response_shape(self, document):
        # web/tests/quality_publish.rs also exercises the router with a synthetic
        # F3 report, including an exact projected position above 2**53.
        schema = quality_watermarks(document)
        properties = schema["properties"]
        self.assertEqual(set(properties), WATERMARK_FIELDS, "quality watermarks response fields")
        self.assertEqual(set(schema["required"]), {"local_durable", "projected"})
        for field in ("local_durable", "projected"):
            self.assertEqual(resolve(document, properties[field])["type"], "string")
        self.assertEqual(nullable_schema(document, properties["remote_verified"])["type"], "string")
        source = nullable_schema(document, properties["source_latest"])
        self.assertEqual(set(source["properties"]), OBSERVATION_FIELDS)
        self.assertEqual(set(source["required"]), OBSERVATION_FIELDS - {"exchange_ts"})
        for field in ("epoch", "seq", "receive_ts"):
            self.assertEqual(resolve(document, source["properties"][field])["type"], "string")
        self.assertEqual(nullable_schema(document, source["properties"]["exchange_ts"])["type"], "string")

    def test_quality_schema_collision_is_limited_to_the_w2a_pin(self):
        document = json.loads((ROOT / "contracts/web.openapi.json").read_text())
        pin = subprocess.check_output(["git", "rev-parse", "HEAD:web"], cwd=ROOT, text=True).strip()
        if pin != W2A:
            self.assert_quality_response_shape(document)
            return

        baseline = json.loads((ROOT / "frontend/openapi/web.openapi.json").read_text())
        self.assert_quality_response_shape(baseline)
        with self.assertRaisesRegex(AssertionError, "quality watermarks response fields"):
            self.assert_quality_response_shape(document)
        schema = quality_watermarks(document)
        self.assertEqual(schema, response_schema(document, "/api/v1/market/watermarks"))
        self.assertEqual(set(schema["required"]), {"access", "as_of", "watermarks"})
        upstream = resolve(document, schema["properties"]["watermarks"])
        source = nullable_schema(document, upstream["properties"]["source_latest"])
        self.assertEqual(set(source["required"]), OBSERVATION_FIELDS)
        print(f"W6 pending: web {pin} exports finance watermarks for {QUALITY_GAPS}", flush=True)


if __name__ == "__main__":
    unittest.main()
