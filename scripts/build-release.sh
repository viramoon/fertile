#!/usr/bin/env bash
# Build exactly the committed component revisions and publish the complete directory.
set -Eeuo pipefail
umask 027
trap 'echo "Build failed at ${BASH_SOURCE[0]}:$LINENO" >&2' ERR
script_dir=$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd)
repo=$(git -C "${FERTILE_SOURCE_DIR:-$script_dir/..}" rev-parse --show-toplevel)
ref=HEAD
stage_only=false
ref_set=false
usage() { echo 'usage: fertile build [--ref <commit>] [--stage-only]' >&2; exit 2; }
while (( $# )); do
  case $1 in
    --ref)
      [[ $ref_set == false && $# -ge 2 && -n $2 ]] || usage
      ref=$2; ref_set=true; shift 2 ;;
    --stage-only)
      [[ $stage_only == false ]] || usage
      stage_only=true; shift ;;
    *) usage ;;
  esac
done

# shellcheck source=/dev/null
source "$script_dir/runtime-root.sh"
root=$(fertile_root)
[[ $root == /* && $root != / ]] || { echo 'FERTILE_ROOT must be an absolute installation directory' >&2; exit 2; }
if [[ -f $root/env.sh ]]; then
  # shellcheck source=/dev/null
  source "$root/env.sh"
fi
export FERTILE_ROOT=$root
default_mode=ci-pr
[[ ${FERTILE_PROFILE:-} != stable ]] || default_mode=release
export BUILD_MODE=${BUILD_MODE-"$default_mode"} HIGH_PRECISION=${HIGH_PRECISION-true}
case "$BUILD_MODE" in release|ci-pr) ;; *) echo 'Expected BUILD_MODE=release or ci-pr' >&2; exit 2 ;; esac
[[ $HIGH_PRECISION == true ]] || { echo 'HIGH_PRECISION=true required' >&2; exit 2; }
[[ $default_mode != release || $BUILD_MODE == release ]] ||
  { echo 'Stable deployments require BUILD_MODE=release' >&2; exit 2; }
for option in RUSTFLAGS CARGO_ENCODED_RUSTFLAGS RUSTC_WRAPPER ${!CARGO_PROFILE_@}; do
  [[ -z ${!option:-} ]] || { echo "Unsupported compiler override $option" >&2; exit 2; }
done
mkdir -p "$root"/{run,releases,cache/build}
exec 9>"$root/run/control.lock"
flock -x 9
if [[ $stage_only == false ]]; then
  python3 -I -B -c 'import sys
from pathlib import Path
sys.path.insert(0, sys.argv[1])
from hot_upgrade import require_clear
try:
    require_clear(Path(sys.argv[2]))
except (OSError, ValueError, RuntimeError) as error:
    sys.exit(f"fertile: {error}")' "$script_dir" "$root"
fi
sha=$(git -C "$repo" rev-parse --verify --end-of-options "$ref^{commit}")
format=1
if git -C "$repo" cat-file -e "$sha:scripts/release_identity.py" 2>/dev/null; then
  format=2
elif [[ $BUILD_MODE != ci-pr || -v FINANCE_WHEEL_DIR || -v FINANCE_WHEEL_MANIFEST_SHA256 ]]; then
  echo 'Legacy release cannot prove an optimized build. Use a verified rollback target.' >&2
  exit 1
fi
release="$root/releases/$sha"
[[ ! -e $root/current || -L $root/current ]] || { echo 'current must be a symbolic link' >&2; exit 1; }
[[ ! -L $release ]] || { echo 'release cannot be a symbolic link' >&2; exit 1; }

gitlink() {
  local entry mode kind revision path
  entry=$(git -C "$1" ls-tree "$2" -- "$3")
  read -r mode kind revision path <<<"$entry"
  [[ $mode == 160000 && $kind == commit && $path == "$3" ]] || { echo "missing gitlink: $3" >&2; return 1; }
  printf '%s\n' "$revision"
}

components=(finance web frontend)
declare -A revisions
for component in "${components[@]}"; do
  revisions[$component]=$(gitlink "$repo" "$sha" "$component")
done
manifest_args=("$sha" "${revisions[finance]}" "${revisions[web]}" "${revisions[frontend]}")
scratch=$(mktemp -d "$root/cache/build/.work-XXXXXXXX")
stage=
switch=
cleanup() {
  rm -rf -- "$scratch"
  if [[ -n $stage ]]; then rm -rf -- "$stage"; fi
  if [[ -n $switch ]]; then rm -rf -- "$switch"; fi
}
trap cleanup EXIT
trap 'exit 130' INT
trap 'exit 143' TERM

checkout_at() {
  local target=$1 hint=$2 revision=$3 remote=$4
  local source=$remote
  # The caller's checkouts may be dirty, on another branch or uninitialized.
  # Read objects from them when available; only our own scratch repository is checked out.
  if [[ -e $hint/.git ]] && git -C "$hint" cat-file -e "$revision^{commit}" 2>/dev/null; then source=$hint; fi
  git init -q "$target"
  git -C "$target" fetch -q --no-tags --depth=1 "$source" "$revision"
  git -C "$target" checkout -q --detach "$revision"
  [[ $(git -C "$target" rev-parse HEAD) == "$revision" ]]
}

build_payload() {
  local output=$1 component url finance vendor vendor_sha vendor_cache vendor_tmp target example wheel optional binary version
  for component in "${components[@]}"; do
    url=$(git -C "$repo" config --blob "$sha:.gitmodules" --get "submodule.$component.url")
    checkout_at "$scratch/$component" "$repo/$component" "${revisions[$component]}" "$url"
  done
  finance="$scratch/finance"; vendor=vendor/nautilus_trader
  vendor_sha=$(gitlink "$finance" HEAD "$vendor")
  vendor_cache="$root/cache/build/nautilus/$vendor_sha"
  if [[ ! -d $vendor_cache ]]; then
    mkdir -p "$(dirname "$vendor_cache")"
    vendor_tmp="$scratch/nautilus"
    url=$(git -C "$finance" config --get --file .gitmodules "submodule.$vendor.url")
    checkout_at "$vendor_tmp" "$repo/finance/$vendor" "$vendor_sha" "$url"
    mv -T -- "$vendor_tmp" "$vendor_cache"
  fi
  [[ ! -L $vendor_cache && $(git -C "$vendor_cache" rev-parse HEAD) == "$vendor_sha" ]]
  rmdir "$finance/$vendor"
  ln -s -- "$vendor_cache" "$finance/$vendor"

  mkdir -p "$output"/{bin,static,web,finance,runtime,fertile}
  local -a application=(scripts deploy VERSION)
  if [[ $format == 2 ]]; then
    application+=(
      ':!scripts/README.md' ':!scripts/*static*' ':!scripts/requirements-colab*'
      ':!scripts/colab-tools.sh' ':!scripts/pyrightconfig.json' ':!scripts/ruff.toml'
      ':!scripts/dev*.sh' ':!scripts/data-guard.py' ':!scripts/contract-diff.sh'
      ':!scripts/fetch-openapi-generator.sh' ':!scripts/release-preview.py' ':!scripts/release.sh'
      ':!scripts/release_bundle.py' ':!scripts/release_wheels.py' ':!scripts/release_notices.py'
      ':!scripts/validate-candidate.sh' ':!scripts/approved_wheels.py'
      ':!scripts/verify_candidate.py' ':!scripts/rebuild-nautilus.sh' ':!scripts/release_approval.py'
      ':!scripts/candidate_*.py' ':!scripts/observe_candidate.sh'
      ':!deploy/*.md'
    )
  fi
  git -C "$repo" archive "$sha" "${application[@]}" | tar -x -C "$output/fertile"
  # --ref may select an older commit than the controller's checkout.
  version=$(<"$output/fertile/VERSION")
  if [[ ! $version =~ ^(0|[1-9][0-9]*)\.(0|[1-9][0-9]*)\.(0|[1-9][0-9]*)$ ]] ||
     ! printf '%s\n' "$version" | cmp -s - "$output/fertile/VERSION"; then
    echo 'Expected a single numeric major.minor.patch line in the selected VERSION' >&2
    return 1
  fi
  # shellcheck source=/dev/null
  source "$output/fertile/deploy/toolchain.env"
  [[ $vendor_sha == "$NAUTILUS_COMMIT" && $(node --version) == "v$NODE_VERSION" && $(pnpm --version) == "$PNPM_VERSION" ]]
  # The finance build checks its lock, upstream commit, wheel checksum and native extension.
  export FINANCE_BUILD_ROOT=${FINANCE_BUILD_ROOT:-$root/cache/finance}
  # The release builder already loaded the selected root's env.sh.
  if [[ ${FERTILE_UBUNTU_CANDIDATE:-0} == 1 ]]; then
    # The approved Finance wheel is an input, never a local cache entry.
    (
      cd "$finance"
      export PARALLEL_BUILD=false NAUTILUS_COMMIT
      local build_python="$FINANCE_BUILD_ROOT/venv/bin/python"
      wheel=$(python3 -IB "$script_dir/approved_wheels.py" consume --directory "${FINANCE_WHEEL_DIR:?}")
      UV_PROJECT_ENVIRONMENT="$FINANCE_BUILD_ROOT/venv" UV_CACHE_DIR="$FINANCE_BUILD_ROOT/uv-cache" \
        uv sync --locked --python "$PYTHON_VERSION" --group build --no-install-package nautilus-trader
      uv pip install --python "$build_python" --no-index --no-deps --reinstall "$wheel"
      "$build_python" -IB scripts/verify-source.py "$FINANCE_WHEEL_DIR/build.json"
      echo BUILD_CACHE_HIT=approved
    ) | tee "$scratch/finance-build.log"
  else
    FINANCE_TOOLCHAIN_ENV=${FINANCE_TOOLCHAIN_ENV:-/dev/null} \
      bash "$finance/scripts/build.sh" | tee "$scratch/finance-build.log"
  fi
  wheel=$("$FINANCE_BUILD_ROOT/venv/bin/python" "$script_dir/release-manifest.py" wheel "$vendor_sha")
  if [[ $format == 2 ]]; then
    cp -- "$(dirname "$wheel")/build.json" "$output/runtime/nautilus.json"
  fi
  # The release gets its own relocatable environment, populated from uv's content-addressed
  # cache, including the exact local wheel. No venv is shared between running releases.
  (
    export UV_PROJECT_ENVIRONMENT="$output/runtime/venv" UV_CACHE_DIR="$FINANCE_BUILD_ROOT/uv-cache"
    export UV_LINK_MODE=hardlink UV_VENV_RELOCATABLE=true
    cd "$finance"
    uv venv --relocatable --python "$PYTHON_VERSION" "$UV_PROJECT_ENVIRONMENT"
    research=()
    if [[ -f $output/fertile/scripts/node_worker.py ]]; then research=(--group research); fi
    uv sync --locked --no-default-groups "${research[@]}" --no-install-package nautilus-trader --python "$PYTHON_VERSION"
    uv pip install --python "$UV_PROJECT_ENVIRONMENT/bin/python" --no-index --no-deps "$wheel"
  )

  target=${CARGO_TARGET_DIR:-$root/cache/cargo-target}
  [[ $target == /* ]] || { echo 'CARGO_TARGET_DIR must be absolute' >&2; return 1; }
  for component in finance web; do
    (
      cd "$scratch/$component"
      if [[ $component == web ]]; then export FERTILE_BUILD_VERSION="$version"; fi
      # Rust panic locations can embed the builder's registry and output paths.
      # Restrict this policy to the service build, never the accepted Wheel.
      cargo_home=${CARGO_HOME:-$HOME/.cargo}
      if [[ $cargo_home != /* || $cargo_home == *$'\x1f'* || $target == *$'\x1f'* ]]; then
        echo 'Cannot remap the Cargo directories safely' >&2
        exit 1
      fi
      export CARGO_ENCODED_RUSTFLAGS="--remap-path-prefix=$cargo_home=cargo"$'\x1f'"--remap-path-prefix=$target=target"
      if [[ ${FERTILE_UBUNTU_CANDIDATE:-0} == 1 ]]; then
        export PATH="/opt/fertile-abi/bin:$PATH"
        export CARGO_TARGET_X86_64_UNKNOWN_LINUX_GNU_LINKER=/opt/fertile-abi/bin/cc
      fi
      CARGO_INCREMENTAL=0 SQLX_OFFLINE=true cargo build --release --locked --bins --target-dir "$target"
    )
  done
  for component in finance-api finance-ib finance-collector web; do install -m 0755 "$target/release/$component" "$output/bin/$component"; done
  # This target directory is shared across pinned component revisions. Stage
  # optional executables only when the current source actually declares them.
  for component in finance web; do
    (cd "$scratch/$component" && cargo metadata --locked --no-deps --format-version 1) > "$scratch/$component-targets.json"
    optional=$(python3 "$script_dir/release-manifest.py" optional-bins "$component" "$scratch/$component-targets.json")
    while IFS= read -r binary; do
      if [[ -n $binary ]]; then install -m 0755 "$target/release/$binary" "$output/bin/$binary"; fi
    done <<<"$optional"
  done
  (cd "$scratch/frontend" && pnpm install --frozen-lockfile && pnpm run build)
  cp -a "$scratch/frontend/dist/." "$output/static/"
  cp -a "$scratch/web/config" "$output/web/"
  local -a runtime_scripts=(scripts)
  if [[ $format == 2 ]]; then
    runtime_scripts=(
      'scripts/finance-*' scripts/backtest-sample.sh scripts/verify-source.py
      scripts/requirements-paper.txt scripts/nautilus_{replay,acceptance,wheel,inputs}.py
    )
  fi
  git -C "$finance" archive HEAD config python sql pyproject.toml toolchain.env "${runtime_scripts[@]}" |
    tar -x -C "$output/finance"
  example=examples/backtest/example_01_load_bars_from_custom_csv
  mkdir -p "$output/finance/$vendor"
  local -a identity=()
  if [[ $format == 2 ]]; then
    cp -a "$scratch/web/migrations" "$output/web/"
    # Use the selected Web revision. Never archive private operator files or
    # the rest of its development scripts. Historical releases may predate it.
    if git -C "$scratch/web" cat-file -e HEAD:scripts/research_library.py 2>/dev/null; then
      git -C "$scratch/web" archive HEAD scripts/research_library.py | tar -x -C "$output/web"
    fi
    git -C "$vendor_cache" archive "$vendor_sha" LICENSE pyproject.toml | tar -x -C "$output/finance/$vendor"
    # Ship only the two example entry points and nine generated bars.
    python3 -I -B - "$finance" "$output/finance" <<'PY'
from pathlib import Path
import sys
sys.path.insert(0, str(Path(sys.argv[1]) / "tests"))
from backtest_sample_fixture import prepare_sample_fixture
prepare_sample_fixture(Path(sys.argv[1]), Path(sys.argv[2]))
PY
    identity=("$scratch")
  else
    git -C "$vendor_cache" archive "$vendor_sha" pyproject.toml "$example" | tar -x -C "$output/finance/$vendor"
  fi
  python3 "$script_dir/release-manifest.py" create "$output" "${manifest_args[@]}" "$vendor_sha" "$wheel" "${identity[@]}"
}

if [[ -d $release ]]; then
  check=verify
  if [[ $format == 2 ]]; then check=reuse; fi
  python3 "$script_dir/release-manifest.py" "$check" "$release" "${manifest_args[@]}"
  echo "Reusing verified release $sha"
else
  stage=$(mktemp -d "$root/releases/.build-XXXXXXXX")
  build_payload "$stage"
  python3 "$script_dir/release-manifest.py" verify "$stage" "${manifest_args[@]}"
  mv -T -- "$stage" "$release"
  stage=
fi
if [[ $stage_only == true ]]; then
  echo "Staged $release"
  exit 0
fi
switch=$(mktemp -d "$root/.switch-XXXXXXXX")
ln -s -- "releases/$sha" "$switch/current"
mv -Tf -- "$switch/current" "$root/current"
echo "Activated $release"
