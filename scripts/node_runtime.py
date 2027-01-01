"""Stage only offline research tools. Run as the service UID, never as root."""

import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile

sys.path.insert(0, str(Path(__file__).resolve().parent))
import install_runtime as runtime
from release_control import unpack
from release_identity import COMMIT, digest, fingerprint, require, runtime_digest, tree_digest

ROOT = runtime.ROOT
TOOLS = ROOT / "tools/research"
MARKET_POLICY = "release/finance/python/fertile_finance/core/market_policy.json"
SCRIPTS = {"node_worker.py", "release_identity.py"}
CONTROLLER = {
    "research_admission",
    "research_control",
    "research_routing",
    "research_managed",
    "research_index",
}
DATA = set(
    "option_slice option_terms contract_catalog research_validity "
    "collector_store drive_library_migration event_projection historical_catalog "
    "historical_records historical_factors history_archive history_partitions history_storage "
    "ingest_minutes ingest_universe "
    # History.study verifies the signed index and uses the shared SQLite schemas.
    # ingest_snapshots imports backfill.dispatch even when only its schema is read.
    "ingest_archive ingest_continuity ingest_index ingest_snapshots backfill "
    "macro_dataset watermark_io "
    "macro_archive macro_partitions macro_seed portfolio_inputs research_catalog "
    "research_drive_snapshot research_snapshot "
    # source_plan needs EQUS product constants even for offline archive reads.
    "replay_session session_calendar source_plan equity_products".split()
)
ENGINES = set(
    # The contract journal and transitions are local dependencies of portfolio replay.
    "strategy_backtest portfolio_backtest contract_backtest contract_account "
    "research_backtest fill_audit history macro".split()
)


def selected(rel):
    """Allow the reads, offline engines and worker. No provider or execution launchers."""
    name = rel.as_posix()
    if name.startswith(("platform/python/", "wheelhouse/venv/", "notices/")):
        return True
    if name in {
        "platform/bin/uv",
        "platform/bin/rclone",
        "release/manifest.json",
        "release/runtime/nautilus.json",
        MARKET_POLICY,
        "release/finance/sql/market-minutes.sql",
        "release/finance/sql/market-options.sql",
        "release/finance/sql/option-research.sql",
    }:
        return True
    if rel.suffix != ".py":
        return False
    if rel.parent.as_posix() == "release/fertile/scripts":
        return rel.name in SCRIPTS or (
            rel.stem.startswith("research") and rel.stem not in CONTROLLER
        )
    prefix = "release/finance/python/fertile_finance/"
    if not name.startswith(prefix):
        return False
    package = rel.parent.as_posix().removeprefix(prefix)
    if rel.name == "__init__.py":
        return package in {
            prefix[:-1],
            "core",
            "domain",
            "data_layer",
            "data_layer/option_history",
            "runtime",
            "runtime/research",
        }
    if package == "data_layer":
        return rel.stem in DATA
    if package == "data_layer/option_history":
        return rel.stem in {"analysis", "exposure", "repair", "rows", "store"}
    if package == "runtime":
        return rel.stem in ENGINES
    if package == "runtime/research":
        # Only the production coordinator may prepare a hosted task or own
        # its Drive claims. The existing offline worker has its own ledger.
        return not rel.stem.startswith("paper_") and rel.stem not in {
            "drive_colab",
            "hosted_task",
            "market_inputs",
            "market_requests",
            "task_ledger",
            "task_package",
            "task_storage",
        }
    return package in {"core", "domain"}


def init():
    for name in ("releases", "tools", "tools/research", "run", "logs", "cache"):
        runtime.directory(ROOT / name)


def seal(release):
    tools = TOOLS / release.name
    identity = json.loads((release / "manifest.json").read_bytes())
    venv = release / "runtime/venv"
    require(
        identity["fertile"] == release.name
        and (venv / "bin/python").resolve(strict=True) == tools / "python/bin/python3.12"
        and identity["python_binary_sha256"] == digest(venv / "bin/python")
        and identity["python_site_sha256"] == runtime_digest(venv)
        and identity["nautilus"]["manifest_sha256"] == digest(release / "runtime/nautilus.json")
        and (tools / "bin/rclone").is_file(),
        "研究运行环境与制品不符",
    )
    return fingerprint(
        [
            identity,
            tree_digest(release / "scripts"),
            tree_digest(release / "finance"),
            runtime.runtime_seal(release, tools=tools),
        ]
    )


def publish(stage, identity, *, source=False):
    sha = identity["fertile"]
    require(COMMIT.fullmatch(sha), "invalid research revision")
    target = runtime.RELEASES / sha
    release = stage / "release"
    require(json.loads((release / "manifest.json").read_bytes()) == identity, "manifest mismatch")
    policy = stage / MARKET_POLICY
    pair = (policy, policy.with_suffix(".py"))
    if any(os.path.lexists(path) for path in pair):
        require(
            all(path.is_file() and not path.is_symlink() and path.stat().st_size for path in pair),
            "missing research market policy",
        )
    # The checkout-mode worker expects scripts and finance to be siblings.
    (release / "fertile/scripts").rename(release / "scripts")
    (release / "fertile").rmdir()
    tools = TOOLS / sha
    if os.path.lexists(tools):
        require(
            tools.resolve() == tools
            and runtime.tool_files(tools) == runtime.tool_files(stage / "platform"),
            "inconsistent research platform",
        )
    else:
        (stage / "platform").rename(tools)
        runtime.sync(TOOLS)
    if not source:
        runtime.install_environments(stage, release, tools, groups=("venv",))
        (stage / "notices").rename(release / "runtime/notices")
    # Check the exact signed interpreter and native package even on a fresh install.
    require(
        runtime_digest(release / "runtime/venv") == identity["python_site_sha256"]
        and digest(tools / "python/bin/python3.12") == identity["python_binary_sha256"],
        "research runtime mismatch",
    )
    if os.path.lexists(target):
        # Recovery after publishing the complete directory but before the root
        # receipt was written. Compare the freshly verified payload first.
        runtime.selected(sha)
        require(
            json.loads((target / "manifest.json").read_bytes()) == identity
            and all(
                tree_digest(release / name) == tree_digest(target / name)
                for name in ("scripts", "finance")
            )
            and (release / "runtime/nautilus.json").read_bytes()
            == (target / "runtime/nautilus.json").read_bytes(),
            "unrecognized existing research release",
        )
        seal(target)
        return
    release.rename(target)
    runtime.sync(runtime.RELEASES)


def offline(manifest):
    identity = manifest["release"]
    with tempfile.TemporaryDirectory(dir=runtime.RELEASES, prefix=".node-") as tmp:
        folder = Path(tmp)
        unpack(sys.stdin.buffer, folder, manifest["files"], select=selected)
        publish(folder, identity)


def source_files(stage, checkout):
    for prefix in ("scripts", "finance/python", "finance/sql"):
        for original in (checkout / prefix).rglob("*"):
            relative = original.relative_to(checkout)
            if prefix == "scripts":
                relative = Path("fertile") / relative
            name = Path("release") / relative
            if selected(name):
                require(original.is_file() and not original.is_symlink(), "unsafe research source")
                output = stage / name
                output.parent.mkdir(parents=True, exist_ok=True)
                shutil.copyfile(original, output)


def source(stage, checkout, sha):
    proof = stage / "release/runtime/nautilus.json"
    wheel = json.loads(proof.read_bytes())
    report = json.loads((stage / "release/runtime/source-acceptance.json").read_bytes())
    require(
        report["fertile"] == sha
        and report["exact_match"] is True
        and report["golden_match"] is True
        and report["modes"]["release"]["sha256"] == wheel["sha256"],
        "source acceptance mismatch",
    )
    source_files(stage, checkout)
    identity = {
        "format": 2,
        "fertile": sha,
        "fertile_version": (checkout / "VERSION").read_text().strip(),
        "finance_commit": report["finance"],
        "build_mode": "release",
        "high_precision": True,
        "nautilus": {"sha256": wheel["sha256"], "manifest_sha256": digest(proof)},
        "python_binary_sha256": digest(TOOLS / sha / "python/bin/python3.12"),
        "python_site_sha256": runtime_digest(stage / "release/runtime/venv"),
    }
    (stage / "release/manifest.json").write_text(json.dumps(identity))
    publish(stage, identity, source=True)


def main(op, *args):
    require(
        os.geteuid() != 0 and ROOT.resolve() == ROOT and ROOT.stat().st_uid == os.getuid(),
        "research installation requires the dedicated account",
    )
    os.umask(0o077)
    if op == "init":
        init()
    elif op == "offline":
        offline(json.loads(Path(args[0]).read_bytes()))
    elif op == "source":
        source(Path(args[0]), Path(args[1]), args[2])
    else:
        (sha,) = args
        release = runtime.selected(sha)
        if op == "seal":
            print(seal(release))
        elif op == "switch":
            require(
                not os.path.lexists(runtime.ACTIVE) or runtime.ACTIVE.is_symlink(),
                "current must be a link",
            )
            with tempfile.TemporaryDirectory(dir=ROOT) as tmp:
                link = Path(tmp) / "current"
                link.symlink_to(Path("releases") / sha)
                link.replace(runtime.ACTIVE)
            runtime.sync(ROOT)
        else:
            raise ValueError("unknown research action")


if __name__ == "__main__":
    main(*sys.argv[1:])
