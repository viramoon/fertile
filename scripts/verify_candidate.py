"""Public artifact gate. Read the exact tarballs, never execute their contents."""

import argparse
import hashlib
import json
import os
from pathlib import Path
import re
import subprocess
import sys
import tarfile
from tempfile import TemporaryDirectory
from zipfile import ZipFile

sys.path.insert(0, str(Path(__file__).resolve().parent))
import approved_wheels
import release_control as protocol
import release_notices
import release_wheels
from release_bundle import REPO, check_audit, registry_coverage, require_sources
from release_identity import (
    RESEARCH_WHEELS,
    digest,
    handoff_digests,
    require,
    tree_digest,
    verify_builder,
    verify_research_tools,
)

PATH_MARKERS = (
    b"/home/runner/",
    b"/github/workspace/",
    b"/workspace/",
    b"/root/.cargo/",
    b"/home/builder/",
    b"/work/scratch/",
)


def inspect_stream(source, name, *, service=False):
    # Native Rust builds can contain absolute crate paths even after strip.
    markers = PATH_MARKERS
    if service:
        markers += (b"/tools/cargo/registry/", b"/.cargo/registry/", b"/cache/build/.work-")
    previous = b""
    sha = hashlib.sha256()
    while block := source.read(1024**2):
        sha.update(block)
        window = previous + block
        require(not any(marker in window for marker in markers), f"build path in {name}")
        previous = window[-64:]
    return sha.hexdigest()


# The common Debian 12 / Ubuntu 24.04 distribution relies only on these SONAMEs.
SYSTEM_LIBRARIES = {
    "ld-linux-x86-64.so.2",
    "libc.so.6",
    "libcrypto.so.3",
    "libgcc_s.so.1",
    "libm.so.6",
    "libssl.so.3",
}


def compatible_glibc(listing):
    versions = [
        tuple(map(int, item.split("."))) for item in re.findall(r"Name: GLIBC_([0-9.]+)", listing)
    ]
    return bool(versions and max(versions) <= (2, 36) and "GLIBC_PRIVATE" not in listing)


def postgres_linkage(path):
    # Shared modules may import only backend symbols, with no libc dependency.
    listing = subprocess.check_output(
        ["readelf", "-hdWV", path], env={"LC_ALL": "C", "PATH": "/usr/bin:/bin"}, text=True
    )
    require(
        re.search(r"Class:\s+ELF64\b", listing)
        and re.search(r"Machine:\s+Advanced Micro Devices X86-64\b", listing)
        and ("GLIBC_" not in listing or compatible_glibc(listing))
        and "(RPATH)" not in listing
        and all("[$ORIGIN/../lib]" in line for line in listing.splitlines() if "(RUNPATH)" in line),
        f"incompatible PostgreSQL ELF: {path.name}",
    )


def service_linkage(path):
    """Inspect, but never execute, programs from the candidate."""
    listing = subprocess.check_output(
        ["readelf", "-hldWV", path], env={"LC_ALL": "C", "PATH": "/usr/bin:/bin"}, text=True
    )
    needed = set(re.findall(r"\(NEEDED\).*?\[([^\]]+)\]", listing))
    stacks = [line.split()[-2] for line in listing.splitlines() if "GNU_STACK" in line]
    require(
        re.search(r"Class:\s+ELF64\b", listing)
        and re.search(r"Machine:\s+Advanced Micro Devices X86-64\b", listing)
        and "[Requesting program interpreter: /lib64/ld-linux-x86-64.so.2]" in listing
        and "(RPATH)" not in listing
        and "(RUNPATH)" not in listing
        and "libc.so.6" in needed
        and needed <= SYSTEM_LIBRARIES
        and compatible_glibc(listing)
        and stacks == ["RW"]
        and "GNU_RELRO" in listing
        and "BIND_NOW" in listing,
        f"unsafe or incompatible service ELF: {path.name}",
    )


def files(folder, version):
    expected = {
        "RELEASE-NOTES.md",
        "install.sh",
        "manifest.json",
        "nautilus-source.tar.zst",
        protocol.archive_name(version),
    }
    require(folder.is_dir() and not folder.is_symlink(), "invalid candidate directory")
    require(
        {item.name for item in folder.iterdir()} == expected | {"SHA256SUMS"}, "unexpected assets"
    )
    for item in folder.iterdir():
        require(
            not item.is_symlink()
            and item.is_file()
            and item.stat().st_nlink == 1
            and 0 < item.stat().st_size < protocol.MAX_BYTES,
            f"invalid candidate file {item.name}",
        )
    sums = protocol.checksums(folder / "SHA256SUMS")
    require(sums.keys() == expected, "unexpected or missing checksum")
    for name in expected:
        require(digest(folder / name) == sums[name], f"checksum mismatch {name}")
    return sums


def inventory(folder):
    """Only call after verification. Include the digest of the checksum file itself."""
    checksums = folder / "SHA256SUMS"
    sums = protocol.checksums(checksums)
    sums["SHA256SUMS"] = digest(checksums)
    return {
        name: {"bytes": (folder / name).stat().st_size, "sha256": sha}
        for name, sha in sorted(sums.items())
    }


def source_archive(path, release, notices):
    pending = dict(release_notices.source_files(release, notices))
    with subprocess.Popen(["zstd", "-qdc", path], stdout=subprocess.PIPE) as process:
        assert process.stdout is not None
        with process.stdout, tarfile.open(fileobj=process.stdout, mode="r|") as archive:
            for member in archive:
                require(member.name in pending and member.isreg(), "unexpected library source")
                original = pending.pop(member.name)
                stream = archive.extractfile(member)
                if stream is None:
                    raise ValueError("missing library source")
                actual = hashlib.sha256()
                while block := stream.read(1024**2):
                    actual.update(block)
                require(actual.hexdigest() == digest(original), f"different source {member.name}")
            require(not process.stdout.read().strip(b"\0"), "unexpected trailing data")
        require(process.wait() == 0 and not pending, "truncated library source")


def payload(directory, metadata):
    root = directory / "release"
    identity = metadata["release"]
    require(
        json.loads((root / "manifest.json").read_bytes()) == identity, "mixed release identities"
    )
    for name in ("bin", "static", "finance", "web", "fertile"):
        require(tree_digest(root / name) == identity["sha256"][name], f"incorrect tree {name}")
    require(handoff_digests(root) == identity["handoff"], "inconsistent service handoff evidence")
    if "drive_format" in identity or (root / "fertile/scripts/drive_migration.py").is_file():
        import drive_migration

        drive_migration.validate_release_gate(identity.get("drive_format"), repo_root=REPO)
    verify_research_tools(root, checkout=REPO)
    runtime = {row["name"] for row in metadata["wheelhouse"] if row["group"] == "venv"}
    require(RESEARCH_WHEELS <= runtime, "missing packaged research dependencies")
    for file in (root / "bin").iterdir():
        with file.open("rb") as binary:
            inspect_stream(binary, file.name, service=True)
        service_linkage(file)
    for folder in ("bin", "lib"):
        for file in (directory / "platform/postgres" / folder).iterdir():
            postgres_linkage(file)
    csv = (
        root
        / "finance/vendor/nautilus_trader/examples/backtest/example_01_load_bars_from_custom_csv/6EH4.XCME_1min_bars.csv"
    )
    require(
        csv.read_text()
        == "timestamp_utc;open;high;low;close;volume;pricetype\n"
        + "".join(f"2024-01-01 23:{n:02}:00;1.1;1.2;1.0;1.1;10;Last\n" for n in range(1, 10))
        and digest(root / "finance/config/collector/replay.csv")
        == digest(REPO / "finance/config/collector/replay.csv"),
        "unexpected replay data",
    )
    proof = root / "runtime/nautilus.json"
    require(digest(proof) == identity["nautilus"]["manifest_sha256"], "unexpected native receipt")
    native = json.loads(proof.read_bytes())
    require(identity["target"] == native["inputs"]["target"], "changed runtime target")
    verify_builder(identity["build_source"].get("builder", {}), identity["target"])
    pin = json.loads((REPO / "deploy/nautilus-wheel.json").read_bytes())
    origin = approved_wheels.wheel_producer(pin, identity["finance_commit"])
    require(
        native["github_repository"] == approved_wheels.PROJECT
        and native["github_sha"] == origin
        and native["github_run_id"] == str(pin["run"]),
        "wrong native build provenance",
    )
    expected = set()
    for row in metadata["wheelhouse"]:
        require(
            row["group"] in ("supervisor", "venv")
            and Path(row["file"]).name == row["file"]
            and row["file"].endswith(".whl"),
            "invalid wheel row",
        )
        path = directory / "wheelhouse" / row["group"] / row["file"]
        require(digest(path) == row["sha256"] and path not in expected, "invalid wheel inventory")
        require(
            all(row[key] == value for key, value in release_wheels.inventory(path).items()),
            "wheel metadata or license inventory mismatch",
        )
        expected.add(path)
    require(
        expected == {p for p in (directory / "wheelhouse").rglob("*") if p.is_file()},
        "unexpected wheel",
    )
    wheel = directory / "wheelhouse/venv" / native["wheel"]
    require(
        wheel in expected and digest(wheel) == native["sha256"] == identity["nautilus"]["sha256"],
        "different wheel",
    )
    with ZipFile(wheel) as archive:
        extensions = {}
        for name in archive.namelist():
            if name.endswith(".so"):
                with archive.open(name) as lib:
                    extensions[name] = inspect_stream(lib, name)
        require(extensions and extensions == native["extensions"], "different extensions")
    notices = directory / "notices"
    pin = release_notices.transport()
    require(
        json.loads((notices / "third-party.json").read_bytes())["rclone"] == pin
        and digest(directory / "platform/bin/rclone") == pin["binary_sha256"]
        and "Permission is hereby granted" in (notices / "rclone-README.txt").read_text(),
        "incorrect research transport or missing notice",
    )
    require(
        digest(notices / "LGPL-3") == digest(REPO / release_notices.UPSTREAM / "LICENSE")
        and "LGPL-3.0-or-later" in (notices / "NOTICE").read_text()
        and "GNU GENERAL PUBLIC LICENSE" in (notices / "GPL-3").read_text()
        and json.loads((notices / "third-party.json").read_bytes())["python_wheels"]
        == metadata["wheelhouse"],
        "broken license inventory",
    )


def verify(folder, commit, run):
    version = "v" + (REPO / "VERSION").read_text().strip()
    sums = files(folder, version)
    metadata = protocol.verify_release(folder, sums, version, commit)
    identity = metadata["release"]
    require_sources(identity)
    check_audit(metadata["review"])
    registry_coverage(metadata["review"]["security"])
    pin = json.loads((REPO / "deploy/nautilus-wheel.json").read_bytes())
    require(
        run.isdecimal() and identity["build_source"]["github_run_id"] == run, "wrong validation run"
    )
    require(
        pin["finance"] == identity["finance_commit"]
        and pin["result_sha256"] == metadata["acceptance"]["result_sha256"],
        "mismatched Finance approval",
    )
    for mode in ("release", "ci-pr"):
        receipt = metadata["acceptance"]["modes"][mode]
        require(
            all(
                pin["wheels"][mode][k] == receipt[k]
                for k in ("manifest_sha256", "sha256", "build_id")
            ),
            "unapproved wheel",
        )
    for name, sha in identity["dependency_sha256"].items():
        path = REPO / name.removeprefix("fertile/")
        require(
            path.resolve().is_relative_to(REPO) and digest(path) == sha, f"changed input {name}"
        )
    installer = folder / "install.sh"
    require(
        protocol.EMBED.sub(b"embedded=''", installer.read_bytes())
        == (REPO / "install.sh").read_bytes(),
        "installer mismatch",
    )
    with TemporaryDirectory() as tmp:
        temp = Path(tmp)
        protocol.write_control(installer, temp / "controller")
        require(
            protocol.controller_id(temp / "controller")
            == metadata["controller_sha256"]
            == protocol.controller_id(REPO),
            "control mismatch",
        )
        with (folder / metadata["asset"]).open("rb") as stream:
            protocol.unpack(stream, temp, metadata["files"])
        payload(temp, metadata)
        source_archive(folder / "nautilus-source.tar.zst", identity, temp / "notices")
    print("Verified", commit, identity["release_id"], metadata["sha256"])
    return metadata


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("candidate", type=Path)
    parser.add_argument(
        "--run", default=os.getenv("GITHUB_RUN_ID"), required="GITHUB_RUN_ID" not in os.environ
    )
    options = parser.parse_args()
    report = verify(options.candidate, os.environ["GITHUB_SHA"], options.run)
    # The Actions log is usable without downloading the large binary archive.
    # Keep the file allowlist and do not print configuration, paths, or the environment.
    print("VERIFIED_ASSETS", json.dumps(inventory(options.candidate), sort_keys=True))
    identity = report["release"]
    print("VERIFIED_PAYLOAD", json.dumps(identity["sha256"], sort_keys=True))
    summary = {
        "commit": identity["fertile_commit"],
        "release_id": identity["release_id"],
        "builder": identity["build_source"]["builder"],
        "mode": identity["build_mode"],
        "high_precision": identity["high_precision"],
        "files": len(report["files"]),
        "installed_files_bytes": report["installed_files_bytes"],
        "wheels": len(report["wheelhouse"]),
        "wheel_sha256": identity["nautilus"]["sha256"],
        "controller_sha256": report["controller_sha256"],
        "result_sha256": report["acceptance"]["result_sha256"],
    }
    print("VERIFIED_BUILD", json.dumps(summary, sort_keys=True))
    security = report["review"]["security"]
    print(
        "VERIFIED_AUDIT",
        json.dumps(
            {key: security[key] for key in ("checked_at", "database", "status", "registry")},
            sort_keys=True,
        ),
    )
    for mode in ("ci-pr", "release"):
        metrics = report["acceptance"]["modes"][mode]["metrics"]
        print("VERIFIED_REPLAY", mode, json.dumps(metrics, sort_keys=True))
