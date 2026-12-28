"""Plan CI from complete Git trees and validate the direct dependencies of each gate."""

import argparse
import json
import os
from pathlib import Path
import re
import sys

sys.path.insert(0, str(Path(__file__).resolve().parent))
from check_bumpversion import check, check_changes, git, tree

BASE = {"docs", "data-policy"}
FULL = {
    "static",
    "status",
    "healthwatch",
    "recovery",
    "supervisor",
    "gateway",
    "bootstrap",
    "integration",
    "production",
}
MULTI_JOB = {"bootstrap", "supervisor"}
INSTALL = {"candidate", "debian", "ubuntu"}
# Ordinary paths can add only these bounded, offline jobs. Version gates are
# selected by the verified event below, never by an unmatched path.
# Kept separate from test helpers so the workflow commands can be checked
# against their entry points in both directions.
WORKFLOW_TESTS = {
    "status": {
        "tests/e2e_closed_loop_acceptance.py",
        "tests/host_channels_test.py",
        "tests/host_research_test.py",
        "tests/production_test.py",
        "tests/research_launcher_test.py",
        "tests/research_service_test.py",
    },
    "healthwatch": {
        "tests/account_services_test.py",
        "tests/backup_schedule.py",
        "tests/chaos/network_test.py",
        "tests/diagnostics_test.py",
        "tests/healthwatch_test.py",
        "tests/http_deadline_test.py",
        "tests/observation_test.py",
        "tests/option_history_test.py",
        "tests/paper_trial_test.py",
        "tests/soak_report_test.py",
    },
    "gateway": {"tests/ibgateway.py", "tests/ibgateway_java.py"},
}
GROUPS = {
    "status": {
        *WORKFLOW_TESTS["status"],
        "scripts/production_status.py",
        "tests/research_service_acceptance.py",
        "tests/research_test_remote.py",
    },
    "healthwatch": {
        *WORKFLOW_TESTS["healthwatch"],
        ".github/workflows/healthwatch.yml",
        "deploy/healthwatch.yaml",
        "deploy/service.yaml",
        "deploy/supervisor-requirements.txt",
        "scripts/backup.py",
        "scripts/backup_job.py",
        "scripts/backup_remote.py",
        "scripts/diagnostic_archive.py",
        "scripts/diagnostic_events.py",
        "scripts/diagnostics",
        "scripts/diagnostics.py",
        "scripts/healthwatch",
        "scripts/healthwatch.py",
        "scripts/http_deadline.py",
        "scripts/observation_drive.py",
        "scripts/observation_inputs.py",
        "scripts/observation_store.py",
        "scripts/observations.py",
        "scripts/soak_report.py",
        "tests/chaos/network-filter.sh",
        "tests/chaos/network.py",
        "tests/chaos/network.sh",
        "tests/observation_feedback.py",
    },
    "gateway": {
        *WORKFLOW_TESTS["gateway"],
        ".github/workflows/ibgateway.yml",
        "deploy/ibkr.env.example",
        "deploy/toolchain.env",
        "scripts/ib-check.sh",
        "scripts/ibgateway-java",
        "scripts/ibgateway.sh",
        "scripts/ibgateway.py",
        "scripts/ibkr_config.py",
        "scripts/install-ibgateway.sh",
    },
}


def impacts(path: str, modes: set[bytes]) -> set[str]:
    # The Gateway safeguard reads every file here, including new policy inputs.
    if path.startswith("deploy/ibgateway/"):
        return {"static", "gateway"}
    if modes == {b"100644"} and (
        path in {"README.md", "AGENTS.md", ".github/pull_request_template.md"}
        or (
            path.endswith(".md")
            and path.startswith(
                (
                    "docs/",
                    "ops/",
                    "deploy/",
                    "contracts/",
                    ".github/ISSUE_TEMPLATE/",
                    ".agents/skills/",
                    "skills/",
                )
            )
        )
        or path in {"scripts/README.md", "tests/README.md", "tests/chaos/network.md"}
    ):
        return set()
    selected = {"static"}
    if path.startswith(
        ("scripts/host_", "scripts/research", "scripts/production_research", "deploy/setup/")
    ):
        selected.add("status")
    for group, paths in GROUPS.items():
        if path in paths:
            selected.add(group)
    return selected


def changed_checks(base: str, tip: str = "HEAD") -> set[str]:
    """Lightweight checks only, considering both sides of deletes and renames."""
    if not re.fullmatch(r"[a-f0-9]{40}", base) or base == "0" * 40:
        raise ValueError("invalid comparison commit")
    old, new = tree(base), tree(tip)
    selected: set[str] = set()
    changed = False
    for name in old.keys() | new.keys():
        if old.get(name) != new.get(name):
            changed = True
            modes = {entries[name][0] for entries in (old, new) if name in entries}
            selected.update(impacts(name, modes))
    return selected if changed else {"static"}


def plan(scope: str, event: str, payload: dict, sha: str, *, candidates: bool = False) -> set[str]:
    if git("rev-parse", "HEAD").decode().strip() != sha:
        raise ValueError("checkout does not match the event commit")
    if event == "workflow_dispatch":
        return INSTALL.copy() if scope == "release" else FULL.copy()
    if event == "pull_request":
        pr = payload["pull_request"]
        bump = check(pr)
        if pr["base"]["ref"].startswith("release/"):
            from candidate_flow import changed, fix_paths

            if (
                not candidates
                or pr["head"]["repo"]["full_name"] != pr["base"]["repo"]["full_name"]
                or not re.fullmatch(r"issue-[1-9][0-9]*-.+", pr["head"]["ref"])
                or pr["base"]["ref"] != "release/" + git("show", "HEAD:VERSION").decode().strip()
            ):
                raise ValueError("invalid candidate fix PR")
            fix_paths(changed(pr["base"]["sha"], sha))
        if scope != "ci":
            raise ValueError("production validation requires the final main commit")
        if payload["action"] in {"edited", "ready_for_review"} and "base" not in payload.get(
            "changes", {}
        ):
            return BASE.copy()
        if bump:
            if candidates:
                return BASE | {"static", *GROUPS}
            # Run integration & drills once here. Only the final main commit can
            # produce a promotable candidate and the two source installations.
            return BASE | (FULL - {"production"})
        return BASE | changed_checks(pr["base"]["sha"])
    if event == "push":
        if payload["after"] != sha or payload["ref"] not in (
            "refs/heads/main",
            "refs/heads/ha-runthrough",
        ):
            raise ValueError("push does not match checkout or expected branch")
        before = payload["before"]
        if not re.fullmatch(r"[a-f0-9]{40}", before) or before == "0" * 40:
            raise ValueError("invalid push base")
        bump = check_changes(before)
        if scope == "release":
            if payload["ref"] != "refs/heads/main":
                raise ValueError("production validation requires main")
            return INSTALL.copy() if bump and not candidates else set()
        if bump and candidates:
            return BASE.copy()
        return BASE | changed_checks(before)
    raise ValueError("unexpected event")


def summarize(scope: str, needs: dict) -> None:
    jobs = INSTALL if scope == "release" else BASE | FULL
    if set(needs) != jobs | {"plan"} or needs["plan"]["result"] != "success":
        raise ValueError("incomplete job graph or classification failed")
    selected = json.loads(needs["plan"]["outputs"]["checks"])
    if (
        not isinstance(selected, list)
        or not all(isinstance(job, str) and job in jobs for job in selected)
        or len(selected) != len(set(selected))
    ):
        raise ValueError("invalid check plan")
    if scope == "release" and set(selected) != INSTALL:
        raise ValueError("partial production plan")
    # Manual integration selects FULL without the PR/push-only base jobs.
    if scope == "ci" and set(selected) != FULL and not BASE.issubset(selected):
        raise ValueError("missing mandatory CI checks")
    errors = []
    for job in sorted(jobs):
        expected = "success" if job in selected else "skipped"
        result = needs[job]["result"]
        print(f"{job}: {result} (expected {expected})")
        if result != expected:
            errors.append(job)
        elif job in MULTI_JOB and job in selected:
            if needs[job].get("outputs", {}).get("checked") != "success":
                errors.append(job + " (missing child job)")
    if errors:
        raise ValueError("unexpected job results: " + ", ".join(errors))


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("mode", choices=["plan", "summary"], help="选择作业或逐项核验计划与结果")
    parser.add_argument("scope", choices=["ci", "release"], help="日常集成或完整生产验收")
    args = parser.parse_args()
    enabled = os.environ.get("FERTILE_CANDIDATES") == "enabled"
    if args.mode == "summary":
        needs = json.loads(os.environ["NEEDS"])
        if enabled and args.scope == "release" and os.environ["GITHUB_EVENT_NAME"] == "push":
            # This legacy push trigger is only a handoff. It has no publishable jobs.
            if (
                os.environ["GITHUB_REF"] != "refs/heads/main"
                or set(needs) != INSTALL | {"plan"}
                or needs["plan"]["result"] != "success"
                or needs["plan"]["outputs"]["checks"] != "[]"
                or any(needs[job]["result"] != "skipped" for job in INSTALL)
            ):
                raise ValueError("invalid legacy trigger handoff")
            print("Delegated to candidate-route.yml. No production evidence in this run.")
            return
        summarize(args.scope, needs)
        return
    payload = json.loads(Path(os.environ["GITHUB_EVENT_PATH"]).read_bytes())
    event = os.environ["GITHUB_EVENT_NAME"]
    if enabled and event == "workflow_dispatch":
        if not (
            os.environ["GITHUB_REF"].startswith("refs/heads/release/")
            and payload.get("inputs", {}).get("candidate") == os.environ["GITHUB_SHA"]
            and os.environ["GITHUB_WORKFLOW_REF"]
            .split("@")[0]
            .endswith("/candidate-acceptance.yml")
        ):
            raise ValueError("request a fresh dispatch via candidate-route.yml on main")
    checks = plan(args.scope, event, payload, os.environ["GITHUB_SHA"], candidates=enabled)
    result = json.dumps(sorted(checks))
    print(f"Selected checks: {result}")
    with open(os.environ["GITHUB_OUTPUT"], "a", encoding="utf-8") as output:
        print(f"checks={result}", file=output)


if __name__ == "__main__":
    main()
