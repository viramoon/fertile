#!/usr/bin/env python3
"""Record and verify the locally built deployment; no release tag is created."""

import hashlib
import json
import os
import subprocess
from importlib import metadata
from pathlib import Path
import sys
from urllib.parse import urlparse, unquote

sys.path.insert(0, str(Path(__file__).resolve().parent))
import release_identity


def digest(path):
    with path.open("rb") as file:
        return hashlib.file_digest(file, "sha256").hexdigest()


# These files first shipped together. Detect any partial payload, including
# one that lost both of the original discovery markers during a copy.
MARKET_FILES = (
    "core/market_policy.json",
    "core/market_policy.py",
    "core/contract_spec.py",
    "domain/reference_plan.py",
    "runtime/reference_owner.py",
    "runtime/reference_controller.py",
    "data_layer/reference_details.py",
    "data_layer/reference_queue.py",
    "data_layer/contract_catalog.py",
    "data_layer/option_terms.py",
    "data_layer/option_history/repair.py",
    "data_layer/listing_directory.py",
    "data_layer/verified_objects.py",
    "data_layer/contract_projection.py",
    "data_layer/contract_history.py",
    "domain/capital.py",
    "domain/contract_ledger.py",
    "runtime/contract_account.py",
    "runtime/contract_backtest.py",
    "runtime/contract_audit.py",
)


def check_market_artifacts(root):
    """Older versions have none of the paired Finance modules."""
    base = root / "finance/python/fertile_finance"
    operator = root / "fertile/deploy/setup/index.html"
    paired = any(os.path.lexists(base / name) for name in MARKET_FILES)
    if paired or (operator.is_file() and b"intentPanel" in operator.read_bytes()):
        for name in (
            "production_intent.py",
            "production_approvals.py",
            "production_listings.py",
            "production_contracts.py",
        ):
            path = root / "fertile/scripts" / name
            if path.is_symlink() or not path.is_file() or path.stat().st_size == 0:
                raise ValueError(f"missing host console component: {name}")
    if paired:
        for name in MARKET_FILES:
            path = base / name
            if path.is_symlink() or not path.is_file() or path.stat().st_size == 0:
                raise ValueError(f"missing Finance market component: {name}")
        policy = json.loads((base / "core/market_policy.json").read_bytes())
        if not isinstance(policy, dict) or policy.get("version") != "market-policy.v1":
            raise ValueError("unsupported Finance market policy")


def installed_wheel():
    direct = json.loads(
        metadata.distribution("nautilus_trader").read_text("direct_url.json") or "{}"
    )
    uri = urlparse(direct["url"])
    if uri.scheme != "file" or uri.netloc:
        raise ValueError("Nautilus must be installed from the local source wheel")
    return Path(unquote(uri.path)), direct.get("archive_info", {}).get("hashes", {}).get("sha256")


def wheel_for(commit):
    wheel, installed_hash = installed_wheel()
    expected, filename = (wheel.parent / "SHA256SUMS").read_text().strip().split(maxsplit=1)
    if (wheel.parent / "source-commit").read_text().strip() != commit:
        raise ValueError("wheel source does not match the locked gitlink")
    if (
        filename.removeprefix("./") != wheel.name
        or digest(wheel) != expected
        or (installed_hash and installed_hash != expected)
    ):
        raise ValueError("wheel filename or SHA256 differs from the source build")
    return wheel


def check_strategy_artifacts(root):
    for name in ("bin/finance-strategy", "finance/scripts/finance-strategies"):
        path = root / name
        if not path.is_file() or not os.access(path, os.X_OK):
            raise ValueError(f"missing deployment executable: {name}")
    for name in (
        "finance/python/fertile_finance/domain/minute_strategy.py",
        "finance/python/fertile_finance/runtime/strategy_library.py",
    ):
        if not (root / name).is_file():
            raise ValueError(f"missing strategy deployment file: {name}")
    # The controller also builds and verifies v1 revisions on rollback.
    # Detect a partial v2 payload even if both newly shipped files are absent.
    seats = "fertile/scripts/market_seats.py"
    runtime = "finance/python/fertile_finance/runtime"
    reader = f"{runtime}/minute_inputs.py"
    consumers = (root / runtime / name for name in ("paper_feed.py", "decision.py"))
    if (
        (root / seats).is_file()
        or (root / reader).is_file()
        or any(path.is_file() and b"minute_inputs" in path.read_bytes() for path in consumers)
    ):
        for name in (seats, reader):
            if not (root / name).is_file():
                raise ValueError(f"missing strategy deployment file: {name}")


def main():
    command, *args = sys.argv[1:]
    if command == "optional-bins":
        component, source = args
        allowed = {
            "finance": {
                "finance-binance",
                "finance-decision",
                "finance-hyperliquid",
                "finance-market-wal",
                "finance-strategy",
            },
            "web": {"web-notifier"},
        }[component]
        packages = json.loads(Path(source).read_text())["packages"]
        built = {
            target["name"]
            for package in packages
            for target in package["targets"]
            if "bin" in target["kind"] and not target.get("required-features")
        }
        for name in sorted(allowed & built):
            print(name)
        return
    if command == "distribution":
        wheel, sha = installed_wheel()
        print(json.dumps({"wheel": wheel.name, "sha256": sha}))
        return
    if command == "wheel":
        print(wheel_for(args[0]))
        return
    if command == "check-drive-format":
        import drive_migration

        target_root = Path(args[0]).resolve() if args else Path(__file__).resolve().parents[1]
        spec = drive_migration.build_release_drive_format_spec(target_root)
        result = drive_migration.validate_release_gate(spec, repo_root=target_root)
        print(json.dumps(result, ensure_ascii=False, sort_keys=True))
        return
    directory, ref, finance, web, frontend, *extra = args
    root = Path(directory)
    services = root / "fertile/deploy/services.yaml"
    # Releases predating the worker may use plain YAML rather than JSON.
    declared = services.read_bytes() if services.is_file() else b""
    if b'"research_tools"' in declared:
        release_identity.verify_research_tools(root)
    if b"finance-strategy-sync" in declared:
        check_strategy_artifacts(root)
    if b"host-setup" in declared:
        # Inspect the packaged entry point so pre-migration releases can
        # still be verified on rollback without requiring newer components.
        scripts = root / "fertile/scripts"
        entry = scripts / "host_setup.py"
        if not entry.is_file():
            raise ValueError("missing host console component: host_setup.py")
        console = entry.read_bytes()
        if b"host_research" in console:
            for name in (
                "host_research.py",
                "production_research_dispatcher.py",
                "research_routing.py",
                "research_admission.py",
                "research_managed.py",
            ):
                if not (scripts / name).is_file():
                    raise ValueError(f"missing host console component: {name}")
            if not (root / "fertile/deploy/setup/research.js").is_file():
                raise ValueError("missing host console resource: research.js")
        if b"production_market" in console:
            for name in ("production_service.py", "production_policy.py", "production_market.py"):
                if not (scripts / name).is_file():
                    raise ValueError(f"missing host console component: {name}")
            supervisor = (scripts / "production_service.py").read_bytes()
            if b"production_backfill" in supervisor:
                for name in (
                    "production_backfill.py",
                    "production_status.py",
                    "research_signals.py",
                ):
                    if not (scripts / name).is_file():
                        raise ValueError(f"missing host console component: {name}")
            if b"production_market_requests" in supervisor:
                for name in ("production_jobs.py", "production_market_requests.py"):
                    if not (scripts / name).is_file():
                        raise ValueError(f"missing host console component: {name}")
            if b"production_intent" in supervisor:
                check_market_artifacts(root)
            if b"production_references" in supervisor:
                if not (scripts / "production_references.py").is_file():
                    raise ValueError("missing host console component: production_references.py")
        for name in (
            *(["host_holder.py"] if b"holder_service" in console else []),
            *(["host_migration.py"] if b"host_migration" in console else []),
            *(["drive_migration.py"] if b"drive_migration" in console else []),
            "host_drive.py",
            "host_config.py",
            *(["host_smtp.py"] if b"host_smtp" in console else []),
            "host_strategy.py",
            "host_gateway.py",
            "ibkr_config.py",
            "ibgateway.py",
            "ibgateway.sh",
            "ibgateway-java",
            "install-ibgateway.sh",
        ):
            if not (root / "fertile/scripts" / name).is_file():
                raise ValueError(f"missing host console component: {name}")
        channels = scripts / "host_subaccounts.py"
        if (
            b"host_subaccounts" in (scripts / "host_strategy.py").read_bytes()
            and not channels.is_file()
        ):
            raise ValueError("missing host console component: host_subaccounts.py")
        if channels.is_file() and b"host_account_workers" in channels.read_bytes():
            if not (scripts / "host_account_workers.py").is_file():
                raise ValueError("missing host console component: host_account_workers.py")
        for name in ("index.html", "setup.css", "setup.js", "requirements-sdk.txt"):
            if not (root / "fertile/deploy/setup" / name).is_file():
                raise ValueError(f"missing host console resource: {name}")
        for name in (
            "finance-execute-live",
            "finance-execute",
            "finance-decision",
            "finance-paper-feed",
        ):
            if not os.access(root / "finance/scripts" / name, os.X_OK):
                raise ValueError(f"missing host console executable: {name}")
        runtime = root / "finance/python/fertile_finance/runtime"
        if b"host_onboarding" in console:
            from runtime_root import require_managed_accounts

            path = scripts / "host_onboarding.py"
            if path.is_symlink() or not path.is_file() or not path.stat().st_size:
                raise ValueError(f"missing host console account component: {path.name}")
            require_managed_accounts(root)
        if not (runtime / "live_execution.py").is_file():
            raise ValueError("missing dedicated execution module")
        # Check the packaged imports, not the controller's Finance revision.
        # Older gateways handled their own reports and remain valid on rollback.
        consumers = (
            runtime / name
            for name in ("accounts/ibkr.py", "paper_gateway.py", "account_gateway.py")
        )
        if any(
            not path.is_symlink() and path.is_file() and b"ibkr_reports" in path.read_bytes()
            for path in consumers
        ):
            reports = runtime / "ibkr_reports.py"
            if reports.is_symlink() or not reports.is_file() or not reports.stat().st_size:
                raise ValueError("missing host console account component: ibkr_reports.py")
        # The older pair of commands remains valid on rollback. A partial
        # account-mode update cannot be mistaken for a complete deployment.
        commands = ("finance-execute", "finance-execute-live")
        supported = {
            name
            for name in commands
            if b"--subaccounts" in (root / "finance/scripts" / name).read_bytes()
        }
        if supported or (runtime / "account_execution.py").is_file():
            for name in commands:
                if name not in supported:
                    raise ValueError(f"missing host console account mode: {name}")
            for name in (
                "account_execution.py",
                "account_authority.py",
                "account_gateway.py",
                "account_signals.py",
                "account_strategies.py",
            ):
                if not (runtime / name).is_file():
                    raise ValueError(f"missing host console account component: {name}")
    if b"finance-research-dispatcher" in declared:
        for name in (
            "fertile/scripts/production_research_dispatcher.py",
            "fertile/scripts/host_subaccounts.py",
            "finance/python/fertile_finance/runtime/subaccount_coordinator.py",
            "finance/python/fertile_finance/runtime/subaccount_risk.py",
            "finance/python/fertile_finance/runtime/research/colab_dispatcher.py",
            "finance/python/fertile_finance/runtime/research/colab_reaper.py",
            "finance/python/fertile_finance/runtime/research/policy_grant.py",
        ):
            if not (root / name).is_file():
                raise ValueError(f"missing research dispatcher deployment file: {name}")
    if b"finance-options" in declared:
        worker = root / "finance/scripts/finance-options"
        if not worker.is_file() or not os.access(worker, os.X_OK):
            raise ValueError("missing deployment executable: finance-options")
        for name in (
            "fertile/scripts/option_preflight.py",
            "finance/python/fertile_finance/runtime/options.py",
            "finance/python/fertile_finance/data_layer/option_history/runner.py",
            "finance/sql/option-research.sql",
        ):
            if not (root / name).is_file():
                raise ValueError(f"missing option history deployment file: {name}")
    for name in (
        "bin/finance-api",
        "bin/finance-collector",
        "bin/finance-ib",
        "bin/web",
        "finance/scripts/finance-backtest-worker",
        "runtime/venv/bin/python",
    ):
        if not os.access(root / name, os.X_OK):
            raise ValueError(f"missing deployment executable: {name}")
    for name in (
        "static/index.html",
        "web/config/base.yaml",
        "finance/sql/backtest-queue.sql",
        "finance/pyproject.toml",
        "finance/vendor/nautilus_trader/pyproject.toml",
        "finance/vendor/nautilus_trader/examples/backtest/example_01_load_bars_from_custom_csv/run_example.py",
    ):
        if not (root / name).is_file():
            raise ValueError(f"missing deployment file: {name}")
    common = {
        "fertile": ref,
        "components": {"finance": finance, "web": web, "frontend": frontend},
        "sha256": {
            part: release_identity.tree_digest(root / part)
            for part in ("bin", "static", "web", "finance", "fertile")
        },
    }
    manifest = root / "manifest.json"
    if command == "create":
        commit, wheel, *source = extra
        value = {
            "format": 1,
            **common,
            "nautilus": {
                "commit": commit,
                "wheel": Path(wheel).name,
                "sha256": digest(Path(wheel)),
            },
        }
        if source:
            value = release_identity.create(root, common, Path(source[0]), Path(wheel))
            if value["nautilus_commit"] != commit:
                raise ValueError("Nautilus gitlink differs from the wheel")
        elif (root / "runtime/nautilus.json").exists():
            raise ValueError("cannot downgrade a verified release to format 1")
        manifest.write_text(json.dumps(value, indent=2, sort_keys=True) + "\n")
    elif command in ("verify", "reuse"):
        recorded = json.loads(manifest.read_text())
        if any(recorded.get(key) != value for key, value in common.items()):
            raise ValueError("installed payload or its locked revisions differ from manifest.json")
        proof_args = []
        if recorded["format"] == 2:
            proof_args.append(
                str(release_identity.verify(root, common, recorded, reuse=command == "reuse"))
            )
        elif (
            recorded["format"] != 1
            or (root / "runtime/nautilus.json").exists()
            or command == "reuse"
        ):
            raise ValueError("unverified build profile, keep legacy releases for rollback only")
        python = root / "runtime/venv/bin/python"
        installed = json.loads(subprocess.check_output([str(python), __file__, "distribution"]))
        if installed["wheel"] != recorded["nautilus"]["wheel"] or (
            installed["sha256"] and installed["sha256"] != recorded["nautilus"]["sha256"]
        ):
            raise ValueError("installed Nautilus distribution differs from the recorded wheel")
        subprocess.run(
            [str(python), str(root / "finance/scripts/verify-source.py"), *proof_args],
            env={**os.environ, "PYTHONDONTWRITEBYTECODE": "1"},
            check=True,
        )
        source = dict(
            line.split("=", 1)
            for line in (root / "finance/toolchain.env").read_text().splitlines()
            if line and not line.startswith("#")
        )
        if recorded["nautilus"]["commit"] != source["NAUTILUS_COMMIT"]:
            raise ValueError("Nautilus manifest commit differs from finance toolchain")
    else:
        raise ValueError(f"unknown manifest operation: {command}")


if __name__ == "__main__":
    main()
