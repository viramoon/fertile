"""Check PR metadata, documentation initialization and pre-reviewed gitlink changes."""

from dataclasses import dataclass
import json
import os
from pathlib import PurePosixPath
import re
import subprocess


APPROVAL = ".github/gitlink-approval.json"
SHA = re.compile(r"[0-9a-f]{40}")
CLOSING = re.compile(
    r"\b(?:close[sd]?|fix(?:es|ed)?|resolve[sd]?)\s*:?\s*"
    r"(?:(?:[\w.-]+/[\w.-]+)?#|https?://github\.com/[\w.-]+/[\w.-]+/issues/)\d+\b",
    re.IGNORECASE,
)


@dataclass(frozen=True)
class Approval:
    branch: str
    label: str
    issue: int
    module: str
    old: str
    new: str
    paths: list[str]


def git(*args: str) -> str:
    return subprocess.check_output(["git", *args]).decode()


def reviewed_change(head_ref: str) -> Approval | None:
    # Never read an approval from the PR's working tree, body or second parent.
    entry = git("ls-tree", "HEAD^1", "--", APPROVAL)
    if not entry:
        return None
    if not entry.startswith("100644 blob "):
        raise ValueError("gitlink 审批清单必须是普通文件")
    plan = Approval(**json.loads(git("show", f"HEAD^1:{APPROVAL}")))
    if plan.branch != head_ref:
        return None
    if (
        type(plan.issue) is not int
        or plan.issue <= 0
        or plan.module not in {"finance", "web", "frontend"}
        or not SHA.fullmatch(plan.old)
        or not SHA.fullmatch(plan.new)
        or plan.old == plan.new
        or not isinstance(plan.paths, list)
        or APPROVAL in plan.paths
    ):
        raise ValueError("gitlink 审批清单不符")
    return plan


def changes(base: str, label: str) -> dict[str, str]:
    if not SHA.fullmatch(base):
        raise ValueError(f"{label}缺少基准提交")
    if git("rev-parse", "HEAD^1").strip() != base:
        raise ValueError(f"{label}基准与检出提交不符")

    # Treat renames as delete + add and inspect both modes, even for submodules.
    raw = git(
        "diff-tree",
        "--no-commit-id",
        "--raw",
        "--no-abbrev",
        "--no-renames",
        "--ignore-submodules=none",
        "-r",
        "-z",
        base,
        "HEAD",
        "--",
    ).split("\0")[:-1]
    return dict(zip(raw[1::2], raw[::2], strict=True))


def regular_file(meta: str) -> bool:
    return set(meta[1:].split()[:2]) <= {"000000", "100644"}


def check_gitlink(plan: Approval, body: str, base: str) -> None:
    label = f"{plan.label} PR "
    if not re.search(rf"^Refs[ \t]+#{plan.issue}[ \t]*$", body, re.IGNORECASE | re.MULTILINE):
        raise ValueError(f"{label}描述缺少 Refs #{plan.issue}")
    if CLOSING.search(body):
        raise ValueError(f"{label}只引用 issue")
    diff = changes(base, label)
    if diff.pop(plan.module, None) != f":160000 160000 {plan.old} {plan.new} M":
        raise ValueError(f"{label}的 {plan.module} gitlink 不符")
    for path, meta in diff.items():
        if path not in plan.paths or not regular_file(meta):
            raise ValueError(f"{label}变更超出允许路径")


def check_pr(head_ref: str, body: str, base: str, trusted_target: bool) -> None:
    if not head_ref:
        raise ValueError("缺少 PR 来源分支")
    if trusted_target and head_ref.endswith("-gitlink") and (plan := reviewed_change(head_ref)):
        check_gitlink(plan, body, base)
    elif not re.search(r"\bCloses\s+#[1-9][0-9]*\b", body, re.IGNORECASE):
        raise ValueError("PR 描述缺少 Closes #<号>")
    if "测试结果" not in body:
        raise ValueError("PR 描述缺少测试结果")
    if re.fullmatch(r"issue-[1-9][0-9]*-init", head_ref):
        for path, meta in changes(base, "初始化 PR ").items():
            allowed = path in {"VERSION", ".gitmodules"} or PurePosixPath(path).suffix in {
                ".md",
                ".yaml",
                ".yml",
            }
            if not allowed or not regular_file(meta):
                raise ValueError(f"初始化范围外文件: {path}")


if __name__ == "__main__":
    check_pr(
        os.environ.get("HEAD_REF", ""),
        os.environ.get("PR_BODY", "").replace("\r\n", "\n"),
        os.environ.get("BASE_SHA", ""),
        os.environ.get("TRUSTED_TARGET") == "true",
    )
