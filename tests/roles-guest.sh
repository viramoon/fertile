#!/usr/bin/env bash
# Invoked only in a disposable systemd guest with the network disabled.
set -Eeuo pipefail
trap 'echo "role smoke failed at line $LINENO" >&2' ERR
[[ $EUID == 0 && $(cat /proc/1/comm) == systemd && -f /run/fertile-disposable-drill ]]
cd /opt/drill
role=$1
root=$2
commit=$3
shift 3
[[ $role == production || $role == research ]]
if [[ $# != 0 ]]; then
  installer=(bash "$PWD/candidate/install.sh" "$role" --root "$root" "$@")
  "${installer[@]}" --dry-run
  test ! -e "$root"
  "${installer[@]}" >install.log
  if grep -q 'WEB_ADMIN_TOKEN=' install.log; then exit 1; fi
  grep -Fq "$role" install.log
  if [[ $role == research ]]; then
    printf 'preserve' >"$root/worker/state/sentinel"
    sha256sum "$root/worker/"{policy,profile}.json >check
    other=production
  else
    sha256sum "$root/config/runtime.env" "$root/secrets/web.env" >check
    other=research
  fi
  "${installer[@]}"
  sha256sum -c check
  if bash candidate/install.sh "$other" --dry-run --root "$root" 2>error; then exit 1; fi
  grep -q '另一角色' error
  if [[ $role == production ]] && fertile upgrade --help | grep -F -- '--maintenance' >/dev/null; then
    set -- --maintenance "$@"
  fi
  fertile upgrade "$@"
  fertile stop
  fertile start
  printf '%s\n' "$commit" >installed
fi
test "$(cat installed)" = "$commit"
fertile version | grep -F "$commit release"
for _ in {1..90}; do
  if fertile doctor >role.log 2>&1; then break; fi
  sleep 2
done
fertile doctor
if [[ $role == research ]]; then
  test "$(cat "$root/worker/state/sentinel")" = preserve
  systemctl is-enabled fertile-research.service
  systemctl is-active fertile-research.service
  test "$(systemctl show -p User --value fertile-research.service)" = fertile
  fertile status --json | grep -q waiting_drive
  test "$(stat -c %a "$root/worker")" = 700
  for path in secrets current/bin current/web current/static current/finance/python/fertile_finance/runtime/live_execution.py tools/production; do
    test ! -e "$root/$path"
  done
  for unit in postgres finance-api finance-collector finance-backtest-worker web host-setup; do
    test ! -e "/etc/systemd/system/fertile-$unit.service"
  done
  runuser -u fertile -- "$root/current/runtime/venv/bin/python" -IB - "$root" <<'PY'
import sys
sys.path.insert(0,sys.argv[1]+"/current/finance/python")
from scipy.stats import pearsonr
import statsmodels.api
from fertile_finance.domain import factor_analysis
from fertile_finance.runtime import strategy_backtest, history, macro
from fertile_finance.data_layer.option_history import exposure, analysis
from fertile_finance.data_layer.ingest_continuity import read
from fertile_finance.data_layer.ingest_index import Index
from fertile_finance.runtime.research import distributed, event_inputs, worker
PY
else
  systemctl is-active fertile-host-setup.service
  systemctl is-active fertile-finance-accounts.service
  test -f "$root/secrets/production.enabled"
  test ! -e "$root/secrets/accounts.json"
  test ! -e "$root/data/replay/private-subaccounts"
  test ! -e "$root/strategy-session/signals.enabled"
  test ! -e "$root/strategy-session/ib.enabled"
  curl -fsS --noproxy '*' http://127.0.0.1:8091/ | grep 'production' >/dev/null
  python3 -IB - "$root" <<'PY'
from http.client import HTTPConnection
from pathlib import Path
import json, sys, time
root = Path(sys.argv[1])
secret = (root / "secrets/web.env").read_text().strip().split("=", 1)[1]
for i in range(90):
    try:
        from contextlib import closing
        with closing(HTTPConnection("127.0.0.1", 8090, timeout=4)) as c:
            c.request("GET", "/api/v1/system/production", headers={"Authorization": "Bearer " + secret})
            r = c.getresponse()
            body = r.read()
            assert secret.encode() not in body and r.status == 200
            snapshot = json.loads(body)
            if snapshot["state"] == "current":
                assert snapshot["detail"]["symbols"] == 0
                c.request("GET", "/api/v1/accounts/subaccounts", headers={"Authorization": "Bearer " + secret})
                r = c.getresponse()
                body = r.read()
                assert secret.encode() not in body and r.status == 200
                accounts = json.loads(body)
                assert accounts["state"] == "unconfigured" and accounts["entities"] == []
                break
    except OSError:
        pass
    time.sleep(1)
else:
    raise AssertionError("no fresh production status")
PY
fi
echo "PASS $role install, configuration, isolation, restart and health"
