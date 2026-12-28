"""Exercise the docs workflow's PR check against isolated Git merge trees."""

import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest


CHECK = Path(__file__).resolve().parents[1] / "scripts/check_docs_pr.py"
VALID = "Closes #24\n\n## 测试结果\n\n通过"


class DocsPrTest(unittest.TestCase):
    def git(self, *args):
        return subprocess.check_output(["git", *args], cwd=self.root, text=True).strip()

    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.git("init", "-q")
        self.git("config", "user.name", "Synthetic")
        self.git("config", "user.email", "synthetic@example.invalid")
        (self.root / "existing.py").write_text("pass")
        self.git("add", ".")
        self.git("commit", "-qm", "baseline")
        self.base = self.git("rev-parse", "HEAD")

    def merge(self):
        self.git("add", "-A")
        tree = self.git("write-tree")
        tip = self.git("commit-tree", tree, "-p", self.base, "-m", "task")
        head = self.git("commit-tree", tree, "-p", self.base, "-p", tip, "-m", "merge")
        self.git("update-ref", "HEAD", head)

    def check(self, error=None, *, ref="issue-24-init", body=VALID, base=None):
        result = subprocess.run(
            [sys.executable, "-B", CHECK],
            env=dict(
                os.environ,
                TRUSTED_TARGET="true",
                HEAD_REF=ref,
                PR_BODY=body,
                BASE_SHA=self.base if base is None else base,
            ),
            cwd=self.root,
            text=True,
            capture_output=True,
        )
        if error is None:
            self.assertEqual(result.returncode, 0, result.stderr)
        else:
            self.assertNotEqual(result.returncode, 0)
            self.assertIn(error, result.stderr)

    def test_only_changed_paths_are_scoped_and_base_must_be_exact(self):
        for name in ("说明.md", "a.yaml", "b.yml", "VERSION", ".gitmodules"):
            (self.root / name).write_text("# example")
        self.merge()
        for number in (1, 24):
            self.check(ref=f"issue-{number}-init")
        for base in ("", self.base[:10], self.git("rev-parse", "HEAD^2")):
            self.check("基准", base=base)

    def test_reviewed_gitlink_uses_the_base_plan_and_only_regular_companions(self):
        branch = "issue-24-finance-batch-gitlink"
        body = "Refs #24\n测试结果"
        path = self.root / ".github/gitlink-approval.json"
        path.parent.mkdir()
        plan = {
            "branch": branch,
            "label": "F",
            "issue": 24,
            "module": "finance",
            "old": "a" * 40,
            "new": "b" * 40,
            "paths": ["notes.md"],
        }
        path.write_text(json.dumps(plan))
        self.git("add", ".github")
        self.git(
            "update-index", "--add", "--cacheinfo", f"160000,{plan['old']},finance"
        )
        self.git("commit", "-qm", "reviewed baseline")
        self.base = self.git("rev-parse", "HEAD")
        (self.root / "finance").mkdir()
        self.git("update-index", "--cacheinfo", f"160000,{plan['new']},finance")
        notes = self.root / "notes.md"
        notes.write_text("test")
        self.merge()
        self.check(ref=branch, body=body)
        self.check("缺少 Refs #24", ref=branch, body=VALID)
        notes.chmod(0o755)
        self.merge()
        self.check("变更超出允许路径", ref=branch, body=body)

    def test_code_in_init_and_missing_metadata_on_other_branches(self):
        (self.root / "new.py").write_text("pass")
        self.merge()
        for number in (1, 24):
            self.check("初始化范围", ref=f"issue-{number}-init")
        self.check(ref="issue-24-update")
        self.check("来源分支", ref="")
        self.check("Closes", ref="issue-24-update", body="Refs #24\n测试结果")
        self.check("测试结果", ref="issue-24-update", body="Closes #24")

    def test_root_exceptions_do_not_apply_in_subdirectories(self):
        (self.root / "other").mkdir()
        (self.root / "other/VERSION").write_text("example")
        self.merge()
        self.check("初始化范围外文件: other/VERSION")

    def test_renaming_code_to_a_document_cannot_hide_the_deleted_path(self):
        (self.root / "existing.py").rename(self.root / "new.md")
        self.merge()
        self.check("初始化范围外文件: existing.py")

    def test_symlink_named_as_markdown_is_not_a_document(self):
        (self.root / "new.md").symlink_to("existing.py")
        self.merge()
        self.check("初始化范围")

    def test_executable_yaml_is_not_a_document(self):
        path = self.root / "new.yml"
        path.write_text("example")
        path.chmod(0o755)
        self.merge()
        self.check("初始化范围")

    def test_gitlink_named_as_markdown_is_not_a_document(self):
        self.git("update-index", "--add", "--cacheinfo", f"160000,{self.base},new.md")
        (self.root / "new.md").mkdir()
        self.merge()
        self.check("初始化范围")


if __name__ == "__main__":
    unittest.main()
