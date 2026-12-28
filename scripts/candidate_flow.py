"""Route only verified release merges. The control checkout is always trusted main."""

import json
import os
from pathlib import Path
import re
import subprocess
import sys
from urllib.parse import quote

sys.path.insert(0, str(Path(__file__).resolve().parent))
from check_bumpversion import COMPANIONS, LOCKS, check_changes
from release_control import REPOSITORY, VERSION
from release_identity import COMMIT, require

WORKFLOW = "candidate-acceptance.yml"
BUMP = re.compile(r"issue-[1-9][0-9]*-bumpversion")
FROZEN = (
    ".github/",
    ".githooks/",
    ".gitmodules",
    "tests/production-host.",
    "tests/production-host-builder.Dockerfile",
    "tests/production-guest.sh",
    "tests/candidate-audit",
    "tests/candidate_audit",
    "scripts/validate-candidate",
    "scripts/build-release.sh",
    "scripts/data-guard",
    "scripts/check-submodules",
    "scripts/candidate_",
    "scripts/release",
    "scripts/verify_candidate",
    "scripts/check_bumpversion",
    "scripts/ci_impact",
    "scripts/approved_wheels",
    "scripts/observe_candidate",
)


def git(*args):
    return subprocess.check_output(["git", *args], text=True, timeout=120).strip()


def api(endpoint, data=None, *, method="POST"):
    command = ["gh", "api", f"repos/{REPOSITORY}/{endpoint}"]
    if data is not None:
        command.extend(["--method", method, "--input", "-"])
    content = subprocess.check_output(
        command, input=json.dumps(data) if data is not None else None, text=True, timeout=90
    )
    return json.loads(content) if content.strip() else {}


def output(**fields):
    with open(os.environ["GITHUB_OUTPUT"], "a", encoding="utf-8") as stream:
        for key, value in fields.items():
            require("\n" not in str(value) and "\r" not in str(value), "invalid output")
            print(f"{key}={value}", file=stream)


def branch_for(tag):
    require(
        tag.isascii() and VERSION.fullmatch(tag) and tag != "v1.0.0", "invalid candidate version"
    )
    return "release/" + tag[1:]


def merged(sha, base):
    require(COMMIT.fullmatch(sha), "invalid merge")
    records = api(f"commits/{sha}/pulls?per_page=100")
    if base.startswith("release/") and not any(
        pr["merged_at"] and pr["merge_commit_sha"] == sha and pr["base"]["ref"] == base
        for pr in records
    ):
        # The commit association endpoint can return only open PRs off the default branch.
        records = api(f"pulls?state=closed&base={quote(base, safe='')}&per_page=100")
    matches = [
        row
        for row in records
        if row["merged_at"]
        and row["merge_commit_sha"] == sha
        and row["base"]["ref"] == base
        and row["base"]["repo"]["full_name"] == REPOSITORY
        and row["head"]["repo"]
        and row["head"]["repo"]["full_name"] == REPOSITORY
    ]
    require(len(matches) == 1, f"expected one merged local PR into {base} for {sha}")
    return matches[0]


def fix_paths(paths):
    require(
        paths
        and not any(
            path in LOCKS or path in COMPANIONS or path.startswith(FROZEN) for path in paths
        ),
        "candidate fix changes a release lock or privileged workflow",
    )


def changed(before, after):
    raw = subprocess.check_output(
        ["git", "diff", "--name-only", "--no-renames", "-z", before, after]
    )
    return [os.fsdecode(path) for path in raw.split(b"\0") if path]


def origin(tag, sha):
    branch = branch_for(tag)
    require(COMMIT.fullmatch(sha) and git("show", f"{sha}:VERSION") == tag[1:], "wrong version")
    start = git("log", "-1", "--first-parent", "--format=%H", sha, "--", "VERSION")
    require(COMMIT.fullmatch(start), "missing version preparation")
    git("merge-base", "--is-ancestor", start, "origin/main")
    git("cat-file", "-e", f"{start}:.github/workflows/{WORKFLOW}")
    pr = merged(start, "main")
    require(BUMP.fullmatch(pr["head"]["ref"]), "version did not originate in a bumpversion PR")
    labels = api(f"issues/{pr['number']}/labels?per_page=100")
    require(
        len(labels) < 100 and not any(label["name"] == "release-abandoned" for label in labels),
        "candidate abandoned or incomplete label evidence",
    )
    for fix in git("rev-list", "--reverse", "--first-parent", f"{start}..{sha}").splitlines():
        patch = merged(fix, branch)
        require(
            re.fullmatch(r"issue-[1-9][0-9]*-.+", patch["head"]["ref"])
            and not BUMP.fullmatch(patch["head"]["ref"]),
            "unapproved fix branch",
        )
        fix_paths(changed(fix + "^1", fix))
    return start, pr["number"]


def current(tag, sha, run_id=None):
    branch = branch_for(tag)
    info = api("branches/" + quote(branch, safe=""))
    require(
        info["protected"] is True and info["name"] == branch and info["commit"]["sha"] == sha,
        "branch unprotected or candidate superseded",
    )
    if run_id:
        query = f"actions/workflows/{WORKFLOW}/runs?branch={quote(branch, safe='')}&event=workflow_dispatch&per_page=1"
        runs = api(query)["workflow_runs"]
        require(
            len(runs) == 1
            and runs[0]["id"] == int(run_id)
            and runs[0]["head_sha"] == sha
            and runs[0]["run_attempt"] == 1,
            "only the latest complete dispatch may be used",
        )
    return origin(tag, sha)


def ref(kind, name):
    full = f"refs/{kind}/{name}"
    matches = api(f"git/matching-refs/{kind}/{name}")
    return next((row["object"] for row in matches if row["ref"] == full), None)


def dispatch(tag, sha, *, create=False, manual=False):
    branch = branch_for(tag)
    require(not ref("tags", tag), "version already tagged")
    start, number = origin(tag, sha)
    if create:
        require(start == sha, "expected original main merge")
        existing = ref("heads", branch)
        if existing is None:
            api("git/refs", {"ref": "refs/heads/" + branch, "sha": sha})
        elif existing["sha"] != sha:
            git("merge-base", "--is-ancestor", sha, existing["sha"])
            print("Already advanced. Keeping the newer candidate.")
            return
    current(tag, sha)
    if not manual:
        query = (
            f"actions/workflows/{WORKFLOW}/runs?head_sha={sha}&event=workflow_dispatch&per_page=100"
        )
        if any(r["head_branch"] == branch for r in api(query)["workflow_runs"]):
            print("Already dispatched. Revalidate with a new authorized dispatch.")
            return
    # GITHUB_TOKEN pushes are not workflow triggers. A workflow_dispatch is.
    api(
        "actions/workflows/" + WORKFLOW + "/dispatches",
        {"ref": branch, "inputs": {"candidate": sha, "preparation": str(number)}},
    )
    print(f"Dispatched {branch} at {sha}, preparation PR #{number}")


def route(payload, event, actor):
    manual = event == "workflow_dispatch"
    if manual:
        require(
            actor == REPOSITORY.split("/")[0] and os.environ["GITHUB_REF"] == "refs/heads/main",
            "only the owner may request revalidation from main",
        )
        tag = payload["inputs"]["tag"]
        branch = branch_for(tag)
        sha = api("branches/" + quote(branch, safe=""))["commit"]["sha"]
        require(sha == payload["inputs"]["candidate"], "manual request is stale")
        dispatch(tag, sha, manual=True)
        return
    require(event == "push", "unsupported router event")
    sha, before, target = payload["after"], payload["before"], payload["ref"]
    require(
        COMMIT.fullmatch(sha)
        and sha == os.environ["GITHUB_SHA"]
        and COMMIT.fullmatch(before)
        and before != "0" * 40
        and not payload.get("forced"),
        "not a fast-forward merge",
    )
    git("merge-base", "--is-ancestor", before, sha)
    is_main = target == "refs/heads/main"
    if is_main and "VERSION" not in changed(before, sha):
        print("Ordinary main push, no production run.")
        return
    tag = "v" + git("show", sha + ":VERSION")
    branch = branch_for(tag)
    require(is_main or target == "refs/heads/" + branch, "release branch version mismatch")
    require(git("rev-parse", sha + "^1") == before, "one merge per release event required")
    if is_main:
        # Validate the actual integrated tree, not a later main checkout.
        check_changes(before, True)
    else:
        fix_paths(changed(before, sha))
    dispatch(tag, sha, create=is_main)
    if not is_main:
        output(sync=sha)


def sync_fix(sha):
    require(COMMIT.fullmatch(sha), "invalid fix SHA")
    tag = "v" + git("show", sha + ":VERSION")
    issue = merged(sha, branch_for(tag))["head"]["ref"].split("-")[1]
    fix_paths(changed(sha + "^1", sha))
    branch = f"issue-{issue}-sync-{sha[:12]}"
    if not ref("heads", branch):
        git("switch", "-c", branch, "origin/main")
        git("config", "user.name", "github-actions[bot]")
        git("config", "user.email", "41898282+github-actions[bot]@users.noreply.github.com")
        # Preserve ancestry for future reachable-tag baselines. Never force a conflict resolution.
        git("merge", "--no-ff", "-m", f"Sync {tag} fix {sha}", sha)
        fix_paths(changed("origin/main", "HEAD"))
        git(
            "-c",
            "credential.helper=",
            "-c",
            "credential.helper=!gh auth git-credential",
            "push",
            "origin",
            "HEAD:refs/heads/" + branch,
        )
    if not api(f"pulls?state=all&head=viramoon:{branch}&base=main"):
        api(
            "pulls",
            {
                "base": "main",
                "head": branch,
                "draft": True,
                "title": f"同步 {tag} 修复 {sha[:12]} 到主线",
                "body": f"Closes #{issue}\n\n仅同步修复 {sha}，保留主线正式锁。请人工更新分支触发代码检查并审核后合入。\n\n## 测试结果\n等待主线 PR 检查。",
            },
        )


def main():
    require(
        os.environ["GITHUB_REPOSITORY"] == REPOSITORY
        and os.environ["FERTILE_CANDIDATES"] == "enabled",
        "candidate policy disabled",
    )
    payload = json.loads(Path(os.environ["GITHUB_EVENT_PATH"]).read_bytes())
    action = sys.argv[1]
    if action == "route":
        route(payload, os.environ["GITHUB_EVENT_NAME"], os.environ["GITHUB_ACTOR"])
    elif action == "sync":
        sync_fix(os.environ["FIX_SHA"])
    else:
        require(action == "validate", "unknown candidate operation")
        sha = os.environ["GITHUB_SHA"]
        tag = "v" + git("show", sha + ":VERSION")
        require(
            payload["inputs"]["candidate"] == sha
            and os.environ["GITHUB_REF"] == "refs/heads/" + branch_for(tag)
            and os.environ["GITHUB_RUN_ATTEMPT"] == "1"
            and not ref("tags", tag),
            "candidate changed or already tagged, request a fresh dispatch",
        )
        start, number = current(tag, sha, os.environ["GITHUB_RUN_ID"])
        require(str(number) == payload["inputs"]["preparation"], "different version PR")
        output(tag=tag, preparation=number, baseline=start + "^1")


if __name__ == "__main__":
    main()
