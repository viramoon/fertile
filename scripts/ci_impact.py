"""Plan CI from complete Git trees and validate the direct dependencies of each gate."""

import argparse
import json
import os
from pathlib import Path
import re
import subprocess
import sys

sys.path.insert(0, str(Path(__file__).resolve().parent))
from check_bumpversion import LOCKS, check, git, tree

BASE = {"docs", "data-policy"}
HEAVY = {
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
# Narrow exceptions only. Anything outside these boundaries gets all checks.
GROUPS = {
    "status": {
        "scripts/production_status.py",
        "tests/e2e_closed_loop_acceptance.py",
    },
    "healthwatch": {
        "scripts/healthwatch",
        "scripts/healthwatch.py",
        "scripts/soak_report.py",
        "scripts/diagnostic_archive.py",
        "scripts/diagnostic_events.py",
        "scripts/diagnostics",
        "scripts/diagnostics.py",
        "scripts/http_deadline.py",
        "scripts/observation_drive.py",
        "scripts/observation_inputs.py",
        "scripts/observation_store.py",
        "scripts/observations.py",
        "tests/healthwatch_test.py",
        "tests/diagnostics_test.py",
        "tests/soak_report_test.py",
        "tests/observation_test.py",
        "tests/chaos/network_test.py",
        "tests/http_deadline_test.py",
    },
    "gateway": {
        "scripts/ib-check.sh",
        "scripts/ibgateway-java",
        "scripts/ibgateway.sh",
        "scripts/ibgateway.py",
        "scripts/install-ibgateway.sh",
        "tests/ibgateway.py",
        "tests/ibgateway_java.py",
    },
    "supervisor": {
        "scripts/supervision.py",
        "scripts/supervisor_rpc.py",
        "tests/chaos-restart.sh",
        "tests/simulate-reboot.sh",
        "tests/systemd.py",
        "tests/systemd-process.Dockerfile",
        "tests/systemd_process_test.py",
        "tests/container_hot_upgrade_test.py",
    },
    "bootstrap": {
        "scripts/dev.sh",
        "scripts/dev-doctor.sh",
        "tests/dev_setup_test.py",
        "tests/bootstrap-box.sh",
        "tests/bootstrap-packages.sh",
    },
    "integration": {
        "scripts/contract-diff.sh",
        "scripts/check-submodules.sh",
        "scripts/fetch-openapi-generator.sh",
        "tests/contract-drift.sh",
        "tests/client-export-cache.sh",
        "tests/t3a_contract_test.py",
        "tests/t3b_integration.py",
        "tests/t3c_contract_test.py",
        "tests/t3c_integration.py",
        "tests/web-database.py",
        "tests/component_guard_test.py",
        "tests/research_launcher_test.py",
        "tests/research_service_test.py",
        "tests/host_channels_test.py",
        "tests/published_queue_readback_test.py",
    },
}


def impacts(path: str, modes: set[bytes]) -> set[str]:
    if path in LOCKS or not modes <= {b"100644", b"100755"}:
        return HEAVY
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
    # Recovery, installation and upgrades also exercise the real host/rollback path.
    if path.startswith(
        ("scripts/backup", "tests/backup", "scripts/restore", "scripts/production_restore")
    ):
        return {"static", "recovery", "healthwatch", "integration", "production"}
    if path.startswith(("scripts/hot_upgrade", "tests/hot_upgrade", "tests/supervisor_")):
        return {"static", "supervisor", "integration", "production"}
    for group, paths in GROUPS.items():
        if path in paths:
            selected = {"static", group}
            if group == "gateway":
                selected.add("production")
            if group == "healthwatch" and "diagnostic" in path:
                selected.add("recovery")
            return selected
    return HEAVY


def changed_checks(base: str, tip: str = "HEAD") -> set[str]:
    if not re.fullmatch(r"[a-f0-9]{40}", base):
        raise ValueError("invalid comparison commit")
    if base == "0" * 40:
        return HEAVY.copy()
    # Compare both sides, including modes, deletions and both names of every rename.
    # ls-tree does not depend on a working copy of the pinned components or API pagination.
    # A force push can replace history. PR parents are separately mandatory in check().
    if subprocess.run(["git", "cat-file", "-e", base + "^{commit}"]).returncode:
        return HEAVY.copy()
    old, new = tree(base), tree(tip)
    selected: set[str] = set()
    changed = False
    for name in old.keys() | new.keys():
        if old.get(name) != new.get(name):
            changed = True
            modes = {entries[name][0] for entries in (old, new) if name in entries}
            selected.update(impacts(name, modes))
    return selected if changed else HEAVY.copy()


def nightly_done(sha: str) -> bool:
    endpoint = (
        f"repos/{os.environ['GITHUB_REPOSITORY']}/actions/workflows/integration.yml/runs"
        f"?event=schedule&branch=main&head_sha={sha}&status=success&per_page=1"
    )
    runs = json.loads(subprocess.check_output(["gh", "api", endpoint], timeout=60))["workflow_runs"]
    return any(
        run["head_sha"] == sha
        and run["event"] == "schedule"
        and run["conclusion"] == "success"
        and run["id"] != int(os.environ["GITHUB_RUN_ID"])
        for run in runs
    )


def plan(scope: str, event: str, payload: dict, sha: str) -> set[str]:
    if git("rev-parse", "HEAD").decode().strip() != sha:
        raise ValueError("checkout does not match the event commit")
    if event == "pull_request":
        pr = payload["pull_request"]
        check(pr)
        if payload["action"] in {"edited", "ready_for_review"} and "base" not in payload.get(
            "changes", {}
        ):
            if scope != "ci":
                raise ValueError("metadata must not invoke production validation")
            return BASE.copy()
        selected = changed_checks(pr["base"]["sha"])
        if scope == "ci":
            selected.update(BASE)
    elif event == "push":
        if payload["after"] != sha:
            raise ValueError("push does not match checkout")
        selected = changed_checks(payload["before"])
        if payload["ref"] == "refs/heads/ha-runthrough":
            selected = HEAVY - {"production"}
        elif scope == "ci":
            # The standalone validation workflow owns the final main SHA and its artifacts.
            selected.discard("production")
    elif event == "schedule":
        selected = set() if scope == "ci" and nightly_done(sha) else HEAVY.copy()
    elif event == "workflow_dispatch":
        selected = HEAVY.copy()
    else:
        raise ValueError("unexpected event")
    if scope == "release":
        return INSTALL.copy() if "production" in selected else set()
    return selected


def summarize(scope: str, needs: dict) -> None:
    jobs = INSTALL if scope == "release" else BASE | HEAVY
    if set(needs) != jobs | {"plan"} or needs["plan"]["result"] != "success":
        raise ValueError("incomplete job graph or classification failed")
    selected = json.loads(needs["plan"]["outputs"]["checks"])
    if not isinstance(selected, list) or not set(selected) <= jobs:
        raise ValueError("invalid check plan")
    if scope == "release" and selected and set(selected) != INSTALL:
        raise ValueError("partial production plan")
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
    parser.add_argument("mode", choices=["plan", "summary"])
    parser.add_argument("scope", choices=["ci", "release"])
    args = parser.parse_args()
    if args.mode == "summary":
        summarize(args.scope, json.loads(os.environ["NEEDS"]))
        return
    payload = json.loads(Path(os.environ["GITHUB_EVENT_PATH"]).read_bytes())
    checks = plan(args.scope, os.environ["GITHUB_EVENT_NAME"], payload, os.environ["GITHUB_SHA"])
    result = json.dumps(sorted(checks))
    print(f"Selected checks: {result}")
    with open(os.environ["GITHUB_OUTPUT"], "a", encoding="utf-8") as output:
        print(f"checks={result}", file=output)


if __name__ == "__main__":
    main()
