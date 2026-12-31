"""Build once from the accepted deployment and native receipts, never from a mutable ref."""

import argparse
from datetime import UTC, datetime, timedelta
import json
import os
from pathlib import Path
import re
import shutil
import subprocess
import sys
import tarfile
import tempfile
import tomllib
from zipfile import ZipFile

sys.path.insert(0, str(Path(__file__).resolve().parent))
import release_control as protocol
from release_identity import COMMIT, digest, require, verify_builder
import release_notices
import release_wheels

REPO = Path(__file__).resolve().parents[1]
PG_PROGRAMS = (
    "createdb",
    "createuser",
    "dropdb",
    "dropuser",
    "initdb",
    "pg_controldata",
    "pg_ctl",
    "pg_dump",
    "pg_dumpall",
    "pg_isready",
    "pg_restore",
    "postgres",
    "psql",
)


def public_files(directory, prefix, skipped=()):
    for path in sorted(directory.rglob("*")):
        child = path.relative_to(directory)
        if "__pycache__" in child.parts or child.parts[0] in skipped:
            continue
        require(not path.is_symlink(), f"unexpected link in {prefix}/{child}")
        if path.is_file():
            yield f"{prefix}/{child}", path


def platform_files(root, pg, identity):
    python = (root / "bin/python3").resolve()
    require(digest(python) == identity["python_binary_sha256"], "interpreter digest mismatch")
    yield "platform/python/bin/python3.12", python
    lib = python.parents[1] / "lib"
    yield "platform/python/lib/libpython3.12.so.1.0", lib / "libpython3.12.so.1.0"
    yield from public_files(
        lib / "python3.12",
        "platform/python/lib/python3.12",
        ("site-packages", "ensurepip", "test", "idlelib", "tkinter", "turtledemo"),
    )
    yield "platform/bin/uv", (root / "bin/uv").resolve()
    for name in PG_PROGRAMS:
        yield "platform/postgres/bin/" + name, pg / "bin" / name
    for path in sorted((pg / "lib").glob("*.so")):
        if not path.is_symlink():
            yield "platform/postgres/lib/" + path.name, path
    pq = (pg / "lib/libpq.so.5").resolve()
    require(pq.parent == pg / "lib", "unexpected libpq location")
    yield "platform/postgres/lib/libpq.so.5", pq
    yield from public_files(pg / "share", "platform/postgres/share", ("doc", "man"))


def research_transport(scratch):
    pin = release_notices.transport()
    version, checksum = pin["version"], pin["archive_sha256"]
    name = f"rclone-v{version}-linux-amd64"
    archive = scratch / "rclone.zip"
    protocol._download_https(
        f"https://downloads.rclone.org/v{version}/{name}.zip", archive, checksum
    )
    binary = scratch / "rclone"
    with ZipFile(archive) as package:
        with package.open(name + "/rclone") as source, binary.open("xb") as target:
            shutil.copyfileobj(source, target)
        (scratch / "notices/rclone-README.txt").write_bytes(package.read(name + "/README.txt"))
    require(digest(binary) == pin["binary_sha256"], "rclone binary checksum mismatch")
    binary.chmod(0o755)
    return binary


def entries(root, pg, release, scratch, identity):
    yield "release/manifest.json", release / "manifest.json"
    yield "release/runtime/nautilus.json", release / "runtime/nautilus.json"
    for name in ("bin", "static", "web", "finance", "fertile"):
        yield from public_files(release / name, "release/" + name)
    yield "platform/bin/rclone", research_transport(scratch)
    for name in ("wheelhouse", "notices"):
        yield from public_files(scratch / name, name)
    yield from platform_files(root, pg, identity)


def compress(target, files):
    index = {}
    with (
        target.open("xb") as destination,
        subprocess.Popen(
            ["zstd", "-q", "-5", "-T2", "-c"], stdin=subprocess.PIPE, stdout=destination
        ) as process,
    ):
        assert process.stdin is not None
        with process.stdin, tarfile.open(fileobj=process.stdin, mode="w|") as archive:
            for name, path in files:
                protocol.safe_member(name)
                require(name not in index, "duplicate payload entry")
                mode = 0o755 if path.stat().st_mode & 0o111 else 0o644
                index[name] = {"sha256": digest(path), "size": path.stat().st_size, "mode": mode}
                protocol.add(archive, name, path)
        require(process.wait() == 0, "zstd compression failed")
    return index


def require_sources(identity):
    for name, path in (
        ("fertile", REPO),
        ("finance", REPO / "finance"),
        ("web", REPO / "web"),
        ("frontend", REPO / "frontend"),
        ("nautilus", REPO / release_notices.UPSTREAM),
    ):
        actual = subprocess.check_output(
            ["git", "-C", path, "rev-parse", "HEAD"], text=True
        ).strip()
        require(actual == identity[name + "_commit"], f"source mismatch {name}")
        subprocess.run(["git", "-C", path, "diff", "--exit-code", "HEAD", "--"], check=True)


RUST_LOCKS = {"nautilus": "vendor/nautilus_trader/Cargo.lock", "finance": "Cargo.lock"}


def registry_coverage(security):
    """Reconcile both registry scans with the actual locks in the validation checkout."""
    registry = security.get("registry", {})
    require(registry.keys() == RUST_LOCKS.keys(), "missing registry coverage")
    for project, name in RUST_LOCKS.items():
        path = REPO / "finance" / name
        packages = tomllib.loads(path.read_text(encoding="utf-8"))["package"]
        versions = {
            (row["name"], row["version"])
            for row in packages
            if row.get("source") == "registry+https://github.com/rust-lang/crates.io-index"
        }
        git_packages = [
            {key: row[key] for key in ("name", "version", "source")}
            for row in packages
            if row.get("source", "").startswith("git+")
        ]
        check = registry[project]
        withdrawn = [(row["name"], row["version"]) for row in check["yanked"]]
        warnings = security["warnings" if project == "nautilus" else "finance_warnings"]
        require(
            digest(path) == security["locks"][name]
            and check.get("git_packages", []) == git_packages
            and 0 < len(versions) == check["registry_packages"]
            and len(withdrawn) == len(set(withdrawn)) == warnings.get("yanked", 0)
            and set(withdrawn) <= versions,
            f"inconsistent registry coverage: {project}",
        )


# Match the pinned Finance tag grammar. Only selected releases carry a
# published_at timestamp. GitHub drafts and unrelated rows are never snapshots.
PREVIEW_TAG = re.compile(r"v[0-9]+\.[0-9]+\.[0-9]+-?(?:rc|alpha|beta)\.?[0-9]+")
PUBLISHED_AT = re.compile(
    r"\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}(?:\.\d+)?(?:Z|[+-]\d{2}:[0-5]\d)",
    re.ASCII | re.IGNORECASE,
)


def valid_publication_time(value):
    if not isinstance(value, str) or not PUBLISHED_AT.fullmatch(value):
        return False
    try:
        datetime.fromisoformat(value.upper())
    except ValueError:
        return False
    return True


def validate_upstream(upstream):
    # The pinned Finance script always queries both endpoints. It omits
    # preview only when the recent releases contain no matching prerelease.
    for key in ("pinned", "stable", "preview"):
        if key == "preview" and key not in upstream:
            continue
        snapshot = upstream.get(key)
        tags = PREVIEW_TAG if key == "preview" else protocol.VERSION
        require(
            isinstance(snapshot, dict)
            and isinstance(snapshot.get("tag"), str)
            and snapshot["tag"].isascii()
            and tags.fullmatch(snapshot["tag"])
            and isinstance(snapshot.get("commit"), str)
            and COMMIT.fullmatch(snapshot["commit"])
            and (
                key == "pinned"
                or isinstance(snapshot.get("diff"), dict)
                and valid_publication_time(snapshot.get("published_at"))
            )
            and (key != "preview" or snapshot.keys() == upstream["stable"].keys()),
            f"invalid upstream {key} snapshot",
        )


def current_audit(review):
    require(review["adverse"] == [], "resolve adverse package statuses before publication")
    checked = datetime.fromisoformat(review["security"]["checked_at"])
    require(
        checked.tzinfo is not None
        and timedelta(0) <= datetime.now(UTC) - checked < timedelta(days=7),
        "revalidate stale audit",
    )


def check_audit(review):
    """Block incomplete or failed scans. A complete scan may still report findings."""
    current_audit(review)
    security = review["security"]
    registry = security.get("registry", {})
    require(registry.keys() == RUST_LOCKS.keys(), "missing registry coverage")
    rust, python = security["advisories"], security["python"]
    finance = review["finance_advisories"]
    require(
        isinstance(rust, list)
        and isinstance(python, list)
        and isinstance(finance, list)
        and all(row["id"] and type(row["in_build_tree"]) is bool for row in rust)
        and all(row["id"] for row in python)
        and all(finance)
        and security["in_build_tree"] == sum(row["in_build_tree"] for row in rust)
        and security["finance_vulnerabilities"] >= len(finance)
        and bool(security["finance_vulnerabilities"]) == bool(finance)
        and COMMIT.fullmatch(security["database"]),
        "incomplete dependency audit",
    )
    findings = (
        rust
        or python
        or finance
        or any(check["yanked"] for check in registry.values())
        or any(security["warnings"].values())
        or any(security["finance_warnings"].values())
    )
    require(
        security["status"] == ("review_required" if findings else "no_known_vulnerabilities"),
        "failed or inconsistent dependency audit",
    )


def audit_summary(folder, identity):
    def report(name):
        return json.loads((folder / (name + ".json")).read_bytes())

    security = report("security")
    registry_coverage(security)
    reports = {project: report(project + "-rustsec") for project in RUST_LOCKS}
    for project, scan in reports.items():
        raw = scan["warnings"].get("yanked", [])
        require(
            sorted((item["package"]["name"], item["package"]["version"]) for item in raw)
            == sorted(
                (item["name"], item["version"]) for item in security["registry"][project]["yanked"]
            ),
            "withdrawals differ from scanner output",
        )
    python = report("uv-audit")
    rust = reports["nautilus"]["vulnerabilities"]["list"]
    require(
        sorted((r["advisory"]["id"], r["package"]["name"], r["package"]["version"]) for r in rust)
        == sorted((r["id"], r["package"], r["version"]) for r in security["advisories"])
        and sorted(
            (r["id"], r["dependency"]["name"], r["dependency"]["version"])
            for r in python["vulnerabilities"]
        )
        == sorted((r["id"], r["name"], r["version"]) for r in security["python"]),
        "advisories differ from scanner output",
    )
    upstream = report("upstream")
    validate_upstream(upstream)
    source = release_notices.nautilus_remote(REPO / "finance")
    official = "https://github.com/nautechsystems/nautilus_trader.git"
    origins = {"source_url": source, "upstream_url": official}
    # The previously pinned official checkout predates explicit source URLs.
    if source != official or origins.keys() & upstream.keys():
        require(
            all(upstream.get(k) == v for k, v in origins.items()),
            "Nautilus report does not match the declared source and upstream",
        )
    finance = reports["finance"]["vulnerabilities"]["list"]
    require(
        upstream["pinned"]["commit"] == identity["nautilus_commit"]
        and upstream["auto_upgrade"] is False
        and len(finance) == security["finance_vulnerabilities"],
        "dependency review is for another checkout",
    )
    for name in ("Cargo.lock", "vendor/nautilus_trader/Cargo.lock", "uv.lock"):
        require(
            security["locks"][name] == identity["dependency_sha256"]["finance/" + name],
            "reviewed lock mismatch",
        )
    review = {
        "security": security,
        "finance_advisories": sorted({item["advisory"]["id"] for item in finance}),
        "adverse": python["adverse_statuses"],
        "upstream": {
            **origins,
            "pinned": upstream["pinned"],
            "stable": upstream["stable"],
            "preview": upstream.get("preview"),
            "auto_upgrade": upstream["auto_upgrade"],
        },
    }
    check_audit(review)
    return review


def build(args):
    root = args.root.resolve()
    release = (root / "current").resolve(strict=True)
    identity = json.loads((release / "manifest.json").read_bytes())
    require(
        release.parent == root / "releases"
        and release.name == identity["fertile"]
        and identity["format"] == 2
        and identity["build_mode"] == "release"
        and identity["high_precision"] is True,
        "expected activated release build",
    )
    verify_builder(identity["build_source"].get("builder", {}), identity["target"])
    require_sources(identity)
    subprocess.run(
        [
            sys.executable,
            "-I",
            "-B",
            REPO / "scripts/release-manifest.py",
            "verify",
            release,
            identity["fertile"],
            *(identity["components"][name] for name in ("finance", "web", "frontend")),
        ],
        check=True,
    )
    pg = root / "tools/portable" / ("postgresql-" + identity["toolchain"]["postgres"])
    require((pg / "COPYRIGHT").is_file(), "bootstrap with FERTILE_PORTABLE_POSTGRES=1")
    version = "v" + identity["fertile_version"]
    proof = json.loads((release / "runtime/nautilus.json").read_bytes())
    report = json.loads(args.comparison.read_bytes())
    target = args.output.absolute()
    require(not target.exists(), "use a fresh output directory")
    target.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(dir=target.parent) as temp:
        scratch = Path(temp)
        out = scratch / "output"
        out.mkdir()
        rows = release_wheels.gather(
            release, scratch / "wheelhouse", root / "cache/wheelhouse", args.wheel_dir.absolute()
        )
        release_notices.build(scratch / "notices", pg, rows, proof, identity)
        release_notices.library_source(
            out / "nautilus-source.tar.zst", identity, scratch / "notices"
        )
        asset = out / protocol.archive_name(version)
        files = compress(asset, entries(root, pg, release, scratch, identity))
        manifest = {
            "schema": 1,
            "release": identity,
            "acceptance": report,
            "review": audit_summary(args.audit, identity),
            "asset": asset.name,
            "sha256": digest(asset),
            "compressed_size": asset.stat().st_size,
            "files": files,
            "controller_sha256": protocol.controller_id(REPO),
            "installed_files_bytes": sum(row["size"] for row in files.values()),
            "wheelhouse": rows,
        }
        (out / "manifest.json").write_text(json.dumps(manifest, sort_keys=True, indent=2) + "\n")
        (out / "install.sh").write_bytes(protocol.installer(REPO))
        (out / "install.sh").chmod(0o755)
        (out / "RELEASE-NOTES.md").write_text(
            f"# Fertile {version}\n\n"
            f"候选提交 {identity['fertile']}。以 SHA256SUMS、Sigstore 证明与 GitHub Release 标签核准正式发布。\n\n"
            "在 Ubuntu 24.04 x86_64 构建。Ubuntu 24.04 与 Debian 12 使用同一份发布包。\n\n"
            f"交易核心 {identity['nautilus_commit']}，优化构建，128 位高精度。"
            f"Wheel SHA-256 为 {proof['sha256']}。\n\n"
            "本包使用 NautilusTrader，适用 LGPL-3.0-or-later。对应源码见同页 nautilus-source.tar.zst。"
            "安装前验证签名和摘要。首次启动为本机 replay。升级前按部署手册备份、排空并核对数据兼容性。\n\n"
            f"[本版变更](https://github.com/viramoon/fertile/blob/{identity['fertile']}/RELEASES.md) · "
            f"[安装、首次信任及恢复](https://github.com/viramoon/fertile/blob/{identity['fertile']}/deploy/installation.md) · "
            f"[热升级范围](https://github.com/viramoon/fertile/blob/{identity['fertile']}/deploy/hot-upgrade.md)\n"
        )
        sums = {}
        for file in sorted(out.iterdir()):
            require(file.stat().st_size < protocol.MAX_BYTES, "exceeds asset size limit")
            sums[file.name] = digest(file)
        (out / "SHA256SUMS").write_text("".join(f"{sha}  {name}\n" for name, sha in sums.items()))
        protocol.verify_release(out, sums, version, identity["fertile"])
        out.rename(target)
    print((target / "SHA256SUMS").read_text(), end="")


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--root", type=Path, required=True)
    parser.add_argument("--wheel-dir", type=Path, required=True)
    parser.add_argument("--comparison", type=Path, required=True)
    parser.add_argument("--audit", type=Path, required=True)
    parser.add_argument("--output", type=Path, required=True)
    build(parser.parse_args())
