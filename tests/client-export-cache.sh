#!/usr/bin/env bash
# Check the producer chosen by both clients, without external dependencies or writes to real clients.
set -euo pipefail
root=$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")/.." && pwd)
work=$(mktemp -d)
trap 'rm -rf -- "$work"' EXIT
export CARGO_NET_OFFLINE=true
export GIT_AUTHOR_DATE=2001-01-01T00:00:00Z GIT_COMMITTER_DATE=2001-01-01T00:00:00Z

check_exporter() (
    local consumer=$1 producer=$2 package=$3 marker revision code
    local script=gen-$producer-client.sh
    mkdir -p "$work/$consumer/scripts" "$work/$consumer/source/src"
    cp "$root/$consumer/scripts/$script" "$work/$consumer/scripts/"
    cd "$work/$consumer/source"
    git init --quiet
    export CARGO_TARGET_DIR="$work/$consumer/target" EXPORT_MARKER="$work/$consumer/marker"
    printf '[package]\nname = "%s"\nversion = "0.0.0"\nedition = "2021"\n' "$package" > Cargo.toml
    for marker in A B; do
        # Deliberately stop after observing the selected binary, before generating a client.
        cat > src/main.rs <<RS
fn main() {
    assert_eq!(std::env::args().nth(1).as_deref(), Some("export-openapi"));
    std::fs::write(std::env::var_os("EXPORT_MARKER").unwrap(), "$marker").unwrap();
    std::process::exit(42);
}
RS
        cargo generate-lockfile --offline --quiet
        git add Cargo.toml Cargo.lock src/main.rs
        git -c user.name='Contract test' -c user.email='contract-test@example.invalid' commit -qm "$marker"
    done
    for revision in HEAD^ HEAD HEAD^; do
        marker=$(git show -s --format=%s "$revision")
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
