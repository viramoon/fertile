"""Bind one owner decision to one full production run, including its raw observations."""

import json
import os
from pathlib import Path
import re
import subprocess
import sys
import tempfile
from zipfile import ZipFile

sys.path.insert(0, str(Path(__file__).resolve().parent))
import candidate_flow as flow
import release_approval as approval
from release_control import REPOSITORY, VERSION, archive_name, checksums
from release_identity import COMMIT, DIGEST, digest, require
from release_observe import verify_observation

PREFIX = "/fertile-publish\n"
EVIDENCE_TRAILER = "Fertile-Dependency-Review"
# GitHub prefixes nested reusable workflow jobs with the calling job name.
MANDATORY = {
    "preflight",
    "full / plan",
    "full / status",
    "full / integration",
    "full / healthwatch / exercises",
    "full / gateway / offline",
    "full / static / python-static",
    "full / recovery / recovery",
    "full / supervisor / supervisor",
    "full / supervisor / systemd-native",
    "full / bootstrap / dev-setup",
    "full / bootstrap / bootstrap",
    "full / bootstrap / debian-packages",
    "full / Fertile checks",
    "observation",
    "evidence",
    *("full / production / " + name for name in approval.PRODUCTION_JOBS),
}
EXCLUDED = {"full / docs", "full / data-policy"}


def jobs(run, report, *, preparing=False):
    rows = report["jobs"]
    by_name = {j["name"]: j for j in rows}
    require(
        len(by_name) == len(rows) == report["total_count"]
        and MANDATORY <= by_name.keys() <= MANDATORY | EXCLUDED,
        "missing, duplicate or unexpected production job",
    )
    for name, job in by_name.items():
        require(
            job["run_id"] == run["id"]
            and job["head_sha"] == run["head_sha"]
            and job["run_attempt"] == run["run_attempt"] == 1,
            "mixed production attempts",
        )
        if preparing and name == "evidence":
            require(job["status"] == "in_progress", "expected current evidence job")
        else:
            expected = "skipped" if name in EXCLUDED else "success"
            require(
                job["status"] == "completed" and job["conclusion"] == expected,
                f"invalid production result for {name}",
            )
    observation = by_name["observation"]
    labels = observation.get("labels")
    require(
        isinstance(labels, list)
        and "ubuntu-24.04" in labels
        and all(isinstance(label, str) and label.casefold() != "self-hosted" for label in labels),
        "expected the GitHub-hosted Ubuntu 24.04 observation job",
    )
    return observation


def context(record, *, preparing=False):
    tag, sha, number = record["publish"], record["commit"], record["validation_run"]
    require(
        COMMIT.fullmatch(sha)
        and re.fullmatch(r"[1-9][0-9]*", number)
        and type(record["attempt"]) is int
        and record["attempt"] == 1
        and DIGEST.fullmatch(record["sha256sums"]),
        "malformed approval target",
    )
    branch = flow.branch_for(tag)
    run = flow.api(f"actions/runs/{number}")
    require(
        run["id"] == int(number)
        and run["path"] == ".github/workflows/" + flow.WORKFLOW
        and run["head_repository"]["full_name"] == run["repository"]["full_name"] == REPOSITORY
        and run["head_branch"] == branch
        and run["head_sha"] == sha
        and run["event"] == "workflow_dispatch"
        and run["run_attempt"] == 1,
        "untrusted validation",
    )
    if not preparing:
        require(
            run["status"] == "completed" and run["conclusion"] == "success",
            "incomplete candidate acceptance",
        )
    obs = jobs(
        run, flow.api(f"actions/runs/{number}/attempts/1/jobs?per_page=100"), preparing=preparing
    )
    _, pr = flow.current(tag, sha, number)
    return run, obs, pr


def decision(comment_id):
    require(re.fullmatch(r"[1-9][0-9]*", comment_id), "invalid comment")
    comment = flow.api("issues/comments/" + comment_id)
    body = comment["body"].replace("\r\n", "\n")
    require(
        comment["id"] == int(comment_id)
        and comment["user"]["type"] == "User"
        and comment["user"]["login"] == REPOSITORY.split("/")[0]
        and comment["author_association"] == "OWNER"
        and comment["created_at"] == comment["updated_at"]
        and body.startswith(PREFIX),
        "expected an unedited owner decision",
    )
    record = json.loads(body[len(PREFIX) :])
    approval.require_replay(record)
    require("observation" not in record, "the observation must come from the validation run")
    run, obs, pr = context(record)
    require(
        comment["issue_url"] == f"https://api.github.com/repos/{REPOSITORY}/issues/{pr}"
        and comment["created_at"] > run["updated_at"],
        "stale or misplaced approval",
    )
    return record, obs


def extract_observation(number, sha, folder):
    items = flow.api(f"actions/runs/{number}/artifacts?per_page=100")
    require(items["total_count"] == len(items["artifacts"]), "truncated artifacts")
    for name in ("fertile-candidate", "fertile-observation"):
        (asset,) = [a for a in items["artifacts"] if a["name"] == name]
        require(
            not asset["expired"]
            and asset["workflow_run"]["id"] == int(number)
            and asset["workflow_run"]["head_sha"] == sha,
            "expired or foreign evidence",
        )
        if name == "fertile-observation":
            require(0 < asset["size_in_bytes"] < 20_000_000, "invalid observation archive")
            with tempfile.TemporaryFile() as stream:
                subprocess.run(
                    ["gh", "api", f"repos/{REPOSITORY}/actions/artifacts/{asset['id']}/zip"],
                    stdout=stream,
                    stderr=subprocess.DEVNULL,
                    check=True,
                    timeout=180,
                )
                stream.seek(0)
                import hashlib

                require(
                    "sha256:" + hashlib.file_digest(stream, "sha256").hexdigest()
                    == asset["digest"],
                    "observation artifact mismatch",
                )
                with ZipFile(stream) as archive:
                    require(
                        sorted(archive.namelist()) == ["samples.jsonl", "summary.json"],
                        "unexpected observation files",
                    )
                    for info in archive.infolist():
                        require(0 < info.file_size < 17_000_000, "oversize evidence")
                        (folder / info.filename).write_bytes(archive.read(info))


def inspect(folder, record, obs):
    sha, number = record["commit"], record["validation_run"]
    require(
        flow.git("rev-parse", "HEAD") == sha
        and digest(folder / "SHA256SUMS") == record["sha256sums"],
        "wrong source or approved bytes",
    )
    metadata = approval.verify(folder, sha, number)
    require(metadata["release"]["build_source"]["github_run_attempt"] == "1", "reused candidate")
    with tempfile.TemporaryDirectory() as tmp:
        directory = Path(tmp)
        extract_observation(number, sha, directory)
        summary = verify_observation(
            metadata, directory, started_at=obs["started_at"], completed_at=obs["completed_at"]
        )
    approval.decision(
        metadata, record["sha256sums"], record | {"observation": summary}, candidate=True
    )


def comparison(record):
    """Reference earlier evidence in the summary only, never as authorization."""
    tags = flow.git(
        "tag",
        "--merged",
        "HEAD",
        "--sort=-version:refname",
        "--format=%(refname:strip=2) %(objecttype) "
        f"%(trailers:key={EVIDENCE_TRAILER},valueonly,separator=%2C)",
        "v*",
    )
    for line in tags.splitlines():
        tag, kind, *values = line.split()
        if not VERSION.fullmatch(tag) or tag == record["publish"]:
            continue
        if kind == "tag" and values == [record["dependency_sha256"]]:
            return (
                f"本次依赖、扫描结果和许可材料与 [{tag}]"
                f"(https://github.com/{REPOSITORY}/releases/tag/{tag}) 一致，可参考该次记录。"
            )
        break
    return "没有一致的上版依据，请核对本次审计和许可材料。"


def draft(folder, observation):
    sums = checksums(folder / "SHA256SUMS")
    for name in ("manifest.json", "RELEASE-NOTES.md"):
        require(digest(folder / name) == sums[name], "review copy checksum mismatch")
    metadata = json.loads((folder / "manifest.json").read_bytes())
    checksum = digest(folder / "SHA256SUMS")
    target = approval.intent(metadata, checksum) | {"attempt": 1}
    require(
        target["commit"] == os.environ["GITHUB_SHA"]
        and target["validation_run"] == os.environ["GITHUB_RUN_ID"]
        and metadata["release"]["build_source"]["github_run_attempt"] == "1",
        "different build",
    )
    _, obs, pr = context(target, preparing=True)
    summary = verify_observation(
        metadata, observation, started_at=obs["started_at"], completed_at=obs["completed_at"]
    )
    approval.observation(metadata, summary, candidate=True)
    record = approval.candidate_confirmation(metadata, checksum, summary)
    review = metadata["review"]
    security = review["security"]
    withdrawals = sum(len(r["yanked"]) for r in security["registry"].values())
    previous = comparison(record)
    with open(os.environ["GITHUB_STEP_SUMMARY"], "a", encoding="utf-8") as log:
        print(f"## {record['publish']} 生产验收\n", file=log)
        print(
            f"GitHub 托管的 Ubuntu 24.04 已完成 4 小时真实压测（实测 {summary['seconds']} 秒）。"
            "引擎以 60 倍速回放 10 天的合成报价，共 864,000 条。请核对原始采样和回放摘要。\n",
            file=log,
        )
        print(
            f"本次审计记录了 Nautilus Rust 公告 {len(security['advisories'])} 条"
            f"（其中构建树内 {security['in_build_tree']} 条）、"
            f"Finance Rust 公告 {len(review['finance_advisories'])} 条、"
            f"Python 公告 {len(security['python'])} 条和撤回版本 {withdrawals} 个。"
            f"已核对 {len(metadata['wheelhouse'])} 份 Wheel 的许可清单及 Nautilus 对应源码。\n\n"
            f"{previous}详情见同次 `fertile-candidate-review` 中的 `manifest.json`。"
            "普通公告和撤回记录保留在清单中，需随制品一起确认。\n",
            file=log,
        )
        print(
            "全部检查成功后，如批准本次制品及上述审计结果，由所有者将以下代码块原样复制到"
            f"[版本 PR](https://github.com/{REPOSITORY}/pull/{pr}) 的一条新评论中。"
            "该评论将授权打标签并公开发布。\n",
            file=log,
        )
        print(
            "~~~text\n" + PREFIX + json.dumps(record, indent=2, ensure_ascii=False) + "\n~~~",
            file=log,
        )


def message(record, comment):
    text = (
        f"Fertile {record['publish']}\n\n{record['commit']}\n"
        f"SHA256SUMS {record['sha256sums']}\n"
        f"validation {record['validation_run']}/1\napproval {comment}"
    )
    # Protected main also handles approvals for older, already-frozen candidates.
    if "dependency_sha256" in record:
        evidence = record["dependency_sha256"]
        require(DIGEST.fullmatch(evidence), "invalid dependency evidence")
        text += f"\n\n{EVIDENCE_TRAILER}: {evidence}"
    return text


def tag_object(record, comment, *, create=False):
    sha, tag = record["commit"], record["publish"]
    flow.current(tag, sha, record["validation_run"])
    expected = message(record, comment)
    obj = flow.ref("tags", tag)
    if not obj and create:
        annotated = flow.api(
            "git/tags", {"tag": tag, "message": expected, "object": sha, "type": "commit"}
        )
        flow.current(tag, sha, record["validation_run"])
        obj = flow.api("git/refs", {"ref": "refs/tags/" + tag, "sha": annotated["sha"]})["object"]
    if not obj or obj["type"] != "tag":
        raise ValueError("missing annotated tag")
    info = flow.api("git/tags/" + obj["sha"])
    require(
        info["tag"] == tag
        and info["object"]["type"] == "commit"
        and info["object"]["sha"] == sha
        and info["message"].rstrip() == expected,
        "tag conflict, never move an existing tag",
    )
    return obj["sha"]


def authorize(folder, run_id, comment, confirmation):
    record, obs = decision(comment)
    sha, tag = record["commit"], record["publish"]
    require(
        record["validation_run"] == run_id
        and sha == os.environ["GITHUB_SHA"]
        and os.environ["GITHUB_REF"] == "refs/tags/" + tag
        and confirmation == f"publish {tag} {sha}",
        "wrong tag dispatch",
    )
    inspect(folder, record, obs)
    flow.output(
        checksum=record["sha256sums"],
        tag=tag,
        archive=archive_name(tag),
        tag_object=tag_object(record, comment),
    )


def recheck(comment):
    record, _ = decision(comment)
    require(
        os.environ["FERTILE_CANDIDATES"] == "enabled"
        and os.environ["GITHUB_REPOSITORY"] == REPOSITORY
        and os.environ["GITHUB_REF"] == "refs/tags/" + record["publish"]
        and tag_object(record, comment) == os.environ["TAG_OBJECT"]
        and record["sha256sums"] == os.environ["PIN"]
        and record["commit"] == os.environ["GITHUB_SHA"],
        "stale signing job",
    )
    return record


def main():
    require(
        os.environ["GITHUB_REPOSITORY"] == REPOSITORY
        and os.environ["FERTILE_CANDIDATES"] == "enabled",
        "candidate policy disabled",
    )
    command = sys.argv[1]
    if command == "draft":
        return draft(Path(sys.argv[2]), Path(sys.argv[3]))
    comment = os.environ["APPROVAL_COMMENT"]
    if command == "recheck":
        return recheck(comment)
    record, obs = decision(comment)
    sha, tag = record["commit"], record["publish"]
    if command == "locate":
        flow.output(sha=sha, run=record["validation_run"], tag=tag)
    elif command == "verify":
        inspect(Path(sys.argv[2]), record, obs)
        flow.output(pin=record["sha256sums"], sha=sha)
    elif command == "tag":
        require(
            os.environ["APPROVED_PIN"] == record["sha256sums"]
            and os.environ["APPROVED_SHA"] == sha,
            "decision changed",
        )
        tag_object(record, comment, create=True)
        flow.api(
            "actions/workflows/release.yml/dispatches",
            {
                "ref": tag,
                "inputs": {
                    "validation_run": record["validation_run"],
                    "approval_comment": comment,
                    "confirm": f"publish {tag} {sha}",
                },
            },
        )
    else:
        raise ValueError("unknown promotion action")


if __name__ == "__main__":
    main()
