#!/usr/bin/env bash
# Ubuntu 24.04 builder. No release token, broker secrets or host sockets.
set -Eeuo pipefail
umask 027
cd -- "$(dirname -- "$0")/.."
# shellcheck disable=SC1091
source /etc/os-release
[[ $ID == ubuntu && $VERSION_ID == 24.04 && $(uname -m) == x86_64 ]]
[[ -s /opt/fertile-abi/packages.txt && -x /opt/fertile-abi/bin/cc ]]
if (( EUID == 0 )); then
  uid=$(stat -c %u .)
  (( uid > 0 ))
  export DEBIAN_FRONTEND=noninteractive
  apt-get -o Acquire::Retries=5 -o APT::Update::Error-Mode=any update
  mapfile -t dependencies < <(bash scripts/bootstrap-box.sh --system-packages)
  (("${#dependencies[@]}" >= 25))
  apt-get -o Acquire::Retries=5 install -y --no-install-recommends \
    "${dependencies[@]}" openjdk-17-jdk-headless python3 zstd openssl patch time \
    tini procps iproute2 libatk-bridge2.0-0t64 libdrm2 libxshmfence1
  # Noble preallocates uid 1000. Only remap the disposable image's default user.
  if [[ $(id -u ubuntu 2>/dev/null || true) == "$uid" ]]; then
    usermod -l builder -m -d /build ubuntu
  else
    useradd -m -d /build -u "$uid" builder
  fi
  exec runuser -u builder -- bash scripts/validate-candidate.sh
fi

export CARGO_BUILD_JOBS=2 CARGO_INCREMENTAL=0 FERTILE_PORTABLE_POSTGRES=1
export HIGH_PRECISION=true FERTILE_ROOT="$HOME/candidate"
export RUNNER_TEMP="$HOME/tmp" EVIDENCE="$HOME/evidence"
mkdir "$RUNNER_TEMP" "$EVIDENCE"
commit=$(git rev-parse HEAD)
test "$commit" = "$GITHUB_SHA"
python3 -ISB tests/candidate_audit.py verify /audit
cat /audit/{upstream,security}.md
python3 -I -B scripts/approved_wheels.py verify --directory /native
python3 -B tests/release_delivery_test.py -v
python3 -I -B scripts/release-manifest.py check-drive-format .
bash scripts/check-submodules.sh
bash tests/build-legacy.sh --check-inputs
bash scripts/contract-diff.sh --check-pins
bash scripts/contract-diff.sh --check-integration-pins
# Compile portable PostgreSQL against the same ABI as the services.
PATH="/opt/fertile-abi/bin:$PATH" bash scripts/bootstrap-box.sh
# shellcheck source=/dev/null
source "$FERTILE_ROOT/env.sh"
rustup component add rustfmt
bash scripts/setup-supervisor.sh
# Ubuntu's chromium-browser package needs snapd. Use the browser revision
# selected by the committed frontend lock for all Playwright entry points.
(cd frontend && pnpm install --frozen-lockfile && pnpm exec playwright install --no-shell chromium)
CHROME_BIN=$(cd frontend && node -p 'require("playwright").chromium.executablePath()')
export CHROME_BIN
"$CHROME_BIN" --version
ln -s "$CHROME_BIN" "$FERTILE_ROOT/bin/chromium"
for directory in finance web finance/vendor/nautilus_trader; do
  (cd "$directory" && cargo fetch --locked --target x86_64-unknown-linux-gnu)
done
bash scripts/contract-diff.sh --check
bash tests/contract-drift.sh
bash tests/finance-f12.sh
"$FERTILE_ROOT/tools/supervisor/bin/python" -B tests/f12_gitlink_test.py
df -h .
# shellcheck source=/dev/null
source scripts/runtime-root.sh
common=$FERTILE_ROOT
compare="$HOME/comparison"
mkdir "$compare"
fertile_prepare_runtime_dirs "$compare"
printf 'source %q\nexport FERTILE_ROOT=%q\n' "$common/env.sh" "$compare" > "$compare/env.sh"
for mode in ci-pr release; do
  (
    if [[ $mode == ci-pr ]]; then
      export FERTILE_ROOT="$compare" FERTILE_PROFILE=cloudbox
      bash scripts/setup-supervisor.sh
    else
      export FERTILE_PROFILE=stable
    fi
    export FINANCE_BUILD_ROOT="$FERTILE_ROOT/cache/finance" BUILD_MODE="$mode"
    export FERTILE_UBUNTU_CANDIDATE=1
    export FINANCE_WHEEL_DIR="/native/nautilus-$mode" FINANCE_TOOLCHAIN_ENV=/dev/null
    export FINANCE_WHEEL_MANIFEST_SHA256
    FINANCE_WHEEL_MANIFEST_SHA256=$(python3 -I -B -c \
      'import json,sys; print(json.load(open("deploy/nautilus-wheel.json"))["wheels"][sys.argv[1]]["manifest_sha256"])' "$mode")
    /usr/bin/time -v bash scripts/build-release.sh --ref "$commit" | tee "$EVIDENCE/$mode.build"
    grep -qx 'BUILD_CACHE_HIT=approved' "$EVIDENCE/$mode.build"
    bash scripts/build-release.sh --stage-only --ref "$commit" | grep "Reusing verified release $commit"
    # Same commit, other profile must never reuse the active directory.
    check=ci-pr
    if [[ $mode == ci-pr ]]; then check=release; fi
    if FERTILE_PROFILE=cloudbox BUILD_MODE=$check bash scripts/build-release.sh --stage-only \
        --ref "$commit" > "$EVIDENCE/mismatch" 2>&1; then
      echo 'cross-profile reuse was allowed' >&2
      exit 1
    fi
    grep -F 'different BUILD_MODE' "$EVIDENCE/mismatch"
    [[ $(readlink -f "$FERTILE_ROOT/current") == "$FERTILE_ROOT/releases/$commit" ]]
    bash tests/release-business.sh
    if [[ $mode == release ]]; then
      release="$FERTILE_ROOT/releases/$commit"
      python3 -B tests/research_launcher_test.py
      python3 -I -B scripts/research.py --release "$release" demo
      python3 -B tests/research_acceptance.py --release "$release" --browser
      "$release/runtime/venv/bin/python" -I -B tests/production_release.py "$release"
      "$release/runtime/venv/bin/python" -I -B tests/node_acceptance.py
      python3 -I -B tests/research_service_acceptance.py --release "$release"
      export FINANCE_F3_TEST_PYTHON="$FERTILE_ROOT/current/runtime/venv/bin/python"
      export FINANCE_F8_TEST_PYTHON="$FINANCE_F3_TEST_PYTHON"
      (cd finance && cargo test --offline --locked --release -p finance-collector --test market_wal_projector -- --include-ignored)
      (cd finance && FINANCE_F3_TEST_WAL_BIN="$FERTILE_ROOT/current/bin/finance-market-wal" \
        cargo test --offline --locked --release -p finance-api --test market_read \
        python_projector_index_is_readable_over_http -- --include-ignored)
      (cd finance && cargo test --offline --locked --release -p finance-api --test factor_read \
        python_factor_publication_is_read_by_rust_contract -- --include-ignored)
    fi
    df -h .
  )
done

python3 -I -B finance/scripts/nautilus_acceptance.py compare \
  "$EVIDENCE/ci-pr.json" "$EVIDENCE/release.json" --output "$EVIDENCE/accepted.json"
python3 -I -B - "$EVIDENCE/accepted.json" <<'PY'
import json
import sys
with open("deploy/nautilus-wheel.json") as pin, open(sys.argv[1]) as comparison:
    if json.load(pin)["result_sha256"] != json.load(comparison)["result_sha256"]:
        raise SystemExit("independent Finance and integrated results differ")
PY
python3 -ISB tests/candidate_audit.py verify /audit
"$common/cache/finance/venv/bin/python" -I -B scripts/release_bundle.py \
    --root "$common" --wheel-dir /native/nautilus-release \
    --comparison "$EVIDENCE/accepted.json" --audit /audit --output /output/candidate
mkdir "$HOME/standalone"
tar --zstd -xf /output/candidate/nautilus-source.tar.zst -C "$HOME/standalone"
FINANCE_BUILD_ROOT="$HOME/library-validation" bash "$HOME/standalone/scripts/rebuild-nautilus.sh" --check
PATH="/opt/fertile-abi/bin:$PATH" bash tests/build-legacy.sh /native/nautilus-release \
    /drill/legacy.tar.zst /output/candidate/manifest.json
git diff --exit-code HEAD --ignore-submodules=none
df -h /output
