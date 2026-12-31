#!/usr/bin/env bash
# Run only in a clean, disposable local build instance. No manual dispatch conditions.
set -Eeuo pipefail
umask 077
cd -- "$(dirname -- "$0")/.."
: "${FERTILE_ROOT:?}" "${FINANCE_WHEEL_DIR:?}" "${BUILD_MODE:?}" "${EVIDENCE:?}"
[[ "$FERTILE_ROOT" = /* && "$FERTILE_ROOT" != / && ! -e "$FERTILE_ROOT/config/runtime.env" ]]
# shellcheck source=/dev/null
source "$FERTILE_ROOT/env.sh"
release="$FERTILE_ROOT/current"
control="$FERTILE_ROOT/tools/supervisor/bin/python"
python="$release/runtime/venv/bin/python"
export FERTILE_COMMIT
FERTILE_COMMIT=$(git rev-parse HEAD)
export PYTHONDONTWRITEBYTECODE=1 OPENBLAS_NUM_THREADS=1 OMP_NUM_THREADS=1
test -x "$control"
test -x "$python"
cmp "$release/runtime/nautilus.json" "$FINANCE_WHEEL_DIR/build.json"
"$python" -I -B finance/scripts/nautilus_acceptance.py run \
    --manifest "$release/runtime/nautilus.json" --output "$EVIDENCE/$BUILD_MODE.json"
"$control" -B tests/web-database.py --check-migrations
"$control" -B tests/t3a_contract_test.py
python3 -B tests/t3c_contract_test.py
CARGO_NET_OFFLINE=true python3 -B tests/t3b_integration.py --release "$release"
CARGO_NET_OFFLINE=true python3 -B tests/t3c_integration.py --release "$release"
FERTILE_OPTION_TEST_RELEASE="$release" "$control" -B tests/option_history_test.py \
    Options.test_packaged_worker_preflights_recovers_and_stops
"$control" -B tests/container_hot_upgrade_test.py --require-native \
    --finance-api "$release/bin/finance-api" --finance-config "$release/finance/config"
FERTILE_T7_TEST_RELEASE="$release" python3 -EB tests/t7_backtest_acceptance_test.py -v
sdk="$FERTILE_ROOT/tools/paper"
uv venv --python "$python" "$sdk"
uv pip install --python "$sdk/bin/python" -r "$release/finance/scripts/requirements-paper.txt"
"$sdk/bin/python" -B tests/paper_trial_bridge.py --release "$release"
"$python" -I -B tests/host_strategy_bridge.py "$release" "$sdk/bin/python"
node tests/ibkr-onboarding-browser.mjs
if [[ -f "$release/finance/python/fertile_finance/runtime/account_execution.py" ]]; then
    "$python" -I -B tests/host_account_bridge.py "$release" "$sdk/bin/python"
fi

mkdir -p "$FERTILE_ROOT"/{config,secrets,run}
python3 -B tests/replay_fixture.py "$FERTILE_ROOT/run"
python3 -I -B - <<'PY'
from contextlib import ExitStack
from pathlib import Path
import os
import secrets
import socket

root = Path(os.environ["FERTILE_ROOT"])
with ExitStack() as stack, (root/"config/runtime.env").open("x") as out:
    out.write(f"FERTILE_MARKET_SOURCE=replay\nFINANCE_COLLECTOR_CONFIG={root}/run/replay-nine.yaml\n")
    for key in ("FINANCE_API_PORT","FINANCE_COLLECTOR_PORT","WEB_PORT"):
        port = stack.enter_context(socket.socket())
        port.bind(("127.0.0.1",0))
        out.write(f"{key}={port.getsockname()[1]}\n")
with (root/"secrets/web.env").open("x") as out:
    out.write("WEB_ADMIN_TOKEN="+secrets.token_hex(32)+"\n")
PY
trap 'scripts/fertile down' EXIT
# Measure a fresh database and a real readiness response, not just the supervisor fork.
python3 -I -B - "$BUILD_MODE" <<'PY'
from pathlib import Path
import subprocess
import sys
import time

sys.path.insert(0, str(Path("tests/chaos").resolve()))
from services import drill, healthy

core = ("postgres", "finance-api", "finance-collector", "finance-backtest-worker", "web")
started = time.monotonic()
subprocess.run([drill.CLI, "up"], check=True, timeout=240)
drill.wait_status(started + 240, lambda row: all(healthy(row["services"][name]) for name in core))
drill.report("first startup", mode=sys.argv[1], elapsed_seconds=round(time.monotonic() - started, 3))
PY
export FINANCE_BUILD_ROOT="$release/runtime" FERTILE_DATA_ROOT="$FERTILE_ROOT/data/replay"
(cd "$release/finance" && bash scripts/backtest-sample.sh)
export FERTILE_RESEARCH_ROOT="$FERTILE_ROOT/data/research"
PYTHONPATH="$release/finance/python" "$python" -B tests/research-fixture.py
scripts/fertile status --json
WEB_DATABASE_TEST_BIN="$release/bin/web" WEB_DATABASE_TEST_CONFIG="$release/web/config" \
    "$control" -B tests/web-database.py
tests/e2e-smoke.sh local --replay-nine --expect-release "$release" \
    --research-instrument FIXTURE.XNYS --research-kind fixture
node tests/production-browser.mjs
"$python" -B tests/replay_fixture.py --verify-catalog "$FERTILE_DATA_ROOT"
python3 -B tests/chaos/services.py services
python3 -B tests/chaos/services.py postgres
scripts/fertile stop finance-collector
"$python" -B tests/replay_fixture.py --verify-stopped "$FERTILE_DATA_ROOT"
scripts/fertile down
trap - EXIT
echo "PASS $BUILD_MODE business, native, database, browser, recovery"
