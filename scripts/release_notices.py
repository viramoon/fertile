"""Produce a redistributable inventory and separate corresponding library source archive."""

import json
import os
from pathlib import Path
import re
import shutil
import subprocess
import tarfile

from release_control import add
from release_identity import digest, require

UPSTREAM = "finance/vendor/nautilus_trader"
REPO = Path(__file__).resolve().parents[1]
IBAPI_LICENSE = "a871ee487f4cc317c9312ed0ee91fb3718fe8bf8436259e5d8a9d54ce71a5bbf"
PUBLIC_UV = {
    "LICENSE-APACHE": "c71d239df91726fc519c6eb72d318ec65820627232b2f796219e87dcf35d0ab4",
    "LICENSE-MIT": "860e3d7a86b84e6a7012c7a635fc64df475cebc6cce34dfeb73a5982ec58176c",
}


def command(cwd, *args):
    return subprocess.check_output(args, cwd=cwd, text=True)


def notices(directory, component, source):
    names = []
    directory = directory / component
    directory.mkdir(parents=True, exist_ok=True)
    for path in source.iterdir():
        if (
            not path.is_symlink()
            and path.is_file()
            and re.fullmatch(
                r"(?i)(licen[cs]e|copying|notice|copyright|unlicense)([-._ ].+)?", path.name
            )
        ):
            target = directory / path.name
            shutil.copyfile(path, target)
            names.append(path.name)
    return sorted(names)


def ibapi_source(version, display):
    # Cargo tree abbreviates Git revisions. Resolve the actual locked checkout
    # for the same target prefetched by validate-candidate.sh.
    raw = command(
        REPO / "finance",
        "cargo",
        "metadata",
        "--format-version",
        "1",
        "--locked",
        "--offline",
        "--filter-platform",
        "x86_64-unknown-linux-gnu",
    )
    (package,) = (p for p in json.loads(raw)["packages"] if p["name"] == "ibapi")
    path = Path(package["manifest_path"]).parent
    source = package["source"]
    if source is None:
        source = "finance/third_party/ibapi"
        require(path == REPO / source, "unexpected local ibapi source")
        label = str(path)
    else:
        require(
            re.fullmatch(
                r"git\+https://github\.com/viramoon/rust-ibapi\.git\?rev=([0-9a-f]{40})#\1", source
            )
            and path.resolve().is_relative_to(
                Path(os.environ["CARGO_HOME"]).resolve() / "git/checkouts"
            ),
            "unexpected ibapi source",
        )
        url, commit = source.removeprefix("git+").split("#")
        label = f"{url}#{commit[:8]}"
    require(
        version == package["version"] == "3.2.0" and display == f"({label}) MIT",
        "mismatched ibapi source",
    )
    license_file = path / "LICENSE"
    require(
        package["license"] == "MIT"
        and not license_file.is_symlink()
        and license_file.is_file()
        and digest(license_file) == IBAPI_LICENSE,
        "unexpected ibapi license",
    )
    return path, source


def rust(directory, proof):
    inventory = {}
    flags = proof["compiler"]["cargo"].split()[3:]
    flags = [f for f in flags if f not in ("--release", "--locked")]
    registry = Path(os.environ["CARGO_HOME"]) / "registry/src"
    for repo in ("finance", "web", UPSTREAM):
        rows = command(
            REPO / repo,
            "cargo",
            "tree",
            "--locked",
            "--prefix",
            "none",
            "-e",
            "normal,build",
            "--format",
            "{p} {l}",
            *(flags if repo == UPSTREAM else []),
        )
        for row in filter(None, rows.splitlines()):
            match = re.fullmatch(r"([\w-]+) v([^ ]+) (.*)", row.removesuffix(" (*)"))
            if not match:
                raise ValueError("unrecognized Cargo tree row")
            name, version, license_text = match.groups()
            license_text = license_text.removeprefix("(proc-macro) ")
            finance_ibapi = repo == "finance" and name == "ibapi"
            if not finance_ibapi and license_text.startswith("(/"):
                continue  # local application and submodule crates
            # Nautilus can select the same ibapi version from crates.io.
            key = ("finance/" if finance_ibapi else "") + f"{name}-{version}"
            if key not in inventory:
                if finance_ibapi:
                    source, origin = ibapi_source(version, license_text)
                    license_text = "MIT"
                else:
                    (source,) = registry.glob(f"index.crates.io-*/{key}")
                    origin = "registry+https://github.com/rust-lang/crates.io-index"
                inventory[key] = {
                    "name": name,
                    "version": version,
                    "license": license_text,
                    "files": notices(directory, "cargo/" + key, source),
                    "used_by": [],
                }
                if name == "ibapi":
                    inventory[key]["source"] = origin
                    inventory[key]["notice_path"] = "cargo/" + key
            if repo not in inventory[key]["used_by"]:
                inventory[key]["used_by"].append(repo)
    return list(inventory.values())


def javascript(directory):
    root = REPO / "frontend"
    packages = json.loads(command(root, "pnpm", "licenses", "list", "--prod", "--json"))
    inventory = []
    for license_text, items in packages.items():
        for item in items:
            require(
                re.fullmatch(r"[@a-zA-Z0-9_./-]+", item["name"]) and ".." not in item["name"],
                "invalid npm package",
            )
            for path in item["paths"]:
                source = Path(path).resolve()
                require(source.is_relative_to(root / "node_modules"), "npm package outside lock")
                meta = json.loads((source / "package.json").read_bytes())
                require(
                    meta["name"] == item["name"] and meta["version"] in item["versions"],
                    "unexpected npm package version",
                )
                inventory.append(
                    {
                        "name": meta["name"],
                        "version": meta["version"],
                        "license": license_text,
                        "files": notices(
                            directory, "npm/" + meta["name"] + "/" + meta["version"], source
                        ),
                    }
                )
    require(inventory, "empty frontend dependency inventory")
    return inventory


def transport():
    pins = (REPO / "deploy/clients.sh").read_text()
    (version,) = re.findall(r"^RCLONE_VERSION=([0-9]+\.[0-9]+\.[0-9]+)$", pins, re.M)
    (checksum,) = re.findall(r"^RCLONE_SHA256=([0-9a-f]{64})$", pins, re.M)
    (binary,) = re.findall(r"^RCLONE_BINARY_SHA256=([0-9a-f]{64})$", pins, re.M)
    return dict(version=version, archive_sha256=checksum, binary_sha256=binary)


def nautilus_remote(finance):
    remote = command(
        finance,
        "git",
        "config",
        "-f",
        ".gitmodules",
        "-z",
        "--get-all",
        "submodule.vendor/nautilus_trader.url",
    ).removesuffix("\0")
    require(
        remote
        in {
            "https://github.com/nautechsystems/nautilus_trader.git",
            "https://github.com/viramoon/nautilus_trader.git",
        },
        "unexpected Nautilus source",
    )
    return remote


def nautilus_source(commit):
    remote = nautilus_remote(REPO / "finance")
    return f"{remote.removesuffix('.git')}/tree/{commit}"


def build(folder, pg, wheels, proof, identity):
    folder.mkdir()
    shutil.copyfile("/usr/share/common-licenses/GPL-3", folder / "GPL-3")
    shutil.copyfile(REPO / UPSTREAM / "LICENSE", folder / "LGPL-3")
    shutil.copyfile(pg / "COPYRIGHT", folder / "PostgreSQL")
    for asset, checksum in PUBLIC_UV.items():
        path = folder / ("uv-" + asset)
        subprocess.run(
            [
                "curl",
                "-fsSL",
                "--proto",
                "=https",
                "--retry",
                "5",
                f"https://raw.githubusercontent.com/astral-sh/uv/{proof['inputs']['toolchain']['uv']}/{asset}",
                "-o",
                path,
            ],
            check=True,
        )
        require(digest(path) == checksum, "uv license checksum mismatch")
    data = {
        "python_wheels": wheels,
        "rclone": transport(),
        "cargo": rust(folder, proof),
        "npm": javascript(folder),
        "postgresql": identity["toolchain"]["postgres"],
        "python": identity["target"]["python"],
        "uv": proof["inputs"]["toolchain"]["uv"],
    }
    (folder / "third-party.json").write_text(json.dumps(data, indent=2, sort_keys=True) + "\n")
    (folder / "NOTICE").write_text(
        "Fertile uses NautilusTrader, Copyright (C) 2015-2026 Nautech Systems Pty Ltd.\n"
        "NautilusTrader is licensed under LGPL-3.0-or-later. See LGPL-3 and GPL-3.\n"
        f"Source {nautilus_source(identity['nautilus_commit'])}\n"
        "The corresponding library sources and build inputs accompany this download in "
        "nautilus-source.tar.zst. Registry sources are identified by their locked digests.\n"
        "You may replace or modify the library and reverse engineer for debugging modifications.\n"
        "Rebuild the shared extensions using the included source and install your compatible wheel "
        "in an independent environment. Official signatures identify only the official build.\n"
        "The rclone executable is distributed under the MIT license. See rclone-README.txt.\n"
        "Python licenses are included with the interpreter and installed distributions. "
        "See third-party.json for all selected packages and their respective notices.\n"
    )


def source_files(identity, notices_dir):
    repo = REPO / UPSTREAM
    require(
        command(repo, "git", "rev-parse", "HEAD").strip() == identity["nautilus_commit"]
        and not command(repo, "git", "status", "--porcelain"),
        "modified upstream checkout",
    )
    files = command(
        repo,
        "git",
        "ls-files",
        "-z",
        "--",
        ".cargo",
        "Cargo.lock",
        "Cargo.toml",
        "crates",
        "examples/tutorials",
        "python",
        "nautilus_trader",
        "LICENSE",
        "README.md",
        "build.py",
        "uv.lock",
        "pyproject.toml",
        "rust-toolchain.toml",
        "schema",
        "patches",
    ).split("\0")
    # Source is distributed separately. No fixture captures, caches or market data.
    for name in sorted(filter(None, files)):
        path = Path(name)
        if set(path.parts).intersection(
            {"test_data", "fixtures", "test-data"}
        ) or path.suffix.lower() in {
            ".csv",
            ".parquet",
            ".zst",
            ".pcap",
            ".gz",
            ".dbn",
            ".db",
        }:
            continue
        source = (repo / name).resolve()
        require(source.is_relative_to(repo), "unsafe source path")
        yield (UPSTREAM + "/" + name, source)
    for name in (
        "scripts/rebuild-nautilus.sh",
        "finance/.gitmodules",
        "finance/scripts/build.sh",
        "finance/scripts/setup-llvm.sh",
        "finance/scripts/bootstrap-research.sh",
        "finance/scripts/native-build.sh",
        "finance/scripts/verify-source.py",
        "finance/scripts/nautilus_wheel.py",
        "finance/scripts/nautilus_inputs.py",
        "finance/patches/nautilus.json",
        "finance/toolchain.env",
        "finance/uv.lock",
        "finance/pyproject.toml",
        "finance/rust-toolchain.toml",
        "finance/.python-version",
        "finance/docs/nautilus.md",
        "finance/docs/build.md",
    ):
        yield (name, REPO / name)
    for name in ("GPL-3", "LGPL-3", "NOTICE", "third-party.json"):
        yield (name, notices_dir / name)
    yield ("REBUILD.md", REPO / "deploy/rebuild-nautilus.md")


def library_source(target, identity, notices_dir):
    with (
        target.open("xb") as stream,
        subprocess.Popen(
            ["zstd", "-q", "-5", "-T2", "-c"],
            stdin=subprocess.PIPE,
            stdout=stream,
        ) as compressor,
    ):
        assert compressor.stdin is not None
        with compressor.stdin, tarfile.open(fileobj=compressor.stdin, mode="w|") as archive:
            for name, source in source_files(identity, notices_dir):
                add(archive, name, source)
        require(compressor.wait() == 0, "could not compress library sources")
