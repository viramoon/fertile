"""Share only unchanged wheels between the private v1.0.0 drill and its candidate."""

import json
from pathlib import Path
import re
import sys
import tomllib

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))
from release_identity import require
from release_wheels import installed


def unique(rows):
    result = {item["name"]: item for item in rows}
    require(len(result) == len(rows), "ambiguous locked packages")
    return result


def inputs(directory):
    project = tomllib.loads((directory / "pyproject.toml").read_text())
    direct = project["project"].pop("dependencies")
    lock = tomllib.loads((directory / "uv.lock").read_text())
    packages = unique(lock.pop("package"))
    root = packages.pop("fertile-finance")
    deps = unique(root.pop("dependencies"))
    requirements = unique(root["metadata"].pop("requires-dist"))
    return (project, lock, root), direct, deps, requirements, packages


def compatible(old, current):
    """All legacy pins, including build groups, sources and wheel hashes, must survive."""
    settings, direct, deps, requirements, packages = inputs(old)
    after, declared, linked, requires, available = inputs(current)
    require(settings == after, "legacy project or build settings changed")
    require(deps.keys() == requirements.keys(), "inconsistent legacy dependencies")
    for previous, candidate in (
        (deps, linked),
        (requirements, requires),
        (packages, available),
    ):
        for name, record in previous.items():
            require(candidate.get(name) == record, f"legacy dependency changed: {name}")
    # Permit only separate, exactly pinned additions at the application root.
    expected = list(direct)
    for name in linked.keys() - deps.keys():
        require(
            name in available and name in requires, f"missing new dependency: {name}"
        )
        version = available[name]["version"]
        require(
            name not in packages
            and linked[name] == {"name": name}
            and requires[name] == {"name": name, "specifier": f"=={version}"},
            f"unsupported new dependency: {name}",
        )
        expected.append(f"{name}=={version}")
    require(
        linked.keys() == requires.keys() and sorted(expected) == sorted(declared),
        "legacy direct dependencies changed",
    )
    return packages, set(deps)


def select(packages, runtime, native, wheelhouse):
    """Bind the actual frozen legacy install to candidate files, never every new dependency."""
    rows = unique([row for row in wheelhouse if row["group"] == "venv"])
    require("nautilus-trader" in runtime, "missing legacy native wheel")
    files = {}
    for name, version in runtime.items():
        row = rows.get(name)
        require(
            row
            and name in packages
            and row["version"] == version == packages[name]["version"],
            f"missing or changed legacy wheel: {name}",
        )
        filename, sha = row["file"], row["sha256"]
        require(
            Path(filename).name == filename
            and filename.endswith(".whl")
            and filename not in files
            and re.fullmatch("[0-9a-f]{64}", sha),
            "invalid legacy wheel entry",
        )
        if name == "nautilus-trader":
            require(
                filename == native["wheel"] and sha == native["sha256"],
                "legacy native wheel mismatch",
            )
        else:
            require(
                any(
                    entry["url"].rsplit("/", 1)[-1] == filename
                    and entry["hash"] == "sha256:" + sha
                    for entry in packages[name]["wheels"]
                ),
                f"wheel absent from legacy lock: {name}",
            )
        files[filename] = sha
    return files


if __name__ == "__main__":
    old, current, *paths = map(Path, sys.argv[1:])
    packages, direct = compatible(old, current)
    if paths:
        release, manifest = paths
        identity = json.loads((release / "manifest.json").read_bytes())
        bundle = json.loads(manifest.read_bytes())
        runtime = installed(release / "runtime/venv")
        require(direct <= runtime.keys(), "incomplete frozen legacy runtime")
        files = select(packages, runtime, identity["nautilus"], bundle["wheelhouse"])
        print(json.dumps(files, sort_keys=True))
