#!/usr/bin/env bash
# Called as the dedicated account, with an empty environment except for the selected root.
set -Eeuo pipefail
umask 027
(( EUID != 0 )) || exit 2
instance=${FERTILE_ROOT:?}
work=$1
ref=$2
[[ $ref =~ ^v(0|[1-9][0-9]*)\.(0|[1-9][0-9]*)\.(0|[1-9][0-9]*)$ || $ref =~ ^[0-9a-f]{40}$ ]] || exit 2
export GIT_TERMINAL_PROMPT=0 GIT_ALLOW_PROTOCOL=https GIT_CONFIG_NOSYSTEM=1 GIT_CONFIG_GLOBAL=/dev/null
checkout=$(mktemp -d "$work/.checkout-XXXXXXXX")
trap 'rm -rf -- "$checkout"' EXIT
git -C "$checkout" init --quiet
git -C "$checkout" remote add origin https://github.com/viramoon/fertile.git
if [[ $ref == v* ]]; then
  git -C "$checkout" fetch --no-tags --depth=1 origin "refs/tags/$ref:refs/tags/$ref"
  sha=$(git -C "$checkout" rev-parse --verify "refs/tags/$ref^{commit}")
else
  git -C "$checkout" fetch --no-tags --depth=1 origin "$ref"
  sha=$ref
fi
git -C "$checkout" checkout --quiet --detach "$sha"
cd "$checkout"
[[ $(git rev-parse HEAD) == "$sha" ]]
if [[ $ref == v* && v$(cat VERSION) != "$ref" ]]; then echo 'Tag differs from VERSION' >&2; exit 1; fi
if [[ ! -f scripts/release_identity.py ]]; then
  echo '此历史 tag 缺少可验证的构建清单。已有 v1.0.0 实例请使用迁移流程。' >&2
  exit 1
fi
for name in finance web frontend; do
  [[ $(git config -f .gitmodules --get "submodule.$name.url") == "https://github.com/viramoon/$name.git" ]]
done
if [[ ${3:-} == research ]]; then
  bash scripts/node_source.sh "$sha"
  printf '%s\n' "$sha" >"$work/result"
  exit 0
fi
# Execute only the trusted controller to compare the clean remote checkout.
# A service-account build must never select root's new Python entry point.
python3 -I -B - "$(dirname "$(readlink -f "$0")")" "$4" <<'PYTHON'
from pathlib import Path
import sys
sys.path.insert(0, sys.argv[1])
from release_control import require_source_controller
require_source_controller(Path.cwd(), sys.argv[2])
PYTHON
git submodule update --init --recursive
bash scripts/check-submodules.sh
unset GIT_ALLOW_PROTOCOL
[[ $(git -C finance/vendor/nautilus_trader rev-parse HEAD) == "$(git -C finance rev-parse HEAD:vendor/nautilus_trader)" ]]
target="$instance/releases/$sha"
if [[ -e $target || -L $target ]]; then
  echo "复核已存在的源码制品 $sha"
  printf '%s\n' "$sha" >"$work/result"
  exit 0
fi
# An upgrade with the same tools may use the content-addressed Wheel cache.
# Different tools get a separate environment so earlier releases remain runnable.
tools=$(sha256sum deploy/{toolchain.env,bootstrap.sha256,supervisor-requirements.txt} \
  scripts/{bootstrap-box,setup-supervisor}.sh | sha256sum | cut -d' ' -f1)
export FERTILE_ROOT="$instance/tools/source/$tools" FERTILE_PROFILE=stable
export BUILD_MODE=release HIGH_PRECISION=true FERTILE_COMMIT=$sha
export CARGO_BUILD_JOBS=2
bash scripts/bootstrap-box.sh
# shellcheck source=/dev/null
source "$FERTILE_ROOT/env.sh"
bash scripts/setup-supervisor.sh
bash scripts/build-release.sh --stage-only --ref "$sha"
release="$FERTILE_ROOT/releases/$sha"
export FINANCE_TOOLCHAIN_ENV=/dev/null
out="$FERTILE_ROOT/checks/$sha"
mkdir -p "$out"
(
  cd finance
  "$release/runtime/venv/bin/python" -I -B scripts/nautilus_acceptance.py run \
    --manifest "$release/runtime/nautilus.json" --output "$out/release.json"
  export BUILD_MODE=ci-pr FINANCE_BUILD_ROOT="$FERTILE_ROOT/cache/ci-pr"
  bash scripts/build.sh | tee "$out/ci-pr.log"
  wheel=$(sed -n 's/^WHEEL_DIR=//p' "$out/ci-pr.log")
  "$FINANCE_BUILD_ROOT/venv/bin/python" -I -B scripts/nautilus_acceptance.py run \
    --manifest "$wheel/build.json" --output "$out/ci-pr.json"
  python3 -I -B scripts/nautilus_acceptance.py compare "$out/ci-pr.json" "$out/release.json" \
    --output "$out/accepted.json"
)
printf 'source %q\nexport FERTILE_ROOT=%q\n' "$FERTILE_ROOT/env.sh" "$instance" >"$release/runtime/env.sh"
ln -sfnT -- "$FERTILE_ROOT/tools/supervisor" "$release/runtime/supervisor"
cp "$out/accepted.json" "$release/runtime/source-acceptance.json"
mv -T -- "$release" "$target"
printf '%s\n' "$sha" >"$work/result"
