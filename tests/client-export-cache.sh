#!/usr/bin/env bash
# Check the producer chosen by both clients, without external dependencies or writes to real clients.
set -euo pipefail
root=$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")/.." && pwd)
work=$(mktemp -d)
trap 'rm -rf -- "$work"' EXIT
export CARGO_NET_OFFLINE=true
export GIT_AUTHOR_DATE=2001-01-01T00:00:00Z GIT_COMMITTER_DATE=2001-01-01T00:00:00Z

check_exporter() (
    local consumer=$1 producer=$2 package=$3 marker revision code names_input
    local script=gen-$producer-client.sh
    mkdir -p "$work/$consumer/scripts" "$work/$consumer/source/src"
    cp "$root/$consumer/scripts/$script" "$work/$consumer/scripts/"
    cd "$work/$consumer/source"
    git init --quiet
    export CARGO_TARGET_DIR="$work/$consumer/target" EXPORT_MARKER="$work/$consumer/marker"
    export EXPECTED_NAMES="$work/$consumer/expected-names.json"
    if [[ $producer == finance ]]; then
        mkdir scripts
        names_input=scripts/export_market_reference.py
    else
        names_input=src/market-names.json
        # Only the temporary frontend needs this one offline formatter invocation.
        cat > ../scripts/pnpm <<'SH'
#!/usr/bin/env bash
set -euo pipefail
[[ $# == 4 && $1 == exec && $2 == prettier && $3 == --stdin-filepath &&
   $4 == src/domain/market/market-names.json ]]
cmp -s - "$EXPECTED_NAMES" || { echo 'unexpected Web market names revision' >&2; exit 1; }
cat "$EXPECTED_NAMES"
SH
        chmod +x ../scripts/pnpm
        export PATH="$work/$consumer/scripts:$PATH"
    fi
    printf '[package]\nname = "%s"\nversion = "0.0.0"\nedition = "2021"\n' "$package" > Cargo.toml
    for marker in A B; do
        if [[ $producer == finance ]]; then
            cat > "$names_input" <<PY
import os
import sys
from pathlib import Path

names = '{"indices":["TEST_$marker"]}\\n'
if names != Path(os.environ["EXPECTED_NAMES"]).read_text():
    raise SystemExit("unexpected Finance market names revision")
Path(sys.argv[1]).write_text(names)
PY
        else
            printf '{"indices":["TEST_%s"]}\n' "$marker" > "$names_input"
        fi
        # Deliberately stop after observing the selected binary, before generating a client.
        cat > src/main.rs <<RS
fn main() {
    assert_eq!(std::env::args().nth(1).as_deref(), Some("export-openapi"));
    std::fs::write(std::env::var_os("EXPORT_MARKER").unwrap(), "$marker").unwrap();
    std::process::exit(42);
}
RS
        cargo generate-lockfile --offline --quiet
        git add Cargo.toml Cargo.lock src/main.rs "$names_input"
        git -c user.name='Contract test' -c user.email='contract-test@example.invalid' commit -qm "$marker"
    done
    for revision in HEAD^ HEAD HEAD^; do
        marker=$(git show -s --format=%s "$revision")
        printf '{"indices":["TEST_%s"]}\n' "$marker" > "$EXPECTED_NAMES"
        : > "$EXPORT_MARKER"
        code=0
        bash "../scripts/$script" "from-$producer" "$PWD" "$(git rev-parse "$revision")" || code=$?
        if [[ $code != 42 || $(<"$EXPORT_MARKER") != "$marker" ]]; then
            echo "$consumer expected exporter $marker, got '$(<"$EXPORT_MARKER")' (exit $code)" >&2
            exit 1
        fi
    done
    echo "$consumer used the requested $producer exporter for A, B, A"
)
check_exporter web finance finance-api
check_exporter frontend web web
