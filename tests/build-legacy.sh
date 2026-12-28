#!/usr/bin/env bash
# Private, throw-away upgrade input. Never upload the fixture or use it as a release.
set -Eeuo pipefail
umask 027
cd -- "$(dirname -- "$0")/.."
repo=$PWD
sha=953f5032a37ac2c108bd0d21737a8b66312855e4
[[ $(git rev-parse 'v1.0.0^{commit}') == "$sha" ]]
base=$(mktemp -d)
trap 'rm -rf -- "$base"' EXIT
old=$(git rev-parse "$sha:finance")
mkdir "$base/inputs"
git -C finance archive "$old" toolchain.env uv.lock pyproject.toml scripts/build.sh | tar -x -C "$base/inputs"
cmp "$base/inputs/toolchain.env" finance/toolchain.env
python3 -I -B tests/legacy_runtime.py "$base/inputs" finance
[[ $(git -C finance rev-parse "$old:vendor/nautilus_trader") == "$(git -C finance rev-parse HEAD:vendor/nautilus_trader)" ]]
if [[ $# == 1 && $1 == --check-inputs ]]; then
  echo 'Verified v1.0.0 build inputs and locked dependencies'
  exit 0
fi
wheel=$1
output=$2
manifest=$3
[[ $wheel == /* && $output == /* && ! -e $output && $manifest == /* && -f $manifest ]]
(cd "$wheel"; sha256sum --check SHA256SUMS)
# shellcheck source=/dev/null
source "$FERTILE_ROOT/env.sh"
git clone --quiet --no-hardlinks --no-checkout "$repo" "$base/source"
git -C "$base/source" checkout --quiet --detach "$sha"
cd "$base/source"
for child in finance web frontend; do
  revision=$(git rev-parse "HEAD:$child")
  git -C "$repo/$child" cat-file -e "$revision^{commit}"
  rmdir "$child"
  ln -s "$repo/$child" "$child"
done
[[ $(git rev-parse HEAD:finance) == "$old" ]]
export BUILD_MODE=release HIGH_PRECISION=true FERTILE_PROFILE=cloudbox
export FERTILE_ROOT="$base/rehearsal" FINANCE_BUILD_ROOT="$base/finance"
# shellcheck source=/dev/null
source "$base/inputs/toolchain.env"
[[ $(cat "$wheel/source-commit") == "$NAUTILUS_COMMIT" ]]
[[ $(git -C finance rev-parse "$old:vendor/nautilus_trader") == "$NAUTILUS_COMMIT" ]]
key=$(
  cd "$base/inputs"
  {
    printf '%s\n' "$NAUTILUS_COMMIT" "$BUILD_MODE" "$HIGH_PRECISION" "$(uname -m)"
    rustc -Vv
    clang --version
    python3 -c 'import sysconfig; print(sysconfig.get_config_var("SOABI"))'
    sha256sum toolchain.env uv.lock scripts/build.sh
  } | sha256sum | cut -d ' ' -f 1
)
cached="$FINANCE_BUILD_ROOT/wheels/$key"
mkdir -p "$cached"
cp "$wheel"/{*.whl,SHA256SUMS,source-commit} "$cached/"
bash scripts/build-release.sh --stage-only --ref "$sha" | tee "$base/build.log"
grep -qx BUILD_CACHE_HIT=true "$base/build.log"
legacy="$FERTILE_ROOT/releases/$sha"
# The tag includes a real market sample. Replace only this test input before transport.
python3 -I -B - "$repo/finance" "$legacy/finance" <<'PY'
from pathlib import Path
import sys
sys.path.insert(0, str(Path(sys.argv[1]) / "tests"))
from backtest_sample_fixture import prepare_sample_fixture
prepare_sample_fixture(Path(sys.argv[1]), Path(sys.argv[2]))
PY
revisions=("$sha" "$old" "$(git rev-parse HEAD:web)" "$(git rev-parse HEAD:frontend)")
python3 -B scripts/release-manifest.py create "$legacy" "${revisions[@]}" "$NAUTILUS_COMMIT" "$cached"/*.whl
python3 -B scripts/release-manifest.py verify "$legacy" "${revisions[@]}"
# The guest receives only the list of wheels used by the old frozen runtime.
python3 -I -B "$repo/tests/legacy_runtime.py" "$base/inputs" finance "$legacy" "$manifest" \
  > "$base/legacy-wheels.json"
tar --zstd -cf "$output" -C "$legacy" bin static web finance fertile manifest.json -C "$base" legacy-wheels.json
sha256sum "$output"
