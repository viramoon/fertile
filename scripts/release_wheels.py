"""Fetch only locked wheels for the installed runtime. Use the finance build Python."""

from concurrent.futures import ThreadPoolExecutor
from email.parser import BytesParser
import importlib
import importlib.metadata
import json
import os
from pathlib import Path
import re
import shutil
import subprocess
import sys
import tempfile
import tomllib
from urllib.parse import urlsplit
from zipfile import ZipFile

sys.path.insert(0, str(Path(__file__).resolve().parent))
from release_identity import RESEARCH_WHEELS, digest, require

REPO = Path(__file__).resolve().parents[1]


def normalize(name):
    return re.sub(r"[-_.]+", "-", name).lower()


def installed(venv):
    packages = {}
    for item in importlib.metadata.distributions(path=[str(venv / "lib/python3.12/site-packages")]):
        name = normalize(item.metadata["Name"])
        require(name not in packages, f"duplicate installed package {name}")
        packages[name] = item.version
    return packages


def select(package, tags):
    utils = importlib.import_module("packaging.utils")
    choices = []
    name, version = package["name"], package["version"]
    for info in package["wheels"]:
        url = urlsplit(info["url"])
        filename = Path(url.path).name
        require(
            url.scheme == "https" and url.netloc == "files.pythonhosted.org", "unexpected registry"
        )
        parsed, release, _, available = utils.parse_wheel_filename(filename)
        require(parsed == name and str(release) == version, f"unbound wheel {filename}")
        for tag in available:
            if tag in tags:
                checksum = (
                    info["hashes"]["sha256"]
                    if "hashes" in info
                    else info["hash"].removeprefix("sha256:")
                )
                require(re.fullmatch("[a-f0-9]{64}", checksum), "invalid locked digest")
                choices.append((tags[tag], filename, checksum, info["url"]))
    require(choices, f"no compatible binary for {name} {version}")
    _, filename, sha, address = min(choices)
    return {"name": name, "version": version, "file": filename, "sha256": sha, "url": address}


def download(row, cache):
    path = cache / row["file"]
    if not path.is_file():
        with tempfile.TemporaryDirectory(dir=cache) as tmp:
            part = Path(tmp) / "wheel"
            subprocess.run(
                [
                    "curl",
                    "--proto",
                    "=https",
                    "-fsSL",
                    "--retry",
                    "5",
                    "--retry-all-errors",
                    "--max-time",
                    "600",
                    "-o",
                    part,
                    row["url"],
                ],
                check=True,
            )
            require(digest(part) == row["sha256"], f"wrong checksum for {row['file']}")
            part.replace(path)
    require(not path.is_symlink() and digest(path) == row["sha256"], "invalid cached dependency")
    return path


def inventory(wheel):
    with ZipFile(wheel) as archive:
        (key,) = (n for n in archive.namelist() if n.endswith(".dist-info/METADATA"))
        meta = BytesParser().parsebytes(archive.read(key), headersonly=True)
        license_text = meta.get("License-Expression") or meta.get("License") or ""
        if str(license_text).strip().upper() in ("", "UNKNOWN"):
            license_text = next(
                (v for v in meta.get_all("Classifier", []) if v.startswith("License :: ")), ""
            )
        license_files = sorted(
            entry.filename
            for entry in archive.infolist()
            if entry.file_size and re.search(r"(?i)(licen[cs]e|notice|copying)", entry.filename)
        )
        require(license_text or license_files, f"missing license evidence for {wheel.name}")
        return {
            "name": normalize(meta["Name"]),
            "version": meta["Version"],
            "license": str(license_text or "See wheel license files").strip().splitlines()[0],
            "license_files": license_files,
        }


def compatible_platform(name):
    if name in {"any", "manylinux1_x86_64", "manylinux2010_x86_64", "manylinux2014_x86_64"}:
        return True
    tag = re.fullmatch(r"manylinux_2_(\d+)_x86_64", name)
    return bool(tag and int(tag[1]) <= 36)


def locked_rows(runtime):
    packages = tomllib.loads((REPO / "finance/uv.lock").read_text())["package"]
    index = {(p["name"], p["version"]): p for p in packages}
    supervisor = tomllib.loads((REPO / "deploy/pylock.supervisor.toml").read_text())["packages"]
    expected = (REPO / "deploy/supervisor-requirements.txt").read_text().lower().splitlines()
    require(
        sorted(expected) == sorted(f"{p['name']}=={p['version']}" for p in supervisor),
        "supervisor requirements differ from offline lock",
    )
    tags = {
        tag: rank
        for rank, tag in enumerate(importlib.import_module("packaging.tags").sys_tags())
        if compatible_platform(tag.platform)
    }
    return [
        {"group": "venv", **select(index[(k, v)], tags)}
        for k, v in sorted(runtime.items())
        if k != "nautilus-trader"
    ] + [{"group": "supervisor", **select(p, tags)} for p in supervisor]


def gather(release, directory, cache, wheel_dir):
    cache.mkdir(parents=True, exist_ok=True)
    require(not cache.is_symlink(), "unsafe cache")
    proof = json.loads((release / "runtime/nautilus.json").read_bytes())
    wheel = wheel_dir / proof["wheel"]
    require(
        not wheel.is_symlink()
        and digest(wheel) == proof["sha256"]
        and digest(wheel_dir / "build.json") == digest(release / "runtime/nautilus.json"),
        "not the accepted native wheel",
    )
    runtime = installed(release / "runtime/venv")
    require(RESEARCH_WHEELS <= runtime.keys(), "missing locked research runtime dependencies")
    require(runtime["nautilus-trader"] == proof["inputs"]["version"], "Nautilus version mismatch")
    rows = locked_rows(runtime)
    with ThreadPoolExecutor(max_workers=5) as pool:
        files = list(pool.map(lambda item: download(item, cache), rows))
    files.append(wheel)
    rows.append(
        {
            "name": "nautilus-trader",
            "version": runtime["nautilus-trader"],
            "group": "venv",
            "file": wheel.name,
            "sha256": proof["sha256"],
        }
    )
    for item, source in zip(rows, files, strict=True):
        metadata = inventory(source)
        require(all(item[k] == metadata[k] for k in ("name", "version")), "wheel metadata mismatch")
        item.update(metadata)
        group = directory / item["group"]
        group.mkdir(parents=True, exist_ok=True)
        try:
            os.link(source, group / source.name)
        except OSError:
            shutil.copyfile(source, group / source.name)
    return rows
