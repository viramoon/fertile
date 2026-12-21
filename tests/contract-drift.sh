#!/usr/bin/env bash
# Exercise real drift detection in disposable checkouts; never alter a developer's snapshots or clients.
set -euo pipefail
case ${1:-} in
    ''|--pins-only) ;;
    *) echo 'Usage: tests/contract-drift.sh [--pins-only]' >&2; exit 2 ;;
esac
[[ $# -le 1 ]] || exit 2
root=$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")/.." && pwd)
work=$(mktemp -d)
trap 'rm -rf -- "$work"' EXIT
target=$work/fertile
git clone --quiet --local --no-hardlinks --no-checkout "$root" "$target"
git -C "$target" checkout --quiet --detach "$(git -C "$root" rev-parse HEAD)"
git -C "$target" -c protocol.file.allow=always \
    -c "submodule.finance.url=$root/finance" -c "submodule.web.url=$root/web" \
    -c "submodule.frontend.url=$root/frontend" submodule update --quiet --init

expect_failure() {
    local case_name=$1 match=$2
    shift 2
    if (cd "$target" && bash scripts/contract-diff.sh "$@") > "$work/output" 2>&1; then
        echo "Unexpected pass: $case_name" >&2; return 1
    fi
    if ! grep -Fq -- "$match" "$work/output"; then
        cat "$work/output" >&2
        echo "Unexpected error: $case_name" >&2; return 1
    fi
    printf 'Detected %s\n' "$case_name"
}

checkout_gitlink() {
    git -C "$target/$1" checkout --quiet --detach "$2"
    git -C "$target" add "$1"
}

commit_gitlink_fixture() {
    local component=$1 file=$2 message=$3
    git -C "$target/$component" add -- "$file"
    git -C "$target/$component" -c user.name='Contract test' -c user.email='contract-test@example.invalid' \
        commit --quiet -m "$message"
    git -C "$target" add "$component"
}

bash "$target/scripts/contract-diff.sh" --check-integration-pins

# The exact-pin command still requires every consumer to record the current producer gitlink.
git -C "$target/finance" rev-parse HEAD > "$target/web/openapi/finance.commit"
git -C "$target/web" rev-parse HEAD > "$target/frontend/openapi/web.commit"
bash "$target/scripts/contract-diff.sh" --check-pins
git -C "$target/finance" rev-parse HEAD^ > "$target/web/openapi/finance.commit"
expect_failure 'finance ancestor substituted for the exact pin' 'finance.commit' --check-pins
git -C "$target/finance" rev-parse HEAD > "$target/web/openapi/finance.commit"
same_web_tree=$(git -C "$target/web" -c user.name='Contract test' -c user.email='contract-test@example.invalid' \
    commit-tree 'HEAD^{tree}' -p HEAD -m 'Fixture with the same web tree and a different SHA')
printf '%s\n' "$same_web_tree" > "$target/frontend/openapi/web.commit"
expect_failure 'same web tree substituted for the exact pin' 'web.commit' --check-pins
git -C "$target/web" restore openapi/finance.commit
expect_failure 'uncommitted producer marker' 'web.commit: differs from the consumer gitlink' --check-integration-pins
git -C "$target/finance" rev-parse HEAD > "$target/web/openapi/finance.commit"
git -C "$target/web" rev-parse HEAD > "$target/frontend/openapi/web.commit"
sed -i '1s/^/ /' "$target/web/openapi/finance.market-status-sse.schema.json"
expect_failure 'consumer versioned read-stream drift' 'finance.market-status-sse.schema.json' --check-pins
git -C "$target/web" restore openapi/finance.market-status-sse.schema.json
if [[ -f $target/web/openapi/finance.option-flow-stream-examples.json ]]; then
    flow_examples=openapi/finance.option-flow-stream-examples.json
    sed -i '1s/^/ /' "$target/web/$flow_examples"
    expect_failure 'consumer option-flow stream drift' "$flow_examples" --check-pins
    git -C "$target/web" restore "$flow_examples"
fi
git -C "$target/web" restore openapi/finance.commit
git -C "$target/frontend" restore openapi/web.commit

# Exercise actual ancestry and require unchanged producer contracts in both layers.
web_pin=$(git -C "$target/web" rev-parse HEAD)
checkout_gitlink web "$same_web_tree"
bash "$target/scripts/contract-diff.sh" --check-integration-pins
web_snapshot=openapi/web.openapi.json
sed -i '1s/^/ /' "$target/web/$web_snapshot"
commit_gitlink_fixture web "$web_snapshot" 'Fixture with changed web OpenAPI snapshot'
expect_failure 'web ancestor differs in OpenAPI snapshot' 'differ in openapi/web.openapi.json' --check-integration-pins
unrelated_web=$(git -C "$target/web" -c user.name='Contract test' -c user.email='contract-test@example.invalid' \
    commit-tree "$web_pin^{tree}" -m 'Fixture with the same web tree and unrelated history')
checkout_gitlink web "$unrelated_web"
expect_failure 'same web tree from unrelated history' 'not an ancestor' --check-integration-pins
checkout_gitlink web "$web_pin"

finance_pin=$(git -C "$target/finance" rev-parse HEAD)
next_finance=$(git -C "$target/finance" -c user.name='Contract test' -c user.email='contract-test@example.invalid' \
    commit-tree 'HEAD^{tree}' -p HEAD -m 'Fixture with the same finance tree and a different SHA')
checkout_gitlink finance "$next_finance"
bash "$target/scripts/contract-diff.sh" --check-integration-pins
stream=protocol/v1/market-status-sse.schema.json
sed -i '1s/^/ /' "$target/finance/$stream"
commit_gitlink_fixture finance "$stream" 'Fixture with changed versioned stream schema'
expect_failure 'finance ancestor differs in checked protocol' 'differ in protocol/' --check-integration-pins
checkout_gitlink finance "$finance_pin"

if [[ ${1:-} == --pins-only ]]; then exit 0; fi
bash "$target/tests/client-export-cache.sh"
[[ -d $root/frontend/node_modules ]] || { echo 'Install frontend dependencies with pnpm first' >&2; exit 1; }
# pnpm exec can re-link an installation for its current path. Sharing node_modules
# would leave the caller's dependencies pointing into a deleted checkout.
frontend_links() {
    find "$root/frontend/node_modules/" -maxdepth 2 -type l -printf '%P\t%l\0' | LC_ALL=C sort -z
}
frontend_links > "$work/links.before"
cp -a --reflink=auto -- "$root/frontend/node_modules/." "$target/frontend/node_modules"
if [[ $target/frontend/node_modules -ef $root/frontend/node_modules ]]; then
    echo 'Contract tests require an independent frontend installation' >&2
    exit 1
fi

# Keep JSON valid: semantically identical reformatting still violates the byte-for-byte export.
sed -i '1s/^/ /' "$target/contracts/finance.openapi.json"
expect_failure 'producer snapshot drift' 'finance.openapi.json'
git -C "$target" restore contracts/finance.openapi.json
printf '%040d\n' 0 > "$target/frontend/openapi/web.commit"
expect_failure 'wrong producer revision' 'web.commit'
git -C "$target/frontend" restore openapi/web.commit
empty_tree=$(git -C "$target/web" mktree </dev/null)
wrong_tree_commit=$(git -C "$target/web" -c user.name='Contract test' -c user.email='contract-test@example.invalid' \
    commit-tree "$empty_tree" -m 'Fixture with different producer source')
printf '%s\n' "$wrong_tree_commit" > "$target/frontend/openapi/web.commit"
expect_failure 'different producer tree' 'has a different tree from gitlink'
git -C "$target/frontend" restore openapi/web.commit
printf '\n// deliberate Rust client drift\n' >> "$target/web/crates/finance-client/src/lib.rs"
expect_failure 'generated Rust client drift' 'deliberate Rust client drift'
git -C "$target/web" restore crates/finance-client/src/lib.rs
printf '\n// deliberate TypeScript client drift\n' >> "$target/frontend/src/api/generated/index.ts"
expect_failure 'generated TypeScript client drift' 'deliberate TypeScript client drift'
git -C "$target/frontend" restore src/api/generated/index.ts

if [[ $(git -C "$target/web" rev-parse HEAD) == 6e5fd80a56c3ab2fd0634fd69ecec3b7315dcd06 ]]; then
    # Reproduce the published U5 pin, whose generated client still used W2a.
    frontend_pin=$(git -C "$target/frontend" rev-parse HEAD)
    git -C "$target/frontend" checkout --quiet --detach adce47d05acbf58aeb95c4bd8562ef7ebdf36f16
    git -C "$target" add frontend
    LC_ALL=C expect_failure 'W6 paired with the stale U5 client' 'frontend/openapi/web.openapi.json differ'
    git -C "$target/frontend" checkout --quiet --detach "$frontend_pin"
    git -C "$target" add frontend
fi

if [[ $(git -C "$target/frontend" rev-parse HEAD) == 3788ae986ea61762b4219fd17547b5e2840c93cb ]]; then
    # The old W4 frontend baseline is allowed only with the reviewed W2a gitlink.
    review_pin=$(git -C "$target/web" rev-parse HEAD)
    next_web=$(git -C "$target/web" -c user.name='Contract test' -c user.email='contract-test@example.invalid' \
        commit-tree 'HEAD^{tree}' -p HEAD -m 'Fixture outside the reviewed W2a pin')
    git -C "$target/web" checkout --quiet --detach "$next_web"
    git -C "$target" add web
    expect_failure 'stale frontend baseline used outside the W2a pin' 'has a different tree from gitlink'
    git -C "$target/web" checkout --quiet --detach "$review_pin"
    git -C "$target" add web
fi

git -C "$target/finance" rev-parse HEAD > "$target/web/openapi/finance.commit"
sed -i '1s/^/ /' "$target/finance/$stream"
commit_gitlink_fixture finance "$stream" 'Fixture with changed versioned stream schema'
expect_failure 'finance ancestor differs in stream schema' 'differ in versioned protocol files'
frontend_links > "$work/links.after"
cmp "$work/links.before" "$work/links.after" || {
    echo 'Contract tests changed frontend dependency links in the original checkout' >&2
    exit 1
}
echo 'Original frontend dependency links are unchanged'
