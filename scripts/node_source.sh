#!/usr/bin/env bash
# Invoked in an exact, disposable checkout by source_install.sh as the service user.
set -Eeuo pipefail
umask 077
(( EUID != 0 )) || exit 2
sha=$1
instance=${FERTILE_ROOT:?}
[[ $(git rev-parse HEAD) == "$sha" ]]
if [[ -e "$instance/releases/$sha" ]]; then exit 0; fi
git submodule update --init --recursive -- finance
[[ $(git -C finance rev-parse HEAD) == "$(git rev-parse HEAD:finance)" ]]
[[ $(git -C finance/vendor/nautilus_trader rev-parse HEAD) == "$(git -C finance rev-parse HEAD:vendor/nautilus_trader)" ]]
python3 -IB finance/scripts/sync-toolchain.py deploy/toolchain.env --check
source deploy/clients.sh
export FINANCE_RESEARCH_TOOLCHAIN_ROOT="$instance/tools/source/$sha"
export HIGH_PRECISION=true FERTILE_COMMIT="$sha" CARGO_BUILD_JOBS=2
bash finance/scripts/bootstrap-research.sh
# shellcheck source=/dev/null
source "$FINANCE_RESEARCH_TOOLCHAIN_ROOT/env.sh"
export FINANCE_TOOLCHAIN_ENV=/dev/null
stage=$(mktemp -d "$instance/releases/.node-source-XXXXXXXX")
trap 'rm -rf -- "$stage"' EXIT
runtime="$stage/release/runtime"
tools="$instance/tools/research/$sha"
mkdir -p "$runtime" "$stage/platform/bin" "$stage/platform/python/bin"
archive="rclone-v$RCLONE_VERSION-linux-amd64"
curl -q -fsSL --proto '=https' --proto-redir '=https' --retry 5 --retry-all-errors --max-time 600 \
  -o "$stage/rc.zip" "https://downloads.rclone.org/v$RCLONE_VERSION/$archive.zip"
printf '%s  %s\n' "$RCLONE_SHA256" "$stage/rc.zip" | sha256sum -c -
python3 -IB -m zipfile -e "$stage/rc.zip" "$stage"
printf '%s  %s\n' "$RCLONE_BINARY_SHA256" "$stage/$archive/rclone" | sha256sum -c -
install -m 0700 "$stage/$archive/rclone" "$stage/platform/bin/rclone"
install -m 0700 "$(command -v uv)" "$stage/platform/bin/uv"
install -m 0700 "$(command -v python3)" "$stage/platform/python/bin/python3.12"
lib=$(python3 -IB -c 'import sys; print(sys.base_prefix + "/lib")')
mkdir -p "$stage/platform/python/lib"
cp -L "$lib/libpython3.12.so.1.0" "$stage/platform/python/lib/"
cp -rL "$lib/python3.12" "$stage/platform/python/lib/"
if [[ ! -e $tools ]]; then cp -a "$stage/platform" "$stage/tools"; mv -T "$stage/tools" "$tools"; fi
[[ ! -L $tools && -d $tools ]]
(
  cd finance
  for mode in release ci-pr; do
    export BUILD_MODE=$mode FINANCE_BUILD_ROOT="$FINANCE_RESEARCH_TOOLCHAIN_ROOT/build-$mode"
    bash scripts/build.sh | tee "$stage/$mode.log"
    wheel=$(sed -n 's/^WHEEL_DIR=//p' "$stage/$mode.log")
    "$FINANCE_BUILD_ROOT/venv/bin/python" -IB scripts/nautilus_acceptance.py run \
      --manifest "$wheel/build.json" --output "$stage/$mode.json"
    if [[ $mode == release ]]; then
      cp "$wheel/build.json" "$runtime/nautilus.json"
      export UV_PROJECT_ENVIRONMENT="$runtime/venv"
      uv venv --relocatable --python "$tools/python/bin/python3.12" "$runtime/venv"
      uv sync --frozen --no-default-groups --group research --no-install-package nautilus-trader \
        --python "$tools/python/bin/python3.12"
      uv pip install --python "$runtime/venv/bin/python" --no-index --no-deps "$wheel/"*.whl
      uv pip check --python "$runtime/venv/bin/python"
      unset UV_PROJECT_ENVIRONMENT
    fi
  done
  python3 -IB scripts/nautilus_acceptance.py compare "$stage/ci-pr.json" "$stage/release.json" \
    --output "$runtime/source-acceptance.json"
)
python3 -IB scripts/node_runtime.py source "$stage" "$PWD" "$sha"
