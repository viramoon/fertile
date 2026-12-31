"""Validate one explicit owner decision against the exact release evidence."""

import argparse
import json
import os
from pathlib import Path
import re
import subprocess
import sys

sys.path.insert(0, str(Path(__file__).resolve().parent))
from admin_transaction import CORE
from release_bundle import RUST_LOCKS, check_audit, current_audit
from release_control import REPOSITORY, VERSION, archive_name
from release_identity import DIGEST, digest, fingerprint, require
from release_observe import OBSERVATION_PLATFORM
from verify_candidate import verify

# Exact Actions display names for the standalone validation, independent of
# its plan output and the jobs returned by the API.
PRODUCTION_JOBS = {
    "plan",
    "candidate",
    "source-install (debian)",
    "source-install (ubuntu)",
    "Production checks",
}


def api(endpoint):
    return json.loads(
        subprocess.check_output(["gh", "api", f"repos/{REPOSITORY}/{endpoint}"], timeout=90)
    )


def expected_issues(review):
    security = review["security"]
    registry = security.get("registry", {})
    require(registry.keys() == RUST_LOCKS.keys(), "missing registry coverage")
    return sorted(
        set(review["finance_advisories"])
        | {item["id"] for item in security["advisories"] + security["python"]}
        | {
            f"yanked:{project}:{item['name']}@{item['version']}"
            for project, check in registry.items()
            for item in check["yanked"]
        }
    )


def require_replay(record):
    """Check the same measured duration and replay totals on the report and owner decision."""
    stress = record.get("stress")
    # Keep the release policy independent of the replay worker's counters.
    totals = {"speedup": 60, "simulated_seconds": 864000, "minutes": 14400, "events": 864000}
    require(
        "completed_24h" not in record
        and type(record.get("seconds")) in (int, float)
        and 14400 <= record["seconds"] <= 14465
        and isinstance(record.get("samples_sha256"), str)
        and DIGEST.fullmatch(record["samples_sha256"])
        and isinstance(stress, dict)
        and stress.keys() == totals.keys() | {"digest"}
        and all(type(stress[k]) is int and stress[k] == v for k, v in totals.items())
        and isinstance(stress["digest"], str)
        and DIGEST.fullmatch(stress["digest"]),
        "expected 4h real observation and 10 days of synthetic quotes at 60x",
    )


def observation(metadata, summary, *, candidate=False):
    identity = metadata["release"]
    interval = summary.get("interval")
    if candidate:
        require_replay(summary)
        require(
            summary.get("completed_4h") is True
            and type(interval) is int
            and interval == 60
            and type(summary.get("samples")) is int
            and summary["samples"] in (241, 242)
            and type(summary.get("max_gap")) in (int, float)
            and 0 < summary["max_gap"] <= 70,
            "expected a complete 4h candidate observation with one-minute samples",
        )
    else:
        require(
            "completed_4h" not in summary
            and "stress" not in summary
            and summary.get("completed_24h") is True
            and summary["seconds"] >= 86400,
            "manual release requires a complete 24h observation",
        )
    require(
        summary.get("platform") == OBSERVATION_PLATFORM
        and summary["fertile"] == identity["fertile"]
        and summary["release_id"] == identity["release_id"]
        and summary["archive_sha256"] == metadata["sha256"]
        and summary["wheel_sha256"] == identity["nautilus"]["sha256"]
        and summary["result_sha256"] == metadata["acceptance"]["result_sha256"]
        and DIGEST.fullmatch(summary["samples_sha256"])
        and summary["passed"] is True
        and 1 <= interval <= 300
        and 0 < summary["max_gap"] <= 2 * interval
        and (summary["samples"] - 1) * 2 * interval >= summary["seconds"]
        and summary["errors"] == summary["recoveries"] == 0
        and summary["restarts"] == dict.fromkeys(CORE, 0)
        and summary["ticks_per_second"] > 0
        and set(summary["cpu_ticks"]) == set(CORE)
        and all(value >= 0 for value in summary["cpu_ticks"].values())
        and 0
        < summary["probe_ns"]["p50"]
        <= summary["probe_ns"]["p95"]
        <= summary["probe_ns"]["p99"]
        and 0 < summary["rss_kib"]["first"] <= summary["rss_kib"]["peak"]
        and 0 < summary["rss_kib"]["last"] <= summary["rss_kib"]["peak"],
        "missing complete systemd observation on the same approved bytes",
    )


def intent(metadata, sums):
    identity = metadata["release"]
    return {
        "publish": "v" + identity["fertile_version"],
        "commit": identity["fertile"],
        "validation_run": identity["build_source"]["github_run_id"],
        "sha256sums": sums,
        "review_sha256": fingerprint(metadata["review"]),
    }


def dependency_evidence(metadata):
    """A comparison key only. The full, fresh report is bound separately by intent()."""
    review = metadata["review"]
    check_audit(review)
    security = review["security"].copy()
    del security["checked_at"]
    # Scanner order can change even when its inputs and findings are identical.
    for key in ("advisories", "python"):
        security[key] = sorted(security[key], key=fingerprint)
    release = metadata["release"]
    notices = {k: v for k, v in metadata["files"].items() if k.startswith("notices/")}
    require(
        all(
            notices.get("notices/" + name, {}).get("size", 0) > 0
            for name in ("third-party.json", "NOTICE", "GPL-3", "LGPL-3")
        )
        and metadata["wheelhouse"]
        and all(row["license_files"] or row["license"].strip() for row in metadata["wheelhouse"]),
        "incomplete license inventory",
    )
    return fingerprint(
        {
            "review": review | {"security": security},
            "finance": release["finance_commit"],
            "inputs": release["dependency_sha256"],
            "target": release["target"],
            "nautilus": release["nautilus"],
            "wheels": sorted(metadata["wheelhouse"], key=fingerprint),
            "notices": notices,
        }
    )


def candidate_confirmation(metadata, sums, summary):
    return intent(metadata, sums) | {
        "attempt": 1,
        "dependency_sha256": dependency_evidence(metadata),
        "samples_sha256": summary["samples_sha256"],
        "seconds": summary["seconds"],
        "stress": summary["stress"],
    }


def manual_review(review, record):
    """Only the independent 24-hour manual route uses per-issue dispositions."""
    current_audit(review)
    resolved = record["advisories"]
    require(sorted(resolved) == expected_issues(review), "missing or unrelated advisory decisions")
    for key, item in resolved.items():
        require(
            item["decision"] in ("not_applicable", "mitigated") and item["reason"].strip(),
            f"unresolved advisory {key}",
        )
    require(
        record["license_review"].strip() and record["security_review"].strip(),
        "record the LGPL, bundled license and security review",
    )


def decision(metadata, sums, record, *, candidate=False):
    summary = record["observation"]
    observation(metadata, summary, candidate=candidate)
    if candidate:
        expected = candidate_confirmation(metadata, sums, summary)
        require(
            all(record.get(key) == summary[key] for key in ("samples_sha256", "seconds", "stress")),
            "different observation or replay",
        )
        require(
            record == expected | {"observation": summary},
            "expected the generated candidate confirmation for these bytes",
        )
        return
    expected = intent(metadata, sums)
    require(
        all(record.get(k) == v for k, v in expected.items()),
        "release decision refers to different bytes",
    )
    manual_review(metadata["review"], record)


def approved_run(run, sha, number):
    require(
        run["id"] == number
        and run["path"] == ".github/workflows/release-validation.yml"
        and run["head_repository"]["full_name"] == run["repository"]["full_name"] == REPOSITORY
        and run["head_sha"] == sha
        and run["head_branch"] == "main"
        and run["event"] in ("push", "workflow_dispatch")
        and run["status"] == "completed"
        and run["conclusion"] == "success",
        "a successful validation of the exact integrated commit is required",
    )


def approved_jobs(run, report):
    jobs = report["jobs"]
    require(
        report["total_count"] == len(jobs) == len(PRODUCTION_JOBS)
        and {job.get("name") for job in jobs} == PRODUCTION_JOBS
        and all(
            job.get("run_id") == run["id"]
            and job.get("head_sha") == run["head_sha"]
            and job.get("run_attempt") == run["run_attempt"]
            and job.get("status", "completed") == "completed"
            and job.get("conclusion") == "success"
            for job in jobs
        ),
        "expected complete successful production acceptance from a single attempt",
    )


def approval_comment(comment, sha, completed):
    require(
        comment["user"]["type"] == "User"
        and comment["user"]["login"] == REPOSITORY.split("/")[0]
        and comment["author_association"] == "OWNER"
        and comment["created_at"] == comment["updated_at"]
        and comment["created_at"] > completed,
        "expected a new, unedited decision from the repository owner after validation",
    )
    endpoint = comment["issue_url"]
    require(
        re.fullmatch(rf"https://api\.github\.com/repos/{REPOSITORY}/issues/[1-9]\d*", endpoint),
        "unexpected approval origin",
    )
    pr = api("pulls/" + endpoint.rsplit("/", 1)[1])
    require(
        pr["merged"] is True and pr["merge_commit_sha"] == sha and pr["base"]["ref"] == "main",
        "approval must be posted on the integrated release PR",
    )
    return json.loads(comment["body"])


def authorize(folder, run_id, comment_id, confirmation):
    require(run_id.isdecimal() and comment_id.isdecimal(), "invalid run or comment")
    sha = os.environ["GITHUB_SHA"]
    version = "v" + Path("VERSION").read_text().strip()
    require(
        VERSION.fullmatch(version)
        and version != "v1.0.0"
        and os.environ["GITHUB_REPOSITORY"] == REPOSITORY
        and os.environ["GITHUB_REF"] == "refs/tags/" + version
        and confirmation == f"publish {version} {sha}",
        "refusing historical, untagged or unconfirmed release",
    )
    ref = "refs/tags/" + version
    require(
        subprocess.check_output(["git", "cat-file", "-t", ref], text=True).strip() == "tag"
        and subprocess.check_output(["git", "rev-parse", ref + "^{commit}"], text=True).strip()
        == sha,
        "only an explicitly approved annotated tag is eligible",
    )
    if os.environ.get("FERTILE_CANDIDATES") == "enabled":
        from candidate_publish import authorize as approve_candidate

        return approve_candidate(folder, run_id, comment_id, confirmation)
    subprocess.run(["git", "merge-base", "--is-ancestor", sha, "origin/main"], check=True)
    run = api("actions/runs/" + run_id)
    approved_run(run, sha, int(run_id))
    attempt = run["run_attempt"]
    report = api(f"actions/runs/{run_id}/attempts/{attempt}/jobs?per_page=100")
    approved_jobs(run, report)
    artifacts = api("actions/runs/" + run_id + "/artifacts?per_page=100")["artifacts"]
    (asset,) = [a for a in artifacts if a["name"] == "fertile-candidate"]
    require(
        not asset["expired"]
        and asset["workflow_run"]["id"] == run["id"]
        and asset["workflow_run"]["head_sha"] == sha,
        "stale or unbound build",
    )
    metadata = verify(folder, sha, run_id)
    require(
        metadata["release"]["build_source"]["github_run_attempt"] == str(run["run_attempt"]),
        "re-run all jobs to validate one complete attempt",
    )
    comment = api("issues/comments/" + comment_id)
    require(comment["id"] == int(comment_id), "unexpected approval comment")
    record = approval_comment(comment, sha, run["updated_at"])
    checksum = digest(folder / "SHA256SUMS")
    decision(metadata, checksum, record)
    with Path(os.environ["GITHUB_OUTPUT"]).open("a") as out:
        print(f"checksum={checksum}", file=out)
        print(f"tag={version}", file=out)
        print(f"archive={archive_name(version)}", file=out)
        print(
            f"tag_object={subprocess.check_output(['git', 'rev-parse', ref], text=True).strip()}",
            file=out,
        )


def main():
    cli = argparse.ArgumentParser(
        description=__doc__,
        epilog="正式提升时，以下作业须在同一提交、同一运行的同一次尝试中各成功一次。"
        + "、".join(sorted(PRODUCTION_JOBS)),
    )
    cli.add_argument("candidate", type=Path)
    cli.add_argument(
        "--draft", type=Path, metavar="OBSERVATION", help="print unsigned review template"
    )
    options = cli.parse_args()
    if options.draft:
        folder = options.candidate
        metadata = json.loads((folder / "manifest.json").read_bytes())
        summary = json.loads(options.draft.read_bytes())
        observation(metadata, summary)
        record = intent(metadata, digest(folder / "SHA256SUMS"))
        record.update(
            observation=summary,
            license_review="",
            security_review="",
            advisories={
                i: {"decision": "", "reason": ""} for i in expected_issues(metadata["review"])
            },
        )
        print(json.dumps(record, ensure_ascii=False, indent=2))
    else:
        authorize(
            options.candidate,
            os.environ["VALIDATION_RUN"],
            os.environ["APPROVAL_COMMENT"],
            os.environ["CONFIRM"],
        )


if __name__ == "__main__":
    main()
