finance_python := env_var_or_default("FERTILE_FINANCE_CHECK_PYTHON", "python")

[working-directory: 'frontend']
check-frontend: (show-checkout "frontend")
    pnpm typecheck
    pnpm lint
    pnpm test
    pnpm build

[working-directory: 'web']
check-web: (show-checkout "web")
    cargo fmt --all -- --check
    SQLX_OFFLINE=true cargo clippy --workspace --locked --all-targets -- -D warnings
    SQLX_OFFLINE=true cargo test --workspace --locked --test finance_client_wire --test quality_publish
    SQLX_OFFLINE=true cargo test --workspace --locked --doc

[working-directory: 'finance']
check-finance: (show-checkout "finance")
    #!/usr/bin/env bash
    set -eu
    test_root=$(mktemp -d)
    trap 'rm -rf -- "$test_root"' EXIT
    mkdir "$test_root/data" "$test_root/research"
    export FERTILE_DATA_ROOT="$test_root/data" FERTILE_RESEARCH_ROOT="$test_root/research"
    export FINANCE_STRATEGY_BIN=${FINANCE_STRATEGY_BIN:-$(realpath -m "${CARGO_TARGET_DIR:-target}/debug/finance-strategy")}
    python_executable={{quote(finance_python)}}
    status=0
    cargo test --workspace --locked || status=1
    PYTHONPATH=python "$python_executable" -B -m unittest discover -s tests -v || status=1
    if [[ -f scripts/check_python_static.py ]]; then
        ruff check --no-cache || status=1
        "$python_executable" -B scripts/check_python_static.py format || status=1
        "$python_executable" -B scripts/check_python_static.py types --pythonpath "$(command -v "$python_executable")" || status=1
    else
        echo 'Finance checkout lacks its own static-check configuration; checking without a Finance baseline.'
        ruff check --no-cache --config ../scripts/ruff.toml python tests scripts || status=1
        ruff format --no-cache --config ../scripts/ruff.toml --check python tests scripts || status=1
        PYTHONPATH=python pyright --pythonpath "$(command -v "$python_executable")" --pythonversion 3.12 python tests scripts || status=1
    fi
    exit "$status"

check-scripts:
    python -B scripts/check_python_static.py

check-contracts:
    #!/usr/bin/env bash
    status=0
    set -x
    bash scripts/contract-diff.sh || status=1
    bash tests/contract-drift.sh || status=1
    exit "$status"

check-all:
    #!/usr/bin/env bash
    status=0
    for recipe in check-frontend check-web check-finance check-scripts check-contracts; do
        {{quote(just_executable())}} --justfile {{quote(justfile())}} "$recipe" || status=1
    done
    exit "$status"

[private]
show-checkout module:
    @prefix=$(git -C {{module}} rev-parse --show-prefix) && test -z "$prefix" || { echo 'Initialize the {{module}} submodule before running this check.' >&2; exit 1; }
    @commit=$(git -C {{module}} rev-parse --verify HEAD) && printf '%s HEAD %s\n' {{module}} "$commit"
