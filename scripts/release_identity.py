"""Format 2 deployment identity. Integrity checks here do not replace release signatures."""

import ast
from datetime import UTC, datetime
import hashlib
import json
import os
from pathlib import Path
import platform
import re
import subprocess
import sysconfig

DEBIAN_ABI = {"distribution": "debian", "release": "12", "libc": "glibc 2.36"}
UBUNTU_BUILDER = {"distribution": "ubuntu", "release": "24.04", "libc": "glibc 2.39"}
NATIVE_PACKAGES = ("libc6", "libc6-dev", "libssl-dev", "zlib1g-dev")

COMPONENT_LOCKS = (
    "finance/Cargo.lock",
    "finance/uv.lock",
    "finance/pyproject.toml",
    "finance/toolchain.env",
    "web/Cargo.lock",
    "frontend/pnpm-lock.yaml",
    "frontend/package.json",
)
DEPLOY_LOCKS = (
    "fertile/deploy/toolchain.env",
    "fertile/deploy/bootstrap.sha256",
    "fertile/deploy/nautilus-wheel.json",
    "fertile/deploy/supervisor-requirements.txt",
    "fertile/deploy/pylock.supervisor.toml",
)
DIGEST = re.compile(r"[0-9a-f]{64}")
COMMIT = re.compile(r"[0-9a-f]{40}")
RESEARCH_TOOLS = {
    "library": "web/scripts/research_library.py",
    "macro": "finance/scripts/finance-macro",
    "study": "fertile/scripts/research.py",
    "service": "fertile/scripts/research_service.py",
}
# Keep this static so inspecting a candidate never executes its Python.
# The recursive checkout test compares both worker archives and the entry
# points and search implementation used to bind their engines.
LEGACY_RESEARCH_MODULES = (
    "core/macro_event.py",
    "core/research_decimal.py",
    "core/research_plan.py",
    "core/study_evidence.py",
    "core/study_request.py",
    "data_layer/event_projection.py",
    "data_layer/macro_archive.py",
    "data_layer/macro_partitions.py",
    "data_layer/macro_seed.py",
    "data_layer/research_snapshot.py",
    "domain/daily_ridge.py",
    "domain/decision_window.py",
    "domain/event_disclosure.py",
    "domain/event_returns.py",
    "domain/event_trial.py",
    "domain/event_windows.py",
    "domain/factor_evaluation.py",
    "domain/macro_events.py",
    "domain/research_factors.py",
    "domain/research_search.py",
    "domain/research_stats.py",
    "runtime/macro.py",
    "runtime/research/distributed.py",
    "runtime/research/event_inputs.py",
    "runtime/research/exchange.py",
    "runtime/research/factor_store.py",
    "runtime/research/isolated.py",
    "runtime/research/isolated_events.py",
    "runtime/research/macro_projection.py",
    "runtime/research/node.py",
    "runtime/research/package.py",
    "runtime/research/worker.py",
)
RESEARCH_MODULES = LEGACY_RESEARCH_MODULES + (
    "core/object_ref.py",
    "core/research_dataset.py",
    "core/study_v4.py",
    "data_layer/drive_library_migration.py",
    "data_layer/research_drive_snapshot.py",
    "domain/factor_corr_matrix.py",
    "domain/factor_dag.py",
    "domain/matrix_deep_learning.py",
    "domain/matrix_factor_combination.py",
    "domain/matrix_factor_correlation.py",
    "domain/model_artifact.py",
    "domain/matrix_factor_mining.py",
    "runtime/research/agent_sdk.py",
    "runtime/research/colab_bootstrap.py",
    "runtime/research/colab_dispatcher.py",
    "runtime/research/colab_reaper.py",
    "runtime/research/gpu_capabilities.py",
    "runtime/research/node_selfcheck.py",
    "runtime/research/policy_grant.py",
    "runtime/research/vram_scheduler.py",
)
# These features can ship independently. Older releases must remain verifiable,
# while a partially copied publisher or lab must fail before service activation.
RESEARCH_VIEW_MODULES = (
    "core/read_projection.py",
    "domain/hosted_neural.py",
    "runtime/research/dispatch_views.py",
    "runtime/research/factor_views.py",
    "runtime/research/plan_views.py",
    "runtime/research/publication_access.py",
    "runtime/research/study_observations.py",
    "runtime/research/study_reviews.py",
)
# Neural dispatch, local rehearsal and the shared catalog parser arrived
# separately. Require the files used by the entry points in this release.
NEURAL_SHARD_MODULES = (
    "core/history_paths.py",
    "core/source_events.py",
    "domain/hosted_neural.py",
    "domain/hosted_neural_kernel.py",
    "runtime/research/neural_local.py",
    "runtime/research/neural_probe.py",
    "runtime/research/neural_shard.py",
    "runtime/research/storage.py",
)
NEURAL_SIM_MODULES = (
    "runtime/research/neural_sim.py",
    "runtime/unified/effects.py",
    "runtime/unified/forecast_reports.py",
    "runtime/unified/neural.py",
)
MARKET_IDENTITY_MODULES = ("core/market_identity.py", "core/epoch.py")
# The packaged controller, offline backtest and cash-order checks import
# the same contract policy. Its JSON is a release asset, never a host setting.
CONTRACT_MODULES = (
    "core/contract_spec.py",
    "core/historical_types.py",
    "core/market_policy.json",
    "core/market_policy.py",
    "core/option_contract.py",
    "data_layer/contract_catalog.py",
    "data_layer/option_history/repair.py",
    "data_layer/option_history/store.py",
    "data_layer/option_terms.py",
    "domain/capital.py",
    "domain/contract_ledger.py",
    "runtime/contract_account.py",
    "runtime/contract_backtest.py",
    "runtime/research/task_storage.py",
)
# The isolated CLI and the Web reader share the original ledger, data grants,
# bindings and reading projections. Check their imports without loading the SDK.
LAB_VIEW_MODULES = (
    "domain/__init__.py",
    "domain/discrete_search.py",
    "domain/forecast_evaluation.py",
    "domain/hosted_neural.py",
    "domain/hosted_neural_kernel.py",
    "domain/indicators.py",
    "domain/minute_strategy.py",
    "domain/research_diagnostics.py",
    "domain/research_execution.py",
    "domain/research_expression.py",
    "domain/research_targets.py",
    "domain/strategy_evaluation.py",
    "domain/strategy_lab.py",
    "domain/volume_anchor_panel.py",
    "runtime/__init__.py",
    "runtime/lab_files.py",
    "runtime/strategy_lab.py",
    "runtime/strategy_library.py",
    "runtime/unified/__init__.py",
    "runtime/unified/__main__.py",
    "runtime/unified/bindings.py",
    "runtime/unified/blobs.py",
    "runtime/unified/cleaning.py",
    "runtime/unified/curves.py",
    "runtime/unified/data.py",
    "runtime/unified/evidence.py",
    "runtime/unified/exchange.py",
    "runtime/unified/factor_search.py",
    "runtime/unified/feedback.py",
    "runtime/unified/forms.py",
    "runtime/unified/ideas.py",
    "runtime/unified/ledger.py",
    "runtime/unified/model_evidence.py",
    "runtime/unified/models.py",
    "runtime/unified/predictions.py",
    "runtime/unified/presentation.py",
    "runtime/unified/recipes.py",
    "runtime/unified/replay.py",
    "runtime/unified/requests.py",
    "runtime/unified/search.py",
    "runtime/unified/workspace.py",
)
RESEARCH_WHEELS = frozenset(
    {"apsw", "exchange-calendars", "pyarrow", "scipy", "statsmodels", "tzdata"}
)


def require(condition, message):
    if not condition:
        raise ValueError(message)


def digest(path):
    with path.open("rb") as file:
        return hashlib.file_digest(file, "sha256").hexdigest()


def _market_dependencies(package: Path, inventory: tuple[str, ...]) -> tuple[str, ...]:
    """Follow unconditional relative imports of this SDK's market data readers."""
    pending = {
        "runtime/unified/option_observations.py",
        "runtime/research/market_inputs.py",
        "runtime/research/market_requests.py",
        "runtime/research/data_request.py",
        "data_layer/option_history/market.py",
        "data_layer/option_history/daily_evidence.py",
        "data_layer/reference_demand.py",
        "runtime/research/market_quality.py",
        "data_layer/market_requirements.py",
        "data_layer/history_partitions.py",
    }.intersection(inventory)
    checked = set()
    while pending:
        entry = pending.pop()
        checked.add(entry)
        path = package / entry
        if path.is_symlink() or not path.is_file():
            continue  # Report the missing file in the inventory check below.
        try:
            statements = ast.parse(path.read_bytes()).body
        except (SyntaxError, ValueError) as error:
            raise ValueError(f"invalid research component: {entry}") from error
        # Do not follow conditional, optional or third-party imports. These
        # SDK package initializers do not re-export objects as module names.
        parents = Path(entry).parents
        for item in statements:
            if not isinstance(item, ast.ImportFrom) or not item.level:
                continue
            require(item.level <= len(parents), f"invalid research component: {entry}")
            base = parents[item.level - 1]
            module = base.joinpath(*(item.module or "").split("."))
            if not item.module or module.as_posix() in (
                "data_layer",
                "data_layer/option_history",
                "core",
            ):
                targets = [module / alias.name for alias in item.names if alias.name != "*"]
            else:
                targets = [module]
            for target in targets:
                if target.parts[0] in ("core", "data_layer"):
                    name = target.with_suffix(".py").as_posix()
                    if name not in checked:
                        pending.add(name)
    return tuple(sorted(checked.difference(inventory)))


def _workspace_dependencies(package: Path) -> tuple[str, ...]:
    """Check version-specific local study tools, including method-local imports."""
    # Workspace, catalog and audit can each import a reader independently.
    # Inspect original names so aliases and wrapped imports work as well.
    imported = set()
    for entry in ("unified/workspace.py", "unified/data.py", "unified/evidence.py"):
        path = package / entry
        if path.is_symlink() or not path.is_file():
            continue  # The reader inventory checks the entry itself.
        try:
            tree = ast.parse(path.read_bytes())
        except (SyntaxError, ValueError) as error:
            raise ValueError(f"invalid research component: runtime/{entry}") from error
        for node in ast.walk(tree):
            if isinstance(node, ast.ImportFrom) and node.level == 1:
                if node.module is None:
                    imported.update(item.name for item in node.names)
                else:
                    imported.add(node.module)
    optional = (
        "data_requests",
        "declarations",
        "mirror",
        "option_observations",
        "panel",
        "validation",
    )
    return tuple(f"runtime/unified/{name}.py" for name in optional if name in imported)


def verify_research_tools(root, *, checkout=None):
    """Check public files only. Never import or execute a candidate here."""
    declared = json.loads((root / "fertile/deploy/services.yaml").read_bytes())
    require(declared.get("research_tools") == RESEARCH_TOOLS, "invalid research tool inventory")
    has_dispatcher = any(
        service.get("name") == "finance-research-dispatcher"
        for service in declared.get("services", [])
    )
    inventory = RESEARCH_MODULES if has_dispatcher else LEGACY_RESEARCH_MODULES
    package = root / "finance/python/fertile_finance/runtime"

    def uses(module, marker):
        path = package / module
        return path.is_file() and not path.is_symlink() and marker in path.read_bytes()

    if (
        uses("research/colab_dispatcher.py", b"dispatch_views")
        or os.path.lexists(package / "research/plan_views.py")
        or os.path.lexists(package / "research/dispatch_views.py")
    ):
        inventory += RESEARCH_VIEW_MODULES
    if (
        uses("strategy_lab.py", b"study-curve")
        or os.path.lexists(package / "unified/curves.py")
        or uses("unified/ledger.py", b"reading_projection")
    ):
        inventory += LAB_VIEW_MODULES
    inventory += _workspace_dependencies(package)
    # Older readers and dispatchers can lack individual imports. Inspect
    # both startup and on-demand paths without loading candidate code.
    for entry, marker, dependency in (
        ("research/exchange.py", b"from .publish import", "runtime/research/publish.py"),
        ("strategy_library.py", b"core.atomic_file", "core/atomic_file.py"),
        ("unified/data.py", b"data_layer.history_partitions", "data_layer/history_partitions.py"),
        (
            "unified/data_requests.py",
            b"data_layer.market_requirements",
            "data_layer/market_requirements.py",
        ),
        ("unified/data_requests.py", b"research.data_request", "runtime/research/data_request.py"),
        (
            "unified/data_requests.py",
            b"research.market_requests",
            "runtime/research/market_requests.py",
        ),
        ("research/market_requests.py", b"market_inputs", "runtime/research/market_inputs.py"),
        ("unified/data_requests.py", b"research.data_only", "runtime/research/data_only.py"),
        (
            "unified/data_requests.py",
            b"research.market_quality",
            "runtime/research/market_quality.py",
        ),
        (
            "research/data_only.py",
            b"from .market_inputs import",
            "runtime/research/market_inputs.py",
        ),
        ("unified/feedback.py", b"market_reasons", "runtime/research/market_reasons.py"),
        ("research/events.py", b"from .journal import", "runtime/research/journal.py"),
        ("research/journal.py", b"from .machine import", "runtime/research/machine.py"),
    ):
        if uses(entry, marker):
            inventory += (dependency,)
    if uses("unified/data_requests.py", b"research.market_requests"):
        # These providers are loaded only after the corresponding grant.
        inventory += (
            "data_layer/option_history/market.py",
            "data_layer/option_history/daily_evidence.py",
            "data_layer/option_history/demands.py",
            "data_layer/reference_demand.py",
        )
    if uses("research/colab_bootstrap.py", b"colab_session_worker.py"):
        inventory += ("runtime/research/colab_session_worker.py",)
    if uses("research/colab_dispatcher.py", b"shard_compute"):
        inventory += ("runtime/research/shard_compute.py", "runtime/research/shard_worker.py")
    if uses("research/colab_dispatcher.py", b"execution_trace"):
        inventory += ("runtime/research/execution_trace.py", "runtime/research/events.py")
    simulation = uses("unified/__main__.py", b"simulate-neural") or uses(
        "unified/neural.py", b"neural_sim"
    )
    if simulation:
        inventory += NEURAL_SIM_MODULES
    if (
        simulation
        or uses("research/colab_dispatcher.py", b"neural_shard")
        or uses("research/neural_sim.py", b"neural_shard")
    ):
        inventory += NEURAL_SHARD_MODULES
    catalog_identity = uses("research/neural_shard.py", b"market_identity") or uses(
        "unified/data.py", b"market_identity"
    )
    if catalog_identity:
        inventory += MARKET_IDENTITY_MODULES
    if (
        catalog_identity
        or uses("research/task_storage.py", b"market_policy")
        or uses("execution.py", b"market_policy")
        or uses("subaccount_coordinator.py", b"market_policy")
        or uses("portfolio_backtest.py", b"contract_backtest")
        or os.path.lexists(package.parent / "core/market_policy.py")
        or os.path.lexists(package.parent / "core/market_policy.json")
    ):
        inventory += CONTRACT_MODULES
    inventory += _market_dependencies(package.parent, inventory)
    modules = (f"finance/python/fertile_finance/{name}" for name in inventory)
    for name in (*RESEARCH_TOOLS.values(), *modules):
        path = root / name
        require(
            path.is_file() and not path.is_symlink() and path.stat().st_size > 0,
            f"missing research component: {name}",
        )
        if checkout is not None:
            original = checkout / name.removeprefix("fertile/")
            require(digest(original) == digest(path), f"research component mismatch: {name}")
    require(os.access(root / RESEARCH_TOOLS["macro"], os.X_OK), "finance-macro is not executable")


def tree_digest(directory):
    result = hashlib.sha256()
    for path in sorted(directory.rglob("*")):
        # A Python invocation may compile tracked modules into a local bytecode cache.
        if "__pycache__" in path.relative_to(directory).parts:
            continue
        if path.is_symlink():
            raise ValueError(f"unexpected symbolic link in deployment assets: {path}")
        if path.is_file():
            result.update(os.fsencode(path.relative_to(directory)) + b"\0")
            result.update(bytes.fromhex(digest(path)))
    return result.hexdigest()


def fingerprint(data):
    return hashlib.sha256(
        json.dumps(data, sort_keys=True, separators=(",", ":")).encode()
    ).hexdigest()


def output(*args):
    return subprocess.check_output(args, text=True).strip()


def versions(root):
    return dict(
        line.split("=", 1)
        for line in (root / "fertile/deploy/toolchain.env").read_text().splitlines()
        if line and not line.startswith("#")
    )


def native_tools():
    return {
        "ld": output("ld", "--version").splitlines()[0],
        "native_packages": output("dpkg-query", "-W", *NATIVE_PACKAGES).splitlines(),
    }


def verify_builder(builder, target):
    """The compiler runs on Ubuntu, the ABI comes from the Debian sysroot."""
    require(
        all(builder.get(k) == v for k, v in UBUNTU_BUILDER.items())
        and builder.get("arch") == target["arch"] == "x86_64"
        and target["os"] == "Linux"
        and all(target[k] == v for k, v in DEBIAN_ABI.items())
        and builder.get("ld")
        and builder.get("gcc"),
        "expected Ubuntu 24.04 builder and Debian 12 runtime ABI",
    )
    for key, prefix in (("native_packages", "2.39-"), ("sysroot_packages", "2.36-")):
        rows = builder[key]
        packages = {name.split(":")[0]: ver for name, ver in (r.split() for r in rows)}
        require(
            len(rows) == len(NATIVE_PACKAGES)
            and set(packages) == set(NATIVE_PACKAGES)
            and packages["libc6"].startswith(prefix)
            and packages["libc6"] == packages["libc6-dev"],
            "unexpected native or sysroot packages",
        )


def candidate_builder(root, recipe):
    # This path is only for a sealed Finance input. A local source build
    # still has to reproduce the producer platform and native toolchain.
    receipt = root / "runtime/nautilus.json"
    pin = json.loads((root / "fertile/deploy/nautilus-wheel.json").read_bytes())
    require(
        digest(receipt)
        == pin["wheels"][recipe["mode"]]["manifest_sha256"]
        == os.environ.get("FINANCE_WHEEL_MANIFEST_SHA256"),
        "candidate needs the approved native receipt",
    )
    abi = Path("/opt/fertile-abi")
    system = platform.freedesktop_os_release()
    builder = {
        "distribution": system["ID"],
        "release": system["VERSION_ID"],
        "arch": platform.machine(),
        "libc": os.confstr("CS_GNU_LIBC_VERSION"),
        "gcc": output(str(abi / "bin/cc"), "-dumpfullversion"),
        "sysroot_packages": (abi / "packages.txt").read_text().splitlines(),
        **native_tools(),
    }
    verify_builder(builder, recipe["target"])
    return builder


def check_target(recipe, *, building):
    target = recipe["target"]
    os_release = platform.freedesktop_os_release()
    require(
        target["arch"] == platform.machine() == "x86_64"
        and target["os"] == platform.system() == "Linux"
        and target["python"] == platform.python_version()
        and target["abi"] == sysconfig.get_config_var("SOABI"),
        "wrong target architecture, Python version or ABI",
    )
    current = os.confstr("CS_GNU_LIBC_VERSION")
    if building:
        require(
            target["distribution"] == os_release["ID"]
            and target["release"] == os_release["VERSION_ID"]
            and target["libc"] == current,
            "build platform changed, use another installation root",
        )
    else:

        def glibc(version):
            require(re.fullmatch(r"glibc \d+\.\d+", version), "expected glibc")
            return tuple(map(int, version.split()[1].split(".")))

        require(glibc(current) >= glibc(target["libc"]), "host glibc is too old")


def runtime_digest(venv):
    """Compare application files across fresh, relocatable offline installations."""
    site = venv / "lib/python3.12/site-packages"
    require(site.is_dir() and not site.is_symlink(), "missing Python runtime")
    result = hashlib.sha256()
    for path in sorted(site.rglob("*")):
        rel = path.relative_to(site)
        require(not path.is_symlink(), f"unexpected site symlink {rel}")
        if path.is_dir() or ("__pycache__" in rel.parts and path.suffix == ".pyc"):
            continue
        require(path.is_file(), f"unexpected runtime file {rel}")
        # Installers regenerate these metadata files, including absolute file:// URLs
        # and the hashes of local launchers. Check the native origin separately.
        if path.parent.name.endswith(".dist-info") and path.name in (
            "RECORD",
            "direct_url.json",
            "uv_cache.json",
            "REQUESTED",
        ):
            continue
        result.update(os.fsencode(rel) + b"\0")
        result.update(bytes.fromhex(digest(path)))
    return result.hexdigest()


def compiler(root, recipe):
    tools = versions(root)
    node = output("node", "--version")
    pnpm = output("pnpm", "--version")
    rust = output("rustc", "-Vv")
    require(
        node == "v" + tools["NODE_VERSION"]
        and pnpm == tools["PNPM_VERSION"]
        and rust == recipe["toolchain"]["rust"]
        and rust.startswith("rustc " + tools["RUST_VERSION"] + " ")
        and output("pg_ctl", "--version") == "pg_ctl (PostgreSQL) " + tools["POSTGRES_VERSION"],
        "service build toolchain mismatch",
    )
    return {
        "node": node,
        "pnpm": pnpm,
        "rust": rust,
        "postgres": tools["POSTGRES_VERSION"],
        "services": ["cargo", "build", "--release", "--locked", "--bins"],
        "service_rustflags": [
            "--remap-path-prefix=<CARGO_HOME>=cargo",
            "--remap-path-prefix=<target-dir>=target",
        ],
        "frontend": ["pnpm install --frozen-lockfile", "pnpm run build"],
    }


def provenance(root, common, proof):
    recipe = proof["inputs"]
    target = recipe["target"]
    tools = versions(root)
    require(
        proof["build_id"] == fingerprint(recipe)
        and recipe["source"] == tools["NAUTILUS_COMMIT"]
        and recipe["mode"] in ("release", "ci-pr")
        and recipe["profile"] == ("release" if recipe["mode"] == "release" else "ci-pr-wheel")
        and recipe["high_precision"] is True
        and recipe["target"]["python"] == tools["PYTHON_VERSION"]
        and DIGEST.fullmatch(proof["sha256"])
        and proof["extensions"],
        "unverified Nautilus build",
    )
    version = (root / "fertile/VERSION").read_text().strip()
    require(re.fullmatch(r"(?:0|[1-9]\d*)(?:\.(?:0|[1-9]\d*)){2}", version), "invalid version")
    components = common["components"]
    require(
        all(COMMIT.fullmatch(s) for s in (common["fertile"], *components.values())),
        "invalid release revision",
    )
    return {
        "format": 2,
        "fertile_version": version,
        "fertile_commit": common["fertile"],
        **{f"{k}_commit": v for k, v in components.items()},
        "nautilus_commit": recipe["source"],
        "nautilus": {
            "commit": recipe["source"],
            "build_id": proof["build_id"],
            "manifest_sha256": digest(root / "runtime/nautilus.json"),
            "wheel": proof["wheel"],
            "sha256": proof["sha256"],
        },
        "build_mode": recipe["mode"],
        "high_precision": True,
        "target_os": target["os"],
        "target_arch": target["arch"],
        "target": target,
        "python_binary_sha256": digest(root / "runtime/venv/bin/python"),
        "python_site_sha256": runtime_digest(root / "runtime/venv"),
    }


def handoff_digests(root):
    """A signed footprint for planning. Verification recomputes it from staged bytes."""
    paths = {
        "web": ("bin/web", "web/config"),
        "finance-api": (
            "bin/finance-api",
            "finance/config/base.yaml",
            "finance/config/stable.yaml",
        ),
        "finance-collector": (
            "bin/finance-collector",
            "finance/python/fertile_finance/collector_store.py",
            "finance/python/fertile_finance/data_layer/collector_store.py",
            "finance/python/fertile_finance/data_layer/watermark_io.py",
            "finance/python/fertile_finance/core/epoch.py",
            "finance/python/fertile_finance/core/history_paths.py",
        ),
        "collector-config": ("finance/config/collector",),
        "queue-schema": ("finance/sql",),
        "finance-backtest-worker": (
            "finance/scripts/finance-backtest-worker",
            "finance/python",
            "bin/finance-strategy",
        ),
        "migration": ("web/migrations",),
        "service-contract": (
            "fertile/deploy/services.yaml",
            "fertile/deploy/systemd",
            "fertile/scripts/supervision.py",
            "fertile/scripts/systemd_runtime.py",
            "fertile/scripts/systemd-service.sh",
            "fertile/scripts/postgres.sh",
            "fertile/scripts/handoff_start.py",
            "fertile/scripts/prepare-web-db.sql",
            "fertile/scripts/service_releases.py",
            "fertile/scripts/runtime_root.py",
            "fertile/scripts/hot_upgrade.py",
        ),
    }
    values = {}
    for group, parts in paths.items():
        files = {}
        for part in parts:
            path = root / part
            require(path.exists() and not path.is_symlink(), f"missing handoff input: {part}")
            files[part] = tree_digest(path) if path.is_dir() else digest(path)
        values[group] = fingerprint(files)
    # Host services are long-lived Python applications. Do not treat a change
    # to a host writer or the dispatcher as an update to an offline CLI.
    scripts = root / "fertile/scripts"
    values["host"] = fingerprint(
        {
            p.name: digest(p)
            for p in scripts.glob("*.py")
            if p.name.startswith(
                ("host_", "production_", "ibkr_", "ibgateway", "holder_", "market_")
            )
        }
    )
    return values


def drive_format_spec(root):
    import drive_migration

    return drive_migration.build_release_drive_format_spec(root / "fertile")


def create(root, common, scratch, wheel):
    proof = json.loads((root / "runtime/nautilus.json").read_bytes())
    recipe = proof["inputs"]
    portable = os.getenv("FERTILE_UBUNTU_CANDIDATE") == "1"
    check_target(recipe, building=not portable)
    require(
        recipe["mode"] == os.environ["BUILD_MODE"]
        and proof["wheel"] == wheel.name
        and proof["sha256"] == digest(wheel),
        "wheel differs from requested build",
    )
    lock_digests = {path: digest(scratch / path) for path in COMPONENT_LOCKS}
    lock_digests.update({path: digest(root / path) for path in DEPLOY_LOCKS})
    for path, sha in recipe["sha256"].items():
        name = "finance/" + path
        require(digest(scratch / name) == sha, f"unexpected Wheel input {path}")
        lock_digests[name] = sha
    value = {
        **common,
        **provenance(root, common, proof),
        "build_source": {
            "repository": "https://github.com/viramoon/fertile",
            "commit": common["fertile"],
            "github_run_id": os.getenv("GITHUB_RUN_ID"),
            "github_run_attempt": os.getenv("GITHUB_RUN_ATTEMPT"),
        },
        "built_at": datetime.now(UTC).isoformat(),
        "toolchain": compiler(root, recipe),
        "dependency_sha256": lock_digests,
        "handoff": handoff_digests(root),
        "drive_format": drive_format_spec(root),
    }
    if portable:
        value["build_source"]["builder"] = candidate_builder(root, recipe)
    return value | {"release_id": fingerprint(value)}


def verify(root, common, manifest, *, reuse):
    unsigned = dict(manifest)
    seal = unsigned.pop("release_id")
    require(seal == fingerprint(unsigned), "release manifest digest mismatch")
    if "handoff" in manifest:
        require(handoff_digests(root) == manifest["handoff"], "service handoff digest mismatch")
    if "drive_format" in manifest or (root / "fertile/scripts/drive_migration.py").is_file():
        import drive_migration

        recorded_df = manifest.get("drive_format")
        require(recorded_df == drive_format_spec(root), "drive format migration manifest mismatch")
        drive_migration.validate_release_gate(recorded_df, repo_root=root / "fertile")
    proof_path = root / "runtime/nautilus.json"
    require(proof_path.is_file() and not proof_path.is_symlink(), "missing wheel evidence")
    proof = json.loads(proof_path.read_bytes())
    recipe = proof["inputs"]
    expected = provenance(root, common, proof)
    require(all(manifest[k] == v for k, v in expected.items()), "incompatible release identity")
    require(manifest["build_source"]["commit"] == common["fertile"], "source commit mismatch")
    locks = manifest["dependency_sha256"]
    require(all(DIGEST.fullmatch(locks[name]) for name in COMPONENT_LOCKS), "missing lock digest")
    for name, sha in recipe["sha256"].items():
        require(locks["finance/" + name] == sha, f"recipe mismatch: {name}")
    for path in ("finance/toolchain.env", "finance/pyproject.toml", *DEPLOY_LOCKS):
        require(digest(root / path) == locks[path], f"changed toolchain: {path}")
    builder = manifest["build_source"].get("builder")
    if builder is not None:
        verify_builder(builder, recipe["target"])
    check_target(recipe, building=reuse and builder is None)
    if reuse:
        require(
            os.environ["BUILD_MODE"] == manifest["build_mode"],
            "same commit has a different BUILD_MODE, use a separate FERTILE_ROOT",
        )
        require(os.environ["HIGH_PRECISION"] == "true", "precision downgrade")
        require(compiler(root, recipe) == manifest["toolchain"], "changed toolchain")
        if builder is not None or os.getenv("FERTILE_UBUNTU_CANDIDATE") == "1":
            require(
                os.getenv("FERTILE_UBUNTU_CANDIDATE") == "1"
                and builder == candidate_builder(root, recipe),
                "candidate builder changed",
            )
        else:
            require(
                all(recipe["toolchain"][k] == v for k, v in native_tools().items()),
                "native toolchain changed",
            )
        require(
            output("cargo", "-V") == recipe["toolchain"]["cargo"]
            and output("uv", "--version").split()[1] == recipe["toolchain"]["uv"]
            and output("clang", "--version").splitlines()[0] == recipe["toolchain"]["clang"]
            and output("ld.lld", "--version").splitlines()[0] == recipe["toolchain"]["lld"],
            "native toolchain changed",
        )
        if "FINANCE_WHEEL_MANIFEST_SHA256" in os.environ or "FINANCE_WHEEL_DIR" in os.environ:
            require(
                os.path.isabs(os.environ.get("FINANCE_WHEEL_DIR", ""))
                and digest(proof_path) == os.environ.get("FINANCE_WHEEL_MANIFEST_SHA256"),
                "different approved Wheel requested",
            )
    return proof_path
