"""Exercise the PR gate with isolated commits and GitHub-style merge parents."""

from pathlib import Path
import json
import subprocess
import sys
import tempfile
import unittest


ROOT = Path(__file__).resolve().parents[1]
GATE = ROOT / "scripts/check_bumpversion.py"
RELEASE = "issue-42-bumpversion"
NORMAL = "issue-42-ordinary"
MODULES = ("finance", "web", "frontend")
HEADER = "# 发布记录\n\n由 `scripts/release.sh --write` 生成。版本标签只在总仓创建，组件由完整提交号锁定。\n\n"


class LockPolicy(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.git("init", "-q", "-b", "main")
        self.git("config", "user.email", "fixture@example.org")
        self.git("config", "user.name", "Fixture")
        self.git("config", "commit.gpgSign", "false")
        self.first = self.commit()
        self.next = self.commit(self.first)
        for name in MODULES:
            self.pin(name, self.first)
        self.put("VERSION", "1.0.9\n")
        self.put("RELEASES.md", HEADER + "## v1.0.9\n\nprior entry\n")
        self.put("deploy/service.yaml", '    migration_head: "100"\nother: fixed\n')
        self.put(
            "deploy/toolchain.env", "NAUTILUS_COMMIT=" + self.first + "\nOTHER=1\n"
        )
        self.base = self.commit(self.next)
        self.git("update-ref", "HEAD", self.base)

    def git(self, *args):
        return subprocess.check_output(["git", *args], cwd=self.root, text=True).strip()

    def put(self, name, data):
        path = self.root / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(data, encoding="utf-8")
        self.git("add", "--", name)

    def pin(self, name, sha):
        self.git("update-index", "--add", "--cacheinfo", f"160000,{sha},{name}")

    def commit(self, *parents):
        args = [arg for sha in parents for arg in ("-p", sha)]
        return self.git("commit-tree", self.git("write-tree"), *args, "-m", "fixture")

    def prepare(self, version="1.0.10", history="prior entry"):
        self.put("VERSION", version + "\n")
        lines = [
            f"### {name} · `{self.git('rev-parse', ':' + name)}`" for name in MODULES
        ]
        entry = "\n".join(lines)
        self.put(
            "RELEASES.md",
            f"{HEADER}## v{version}\n\n{entry}\n\n## v1.0.9\n\n{history}\n",
        )

    def check(
        self,
        ref=NORMAL,
        error=None,
        *,
        source="owner/fertile",
        target="main",
        base=None,
        head=None,
        previous=None,
    ):
        tip = self.commit(previous or self.base)
        merge = self.commit(self.base, tip)
        self.git("update-ref", "HEAD", merge)
        pr = {
            "base": {
                "ref": target,
                "sha": base or self.base,
                "repo": {"full_name": "owner/fertile"},
            },
            "head": {"ref": ref, "sha": head or tip, "repo": {"full_name": source}},
        }
        event = self.root / "event.json"
        event.write_text(json.dumps({"pull_request": pr}), encoding="utf-8")
        result = subprocess.run(
            [sys.executable, "-I", "-B", GATE, "--event", event],
            cwd=self.root,
            capture_output=True,
            text=True,
        )
        if error:
            self.assertNotEqual(result.returncode, 0)
            self.assertIn(error, result.stderr)
        else:
            self.assertEqual(result.returncode, 0, result.stderr)

    def test_ordinary_pr_needs_no_checkout_or_new_pin(self):
        self.put("scripts/feature.py", "pass\n")
        self.check()
        # A separate candidate can use new gitlinks without affecting this PR tree.
        self.pin("finance", self.next)
        candidate = self.commit(self.base)
        self.assertEqual(self.git("rev-parse", candidate + ":finance"), self.next)
        self.assertEqual(self.git("rev-parse", "HEAD:finance"), self.first)
        self.assertEqual(self.git("rev-parse", "main:finance"), self.first)

    def test_ordinary_pr_rejects_each_lock(self):
        for name in (
            *MODULES,
            "VERSION",
            "RELEASES.md",
            "contracts/finance.openapi.json",
            "contracts/web.openapi.json",
            "deploy/nautilus-wheel.json",
        ):
            with self.subTest(name=name):
                self.git("read-tree", self.base)
                if name in MODULES:
                    self.pin(name, self.next)
                else:
                    self.put(name, "changed\n")
                self.check(error="ordinary PR changes " + name)

    def test_exact_set_and_types_of_gitlinks(self):
        self.git("update-index", "--force-remove", "web")
        self.check(error="expected exactly")
        self.put("web", "file\n")
        self.check(error="expected exactly")
        self.git("read-tree", self.base)
        self.pin("extra", self.next)
        self.check(error="expected exactly")

    def test_wrong_merge_parents(self):
        self.check(error="event base and head", base=self.first)
        self.check(error="event base and head", head=self.first)

    def test_branch_alone_does_not_authorize_release(self):
        self.pin("web", self.next)
        self.check(RELEASE, "together")
        self.put("VERSION", "1.0.10\n")
        self.check(RELEASE, "together")
        self.prepare()
        self.check(RELEASE, "same-repository", source="other/fertile")
        self.check(RELEASE, "targeting main", target="staging")
        for ref in ("issue-0-bumpversion", "issue-42-bumpversion-fix", NORMAL):
            self.check(ref, "ordinary PR")

    def test_version_must_advance_and_keep_history(self):
        for version in ("1.0.8", "1.0.09", "1.0.9", "2.0"):
            with self.subTest(version=version):
                self.prepare(version)
                self.check(RELEASE, "VERSION")
        self.prepare(history="rewritten")
        self.check(RELEASE, "preserved history")

    def test_version_only_release_and_separate_record_check(self):
        self.prepare()
        self.check(RELEASE)
        self.record_check(True)
        self.pin("frontend", self.next)
        self.check(RELEASE)
        self.record_check(False)

    def record_check(self, expected):
        result = subprocess.run(
            [
                sys.executable,
                "-B",
                ROOT / "scripts/release-preview.py",
                "--check-record",
            ],
            cwd=self.root,
            capture_output=True,
            text=True,
        )
        self.assertEqual(result.returncode == 0, expected, result.stderr)
        if not expected:
            self.assertIn("does not match committed gitlinks", result.stderr)

    def test_complete_release_in_several_commits(self):
        for name in MODULES:
            self.pin(name, self.next)
        self.put("contracts/web.openapi.json", "{}\n")
        self.put("deploy/nautilus-wheel.json", "{}\n")
        self.put("deploy/service.yaml", '    migration_head: "200"\nother: fixed\n')
        self.put("deploy/toolchain.env", "NAUTILUS_COMMIT=" + self.next + "\nOTHER=1\n")
        locks = self.commit(self.base)
        self.prepare()
        self.check(RELEASE, previous=locks)
        self.record_check(True)

    def test_unrelated_code_and_file_modes_are_rejected(self):
        self.prepare()
        self.git("update-index", "--chmod=+x", "VERSION")
        self.check(RELEASE, "regular non-executable")
        self.git("update-index", "--chmod=-x", "VERSION")
        self.put("scripts/feature.py", "pass\n")
        self.check(RELEASE, "unrelated path")

    def test_only_linked_metadata_may_change(self):
        self.prepare()
        self.put("deploy/service.yaml", '    migration_head: "200"\nother: fixed\n')
        self.check(RELEASE, "matching web")
        self.pin("web", self.next)
        self.put("deploy/service.yaml", '    migration_head: "200"\nother: changed\n')
        self.check(RELEASE, "matching web")
        self.git("read-tree", self.base)
        self.pin("finance", self.next)
        self.prepare()
        self.put("deploy/toolchain.env", "NAUTILUS_COMMIT=" + self.next + "\nOTHER=2\n")
        self.check(RELEASE, "matching finance")


if __name__ == "__main__":
    unittest.main()
