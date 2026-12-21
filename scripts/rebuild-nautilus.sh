#!/usr/bin/env bash
# For nautilus-source.tar.zst, including modified library sources. No official build identity.
set -Eeuo pipefail
umask 027
(( EUID != 0 )) || { echo 'Rebuild as an unprivileged user' >&2; exit 2; }
case ${1:-} in
  --check) check=1 ;;
  "") check=0 ;;
  *) echo 'Usage: bash scripts/rebuild-nautilus.sh [--check]' >&2; exit 2 ;;
esac
cd -- "$(dirname -- "$0")/../finance"
# shellcheck source=/dev/null
source toolchain.env
: "${FINANCE_BUILD_ROOT:=$HOME/.local/share/finance-research/build}"
[[ $FINANCE_BUILD_ROOT == /* && $FINANCE_BUILD_ROOT != / ]]
[[ $(rustc --version) == "rustc $RUST_VERSION "* && $(uv --version | cut -d' ' -f2) == "$UV_VERSION" ]]
[[ $(python3 --version) == "Python $PYTHON_VERSION" && $(clang --version) == *"clang version $LLVM_VERSION"* ]]
mkdir -p "$FINANCE_BUILD_ROOT"
work=$(mktemp -d "$FINANCE_BUILD_ROOT/rebuild-XXXXXXXX")
vendor=vendor/nautilus_trader
mkdir -p "$work"/{vendor,wheel}
cp -a "$vendor" "$work/vendor/"
[[ ! -e $work/$vendor/.git ]] || { echo 'Use the separate source archive' >&2; exit 2; }
# native-build.sh archives an immutable local Git tree. Never claim it is the upstream commit.
git -C "$work/$vendor" init -q
git -C "$work/$vendor" add -f .
NAUTILUS_COMMIT=$(git -C "$work/$vendor" write-tree)
export NAUTILUS_COMMIT BUILD_MODE=release HIGH_PRECISION=true PARALLEL_BUILD=false
export CARGO_TARGET_DIR="$work/target" CARGO_BUILD_JOBS=${CARGO_BUILD_JOBS:-2} CARGO_INCREMENTAL=0
export UV_PROJECT_ENVIRONMENT="$work/venv"
unset RUSTUP_TOOLCHAIN
(cd "$work/$vendor" && cargo metadata --locked --no-deps --format-version 1 >/dev/null)
uv sync --locked --python "$PYTHON_VERSION" --group build --no-install-package nautilus-trader
export LD_LIBRARY_PATH
LD_LIBRARY_PATH="$(python3 -I -c 'import sysconfig; print(sysconfig.get_config_var("LIBDIR"))')${LD_LIBRARY_PATH:+:$LD_LIBRARY_PATH}"
script=$PWD/scripts/native-build.sh
cd "$work"
if (( check )); then
  git -C "$vendor" archive "$NAUTILUS_COMMIT" > /dev/null
  echo "Validated source tree $NAUTILUS_COMMIT in $work"
  exit 0
fi
bash "$script" "$work/source" "$work/wheel" "$work/venv/bin/python" "$work/trace"
sha256sum "$work/wheel/"*.whl
echo "Local replacement wheel is in $work/wheel. It carries no Fertile approval or signature."
