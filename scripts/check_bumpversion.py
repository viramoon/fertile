"""Check the final GitHub PR merge tree, never a developer's submodule checkout."""

import argparse
import json
import os
from pathlib import Path
import re
import subprocess
import sys


MODULES = {"finance", "web", "frontend"}
RECORDS = {"VERSION", "RELEASES.md"}
LOCKS = (
    MODULES
    | RECORDS
    | {
        "contracts/finance.openapi.json",
        "contracts/web.openapi.json",
        "deploy/nautilus-wheel.json",
    }
)
# Only these lines may need to move atomically with a new component.
COMPANIONS = {
    "deploy/service.yaml": ("web", rb'(?m)^    migration_head: "[0-9]+"$'),
    "deploy/toolchain.env": ("finance", rb"(?m)^NAUTILUS_(?:COMMIT=[0-9a-f]{40}|TAG=v[0-9.]+)$"),
}


def git(*args: str) -> bytes:
    return subprocess.check_output(["git", *args])


def tree(rev: str) -> dict[str, tuple[bytes, bytes]]:
    entries = {}
    for row in git("ls-tree", "-r", "-z", rev).split(b"\0"):
        if row:
            meta, path = row.split(b"\t", 1)
            mode, _, oid = meta.split()
            entries[os.fsdecode(path)] = (mode, oid)
    return entries


def version(rev: str) -> tuple[int, ...]:
    data = git("show", f"{rev}:VERSION")
    if not re.fullmatch(rb"(?:0|[1-9][0-9]*)(?:\.(?:0|[1-9][0-9]*)){2}\n", data):
        raise ValueError("VERSION must contain one X.Y.Z line")
    return tuple(map(int, data.split(b".")))


def check_history(base: str) -> None:
    # The existing --check-record step checks the new heading and all three SHAs.
    previous = git("show", f"{base}:RELEASES.md").partition(b"\n## ")
    current = git("show", "HEAD:RELEASES.md").split(b"\n## ", 2)
    if (
        not previous[1]
        or len(current) != 3
        or current[0] != previous[0]
        or current[2].rstrip(b"\n") != previous[2].rstrip(b"\n")
    ):
        raise ValueError("regenerate RELEASES.md with exactly one entry above preserved history")


def check_companion(base: str, path: str, changed: set[str]) -> None:
    module, pattern = COMPANIONS[path]
    before = git("show", f"{base}:{path}")
    after = git("show", f"HEAD:{path}")

    # Preserve the key and surrounding bytes, including its position.
    def mask(data: bytes) -> tuple[bytes, int]:
        return re.subn(pattern, lambda m: re.split(rb"[:=]", m[0], 1)[0], data)

    if module not in changed or mask(before) != mask(after):
        raise ValueError(f"{path} may only update the matching {module} version fields")


def check(pr: dict) -> bool:
    base, head = pr["base"], pr["head"]
    parents = git("show", "-s", "--format=%P", "HEAD").decode().split()
    if parents != [base["sha"], head["sha"]]:
        raise ValueError("checkout must be the PR merge with the event base and head as parents")

    bump = bool(re.fullmatch(r"issue-[1-9][0-9]*-bumpversion", head["ref"]))
    if bump and (base["ref"] != "main" or head["repo"]["full_name"] != base["repo"]["full_name"]):
        raise ValueError("bumpversion requires a same-repository PR targeting main")
    return check_changes(parents[0], bump)


def check_changes(base: str, bump: bool | None = None) -> bool:
    """Validate a PR or the net change on main. A push has no PR branch name."""
    old, new = tree(base), tree("HEAD")
    changed = {name for name in old.keys() | new.keys() if old.get(name) != new.get(name)}
    for entries in (old, new):
        if {name for name, (mode, _) in entries.items() if mode == b"160000"} != MODULES:
            raise ValueError("expected exactly the finance, web and frontend gitlinks")
    protected = sorted(changed & LOCKS)
    if bump is None:
        bump = bool(RECORDS & changed)
    if not bump:
        if protected:
            raise ValueError(
                f"ordinary PR changes {', '.join(protected)}. Restore the locked combination. "
                "Test candidates separately and use an approved issue-<n>-bumpversion PR."
            )
        print("Ordinary PR preserves all component and release locks.")
        return False

    if not RECORDS <= changed:
        raise ValueError("bumpversion must change VERSION and RELEASES.md together")
    for path in sorted(changed - MODULES):
        if new.get(path, (None,))[0] != b"100644":
            raise ValueError(f"expected a regular non-executable file: {path!r}")
        if path in COMPANIONS:
            check_companion(base, path, changed)
        elif path not in LOCKS and not (
            path in {"README.md", "contracts/README.md"}
            or (path.startswith(("docs/", "deploy/")) and path.endswith(".md"))
        ):
            raise ValueError(f"unrelated path in bumpversion PR: {path!r}")
    if version("HEAD") <= version(base):
        raise ValueError("VERSION must increase relative to the target branch")
    tag = "v" + ".".join(map(str, version("HEAD")))
    if git("tag", "--list", tag):
        raise ValueError("version tag already exists")
    check_history(base)
    print("bumpversion scope verified. Exact pins and release record still require validation.")
    return True


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--event", type=Path, required=True)
    args = parser.parse_args()
    try:
        check(json.loads(args.event.read_text(encoding="utf-8"))["pull_request"])
    except (KeyError, TypeError, ValueError, OSError, subprocess.CalledProcessError) as exc:
        sys.exit(f"bumpversion: {exc}")
