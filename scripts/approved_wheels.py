"""Pin a successful Finance run for review or consume the reviewed bytes without rebuilding."""

import argparse
import hashlib
import importlib
import json
import os
from pathlib import Path
import re
import shutil
import stat
import subprocess
import sys
from tempfile import TemporaryDirectory
import time
from zipfile import ZipFile

sys.path.insert(0, str(Path(__file__).resolve().parent))
from release_identity import (
    COMMIT,
    DEBIAN_ABI,
    DIGEST,
    UBUNTU_BUILDER,
    digest,
    fingerprint,
    require,
)

REPO = Path(__file__).resolve().parents[1]
PIN = REPO / "deploy/nautilus-wheel.json"
PROJECT = "viramoon/finance"
MODES = ("ci-pr", "release")
REPORTS = ("nautilus-comparison", "evidence-ci-pr", "evidence-release")
NAMES = (*REPORTS, "nautilus-ci-pr", "nautilus-release")


def api(endpoint):
    return json.loads(
        subprocess.check_output(["gh", "api", f"repos/{PROJECT}/actions/{endpoint}"], timeout=90)
    )


def archive_file(endpoint, file):
    command = ["gh", "api", f"repos/{PROJECT}/actions/{endpoint}"]
    with file.open("xb") as out:
        # A redirect error may include a temporary blob signature. Never print it.
        for attempt in range(3):
            if attempt:
                time.sleep(2**attempt)
                out.seek(0)
                out.truncate()
            try:
                result = subprocess.run(command, stdout=out, stderr=subprocess.PIPE, timeout=900)
            except subprocess.TimeoutExpired:
                continue
            if result.returncode == 0:
                return
        raise ValueError(
            f"GitHub Actions download failed for {endpoint}, check Actions read access"
        )


def run_identity(run, commit):
    require(
        run["repository"]["full_name"] == PROJECT
        and run["head_repository"]["full_name"] == PROJECT
        and run["path"] == ".github/workflows/nautilus-wheel.yml"
        and run["event"] in ("push", "workflow_dispatch")
        and run["head_branch"] == "main"
        and run["head_sha"] == commit
        and COMMIT.fullmatch(commit)
        and run["status"] == "completed"
        and run["conclusion"] == "success",
        "expected a successful Finance main Wheel workflow at the recorded producer commit",
    )
    return {
        "repository": PROJECT,
        "run": run["id"],
        "attempt": run["run_attempt"],
        "finance": commit,
    }


def artifacts(run_id, commit):
    approval = run_identity(api(f"runs/{run_id}"), commit)
    require(approval["run"] == run_id, "wrong run")
    rows = api(f"runs/{run_id}/artifacts?per_page=100")["artifacts"]
    selected = {}
    for name in NAMES:
        (row,) = [r for r in rows if r["name"] == name]
        require(
            not row["expired"]
            and row["workflow_run"]["id"] == run_id
            and row["workflow_run"]["head_sha"] == commit
            and row["digest"].startswith("sha256:")
            and DIGEST.fullmatch(row["digest"][7:])
            and 0 < row["size_in_bytes"] < 2_000_000_000,
            "expired or unbound wheel evidence, review a new Finance run",
        )
        selected[name] = {k: row[k] for k in ("id", "digest", "size_in_bytes")}
    return approval | {"artifacts": selected}


def download(row, folder, *, archives=None):
    folder.mkdir()
    with TemporaryDirectory(dir=folder.parent) as cache:
        file = Path(cache) / "payload"
        if archives:
            file = archives / f"{row['id']}.zip"
            require(file.is_file() and not file.is_symlink(), "missing local archive")
        else:
            archive_file(f"artifacts/{row['id']}/zip", file)
        require(
            file.stat().st_size == row["size_in_bytes"]
            and "sha256:" + digest(file) == row["digest"],
            "artifact archive integrity failure",
        )
        with ZipFile(file) as archive:
            names = archive.namelist()
            if folder.name == "nautilus-comparison":
                allowed = {"accepted.json"}
            elif folder.name in ("evidence-ci-pr", "evidence-release"):
                allowed = {"cold.json", "result.json", "warm.json"}
            else:
                (wheel,) = [name for name in names if name.endswith(".whl")]
                allowed = {"source-commit", "SHA256SUMS", "build.json", wheel}
            require(
                len(names) == len(allowed) and set(names) == allowed, "unexpected archive members"
            )
            for member in archive.infolist():
                name = member.filename
                require(
                    Path(name).name == name
                    and "\\" not in name
                    and not stat.S_ISLNK(member.external_attr >> 16)
                    and 0 < member.file_size < (2_000_000_000 if name.endswith(".whl") else 2**20),
                    "unsafe artifact member",
                )
                with archive.open(member) as source, (folder / name).open("xb") as dest:
                    shutil.copyfileobj(source, dest, length=2**20)


def proposal(approval, directory):
    report = directory / "nautilus-comparison/accepted.json"
    comparison = json.loads(report.read_bytes())
    require(
        comparison["finance"] == approval["finance"]
        and comparison["exact_match"] is True
        and comparison["golden_match"] is True
        and DIGEST.fullmatch(comparison["result_sha256"]),
        "unapproved business comparison",
    )
    wheels = {}
    for mode in MODES:
        selected = comparison["modes"][mode]
        evidence = json.loads((directory / ("evidence-" + mode) / "result.json").read_bytes())
        proof = evidence["build"]
        manifest = (json.dumps(proof, indent=2, sort_keys=True) + "\n").encode()
        inputs = proof["inputs"]
        require(
            evidence["finance"] == approval["finance"]
            and evidence["fixture"] == comparison["fixture"]
            and fingerprint(evidence["result"]) == comparison["result_sha256"]
            and proof["github_repository"] == PROJECT
            and proof["github_sha"] == approval["finance"]
            and proof["github_run_id"] == str(approval["run"])
            and selected["manifest_sha256"]
            == evidence["wheel_manifest_sha256"]
            == hashlib.sha256(manifest).hexdigest()
            and DIGEST.fullmatch(selected["sha256"])
            and selected["sha256"] == proof["sha256"]
            and selected["size"] == proof["size"]
            and selected["build_id"] == proof["build_id"] == fingerprint(inputs)
            and inputs["mode"] == mode
            and inputs["high_precision"] is True
            and inputs["source"]
            == subprocess.check_output(
                ["git", "-C", REPO / "finance", "rev-parse", "HEAD:vendor/nautilus_trader"],
                text=True,
            ).strip(),
            f"wrong profile or origin for {mode}",
        )
        wheels[mode] = {key: selected[key] for key in ("build_id", "sha256", "manifest_sha256")}
    require(wheels["ci-pr"]["sha256"] != wheels["release"]["sha256"], "duplicate wheel")
    return {
        **approval,
        "comparison_sha256": digest(report),
        "result_sha256": comparison["result_sha256"],
        "wheels": wheels,
    }


def bind_reports(approval, directory):
    expected = proposal(approval, directory)
    for mode in MODES:
        selected = expected["wheels"][mode]
        folder = directory / ("nautilus-" + mode)
        file = folder / "build.json"
        (wheel,) = folder.glob("*.whl")
        proof = json.loads(file.read_bytes())
        require(
            selected["manifest_sha256"] == digest(file)
            and selected["sha256"] == digest(wheel)
            and wheel.name == proof["wheel"]
            and wheel.stat().st_size == proof["size"]
            and (folder / "source-commit").read_text().strip() == proof["inputs"]["source"]
            and (folder / "SHA256SUMS").read_text() == f"{proof['sha256']}  {wheel.name}\n",
            f"reviewed evidence does not match actual {mode} artifact",
        )
    return expected


def stage(directory, approval, *, draft=False, archives=None):
    directory.mkdir(parents=True, exist_ok=True)
    require(not any(directory.iterdir()), "provide an empty external directory")
    # A review proposal is generated from three small, independent reports.
    # Both production paths require both actual archives and compare every byte.
    for name in REPORTS if draft else NAMES:
        download(approval["artifacts"][name], directory / name, archives=archives)
    return proposal(approval, directory) if draft else bind_reports(approval, directory)


def service_change(producer, consumer):
    """Prove a narrow exception using both complete Git trees, not path filters from a PR."""
    require(COMMIT.fullmatch(producer) and COMMIT.fullmatch(consumer), "invalid Finance commit")
    git = ["git", "--no-replace-objects", "-C", REPO / "finance"]
    require(
        producer != consumer
        and subprocess.run(
            [*git, "merge-base", "--is-ancestor", producer, consumer], check=False
        ).returncode
        == 0,
        "reuse requires a verified Finance ancestor and a complete checkout",
    )

    def tree(sha):
        records = subprocess.check_output([*git, "ls-tree", "-rz", "--full-tree", sha])
        files = {}
        for entry in records.split(b"\0"):
            if entry:
                info, path = entry.split(b"\t", 1)
                files[path.decode("utf-8")] = info.decode("ascii")
        return files

    old = tree(producer)
    new = tree(consumer)
    require(old.keys() == new.keys(), "file set changed, require new Wheel validation")
    changed = sorted(name for name in old if old[name] != new[name])
    for name in changed:
        require(
            old[name].startswith("100644 blob ")
            and new[name].startswith("100644 blob ")
            and re.fullmatch(r"(crates/[^/]+/src/.*\.rs|docs/.*\.md)", name),
            f"require new Wheel validation for {name}",
        )
    return {
        "producer": producer,
        "changed": changed,
        "unchanged_tree_sha256": fingerprint({k: v for k, v in old.items() if new[k] == v}),
    }


def for_consumer(approval, sha):
    require("reuse" not in approval, "expected original Finance approval")
    if approval["finance"] == sha:
        return approval
    return {**approval, "finance": sha, "reuse": service_change(approval["finance"], sha)}


def wheel_producer(pin, sha):
    require(pin["finance"] == sha and pin["repository"] == PROJECT, "stale wheel pin")
    if "reuse" not in pin:
        return sha
    origin = pin["reuse"]["producer"]
    require(pin["reuse"] == service_change(origin, sha), "different Finance reuse proof")
    return origin


def match_consumer(producer, consumer):
    """Allow only the reviewed Debian-to-Ubuntu change of native build environment."""
    require(
        all(producer["target"][k] == v for k, v in DEBIAN_ABI.items())
        and all(consumer["target"][k] == v for k, v in UBUNTU_BUILDER.items()),
        "unexpected wheel producer or consumer",
    )
    native = {k: consumer["toolchain"][k] for k in ("ld", "native_packages")}
    expected = {
        **producer,
        "target": producer["target"] | UBUNTU_BUILDER,
        "toolchain": producer["toolchain"] | native,
    }
    require(consumer == expected, "approved Wheel inputs differ on Ubuntu")


def consume(directory, pin):
    # Called in the clean Finance checkout after fetch and bind_reports.
    # Keep the original producer's receipt and build ID intact.
    mode = os.environ["BUILD_MODE"]
    selected = pin["wheels"][mode]
    require(
        selected["manifest_sha256"]
        == os.environ["FINANCE_WHEEL_MANIFEST_SHA256"]
        == digest(directory / "build.json")
        and subprocess.check_output(["git", "rev-parse", "HEAD"], text=True).strip()
        == pin["finance"],
        "unapproved Finance checkout or Wheel receipt",
    )
    proof = json.loads((directory / "build.json").read_bytes())
    require(
        proof["sha256"] == selected["sha256"] and proof["inputs"]["mode"] == mode,
        "wrong Wheel or build mode",
    )
    sys.path.insert(0, str(Path.cwd() / "scripts"))
    wheel = importlib.import_module("nautilus_wheel")
    match_consumer(proof["inputs"], wheel.inputs())
    return wheel.verify(
        directory, selected["build_id"], proof["inputs"], selected["manifest_sha256"]
    )


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(dest="action", required=True)
    draft = commands.add_parser("propose", help="Generate an external pin for manual review")
    draft.add_argument("--run", type=int, required=True)
    draft.add_argument(
        "--reuse-from",
        help="Explicit producer SHA if only existing service Rust files or docs changed",
    )
    draft.add_argument("--archives", type=Path, help="GitHub archive files named <artifact-id>.zip")
    for child in (
        draft,
        commands.add_parser("fetch"),
        commands.add_parser("verify"),
        commands.add_parser("consume"),
    ):
        child.add_argument("--directory", type=Path, required=True)
    args = parser.parse_args()
    directory = args.directory.resolve()
    require(not directory.is_relative_to(REPO), "keep binaries outside the repository")
    if args.action == "consume":
        require(args.directory.is_absolute() and args.directory == directory, "unsafe wheel path")
        print(consume(directory, json.loads(PIN.read_bytes())))
        return
    sha = subprocess.check_output(
        ["git", "-C", REPO / "finance", "rev-parse", "HEAD"], text=True
    ).strip()
    if args.action == "propose":
        origin = sha if args.reuse_from is None else args.reuse_from
        reports = stage(directory, artifacts(args.run, origin), archives=args.archives, draft=True)
        review = for_consumer(reports, sha)
        out = directory / PIN.name
        with out.open("x") as stream:
            stream.write(json.dumps(review, indent=2, sort_keys=True) + "\n")
        print(
            f"Draft from evidence only. Fetch must validate both wheels before use. Review {PIN.name}. Proposal at {out}"
        )
        return
    require(
        sha
        == subprocess.check_output(
            ["git", "-C", REPO, "rev-parse", "HEAD:finance"], text=True
        ).strip(),
        "Finance differs from the committed gitlink",
    )
    expected = json.loads(PIN.read_bytes())
    origin = wheel_producer(expected, sha)
    base = {k: expected[k] for k in ("repository", "run", "attempt", "artifacts")}
    base["finance"] = origin
    if args.action == "fetch":
        current = artifacts(base["run"], origin)
        require(current == base, "reviewed workflow metadata changed")
        actual = stage(directory, current)
    else:
        actual = bind_reports(base, directory)
    require(expected == for_consumer(actual, sha), "Wheel evidence differs from approval")
    print(f"Verified {PROJECT} run {base['run']} at {origin} for {sha}")


if __name__ == "__main__":
    main()
