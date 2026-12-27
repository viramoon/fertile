#!/usr/bin/env python3
"""Offline task checks and redacted outcomes. No portal, account, vendor or broker access."""

import argparse
from dataclasses import dataclass
from decimal import Decimal
from importlib import import_module, metadata
import json
import os
from pathlib import Path
import platform
import re
import sys
import tomllib

SCRIPTS = Path(__file__).resolve().parent
sys.path.insert(0, str(SCRIPTS))
import release_identity


@dataclass(frozen=True)
class Basis:
    session: str
    contract: str
    adjustment: str
    quantity_unit: str
    sampling: str
    time_basis: str


@dataclass(frozen=True)
class Observation:
    source: str
    basis: Basis
    # UTC epoch nanoseconds and exact value at an explicitly aligned point.
    timestamp_ns: int
    value: Decimal | None


def crosscheck(primary: Observation, reference: Observation | None) -> str:
    """Extra, independent audit. Never use a reference to fill or retime the primary."""
    if primary.value is None:
        return "primary_missing"
    if reference is None or primary.source == reference.source:
        return "no_cross_source"
    if reference.value is None:
        return "reference_missing"
    if (
        primary.timestamp_ns != reference.timestamp_ns
        or primary.basis != reference.basis
        or type(primary.timestamp_ns) is not int
        or type(reference.timestamp_ns) is not int
        or primary.timestamp_ns <= 0
        or not isinstance(primary.value, Decimal)
        or not isinstance(reference.value, Decimal)
        or not primary.value.is_finite()
        or not reference.value.is_finite()
        or any(
            not isinstance(s, str) or not s.strip() or s.strip().lower() == "unknown"
            for s in (*vars(primary.basis).values(), primary.source, reference.source)
        )
    ):
        return "incomparable"
    return "match" if primary.value == reference.value else "disagree"


@dataclass(frozen=True)
class Review:
    """Local conjunction of previously verified evidence, no submitted plan can assert it."""

    capabilities: tuple[str, ...]
    coverage: str
    unresolved: int
    shards: tuple[int, ...]
    route: str
    expected_output_sha256: str | None
    observed_output_sha256: str | None
    observed_events: int | None
    authorized: bool
    released: bool
    synthetic: bool

    def blockers(self) -> tuple[str, ...]:
        blocked = []
        if self.authorized is not True:
            blocked.append("not_authorized")
        if self.synthetic is not False:
            blocked.append("synthetic")
        if not self.capabilities or any(status != "ok" for status in self.capabilities):
            blocked.append("capability_unavailable")
        if self.coverage != "eligible":
            blocked.append(
                self.coverage
                if self.coverage
                in ("missing", "gap", "no_eligible_quote", "unreviewed", "incomparable", "disagree")
                else "unverified_coverage"
            )
        if type(self.unresolved) is not int or self.unresolved != 0:
            blocked.append("unresolved")
        if not self.shards or any(type(n) is not int or n <= 0 for n in self.shards):
            blocked.append("empty_shard")
        if self.route not in ("remote_cpu", "remote_gpu", "local_cpu"):
            blocked.append(
                self.route
                if self.route in ("validation_only", "program_required")
                else "unverified_compute"
            )
        if (
            not isinstance(self.expected_output_sha256, str)
            or not re.fullmatch("[0-9a-f]{64}", self.expected_output_sha256)
            or self.observed_output_sha256 != self.expected_output_sha256
        ):
            blocked.append("output_unverified")
        if type(self.observed_events) is not int or self.observed_events <= 0:
            blocked.append("observation_missing")
        if self.released is not True:
            blocked.append("release_unconfirmed")
        return tuple(blocked)


PACKAGES = {
    "read": ("apsw", "exchange-calendars", "pyarrow"),
    "matrix": ("numpy", "scipy", "statsmodels"),
}
PROFILES = ("read", "matrix", "strategy")


def _runtime(release: Path, release_id: str | None, native: bool):
    """Use an independently pinned release ID, including deploy locks and the site tree."""
    manifest = json.loads((release / "manifest.json").read_bytes())
    if not release_id or manifest["release_id"] != release_id or manifest["format"] != 2:
        raise ValueError("unapproved release")
    if Path(sys.prefix).resolve() != release / "runtime/venv":
        raise ValueError("unexpected interpreter")
    common = {key: manifest[key] for key in ("fertile", "components", "sha256")}
    release_identity.verify(release, common, manifest, reuse=False)
    if not native:
        return
    binary = release / "bin/finance-strategy"
    if (
        not binary.is_file()
        or binary.is_symlink()
        or not os.access(binary, os.X_OK)
        or release_identity.tree_digest(release / "bin") != common["sha256"]["bin"]
    ):
        raise ValueError("unverified strategy")
    pin = json.loads((release / "fertile/deploy/nautilus-wheel.json").read_bytes())
    approval = pin["wheels"][manifest["build_mode"]]
    if any(
        manifest["nautilus"][k] != approval[k] for k in ("sha256", "build_id", "manifest_sha256")
    ):
        raise ValueError("mismatched wheel")
    origin = json.loads(
        metadata.distribution("nautilus-trader").read_text("direct_url.json") or "{}"
    )
    if (
        not origin["url"].endswith("/" + manifest["nautilus"]["wheel"])
        or not origin["url"].startswith("file:///")
        # uv may omit the optional archive hash. The independently pinned release
        # and complete installed site digest above remain mandatory in that case.
        or origin["archive_info"].get("hashes", {}).get("sha256") not in (None, approval["sha256"])
    ):
        raise ValueError("unverified native origin")
    import_module("nautilus_trader.core.nautilus_pyo3")


def _check_node(release: Path, expected: str | None):
    """A read-only node ships the sealed site and target proof, without deployment files."""
    path = release / "manifest.json"
    proof = release / "runtime/nautilus.json"
    venv = release / "runtime/venv"
    if not expected or path.is_symlink() or proof.is_symlink():
        raise ValueError("unapproved research node")
    manifest = json.loads(path.read_bytes())
    # Source installations have no release_id. Their independent approval is
    # the fingerprint of the complete node manifest, never the source SHA alone.
    if (
        not isinstance(manifest, dict)
        or manifest.pop("release_id", expected) != expected
        or release_identity.fingerprint(manifest) != expected
        or manifest["format"] != 2
        or manifest["fertile"] != release.name
        or not release_identity.COMMIT.fullmatch(release.name)
        or Path(sys.prefix).resolve() != venv
        or Path(sys.executable).resolve(strict=True) != (venv / "bin/python").resolve(strict=True)
        or release_identity.digest(venv / "bin/python") != manifest["python_binary_sha256"]
        or release_identity.digest(proof) != manifest["nautilus"]["manifest_sha256"]
        or release_identity.runtime_digest(venv) != manifest["python_site_sha256"]
    ):
        raise ValueError("unverified research node")
    evidence = json.loads(proof.read_bytes())
    if evidence["sha256"] != manifest["nautilus"]["sha256"]:
        raise ValueError("unverified node wheel")
    release_identity.check_target(evidence["inputs"], building=False)


def preflight(task: str, *, release_id: str | None = None) -> dict[str, str]:
    """Run inside the intended isolated interpreter. Read-only work requires no strategy."""
    if task not in PROFILES:
        raise ValueError("unsupported task")
    repo = SCRIPTS.parent
    packages = PACKAGES["read"] + (PACKAGES["matrix"] if task == "matrix" else ())
    lock = repo / "finance/uv.lock"
    env = repo / "deploy/toolchain.env"
    node = not env.is_file()
    status = {}
    versions = {}
    try:
        if node:
            _check_node(repo, release_id)
            status["release"] = "ok"
            status["python"] = "ok"
            if task == "strategy":
                status["strategy_and_wheel"] = "unavailable"
        else:
            (python,) = [
                line.split("=", 1)[1]
                for line in env.read_text().splitlines()
                if line.startswith("PYTHON_VERSION=")
            ]
            status["python"] = (
                "ok"
                if platform.python_version() == python
                and platform.python_implementation() == "CPython"
                else "mismatch"
            )
            if lock.is_file():
                for package in tomllib.loads(lock.read_text())["package"]:
                    versions.setdefault(package["name"], set()).add(package["version"])
    except (OSError, KeyError, ValueError, TypeError, RuntimeError):
        return dict.fromkeys(
            (
                "release",
                "python",
                *packages,
                *(("strategy_and_wheel",) if task == "strategy" else ()),
            ),
            "unverified",
        )
    for package in packages:
        try:
            actual = metadata.version(package)
            import_module(package.replace("-", "_"))
            status[package] = (
                "ok"
                if node or not lock.is_file() or actual in versions.get(package, ())
                else "mismatch"
            )
        except (ImportError, RuntimeError, OSError, ValueError, metadata.PackageNotFoundError):
            status[package] = "unavailable"
    if not node and (not lock.is_file() or release_id is not None or task == "strategy"):
        try:
            _runtime(repo.parent, release_id, task == "strategy")
            status["release"] = "ok"
        except (
            ImportError,
            KeyError,
            TypeError,
            OSError,
            RuntimeError,
            ValueError,
            metadata.PackageNotFoundError,
        ):
            status["release"] = "unverified"
        if task == "strategy":
            status["strategy_and_wheel"] = status["release"]
    return status


def main():
    parser = argparse.ArgumentParser(description=__doc__, allow_abbrev=False)
    parser.add_argument("--task", choices=PROFILES, required=True)
    parser.add_argument("--release-id")
    args = parser.parse_args()
    checks = preflight(args.task, release_id=args.release_id)
    print(json.dumps({"task": args.task, "checks": checks}, sort_keys=True))
    return int(any(status != "ok" for status in checks.values()))


if __name__ == "__main__":
    raise SystemExit(main())
