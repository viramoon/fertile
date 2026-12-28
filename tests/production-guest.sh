#!/usr/bin/env bash
# Run only in the disposable systemd guest. Never supply real data or credentials.
set -Eeuo pipefail
umask 077
cd /opt/drill
case=$1
commit=$2
[[ $EUID == 0 && $(cat /proc/1/comm) == systemd && $commit =~ ^[0-9a-f]{40}$ ]]
export PATH=/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin
[[ -f /run/fertile-disposable-drill ]]
# shellcheck disable=SC1091
source /etc/os-release
root=/var/lib/fertile
if [[ $ID == ubuntu ]]; then root=/srv/fertile-replay; fi
if [[ $case == observe ]]; then
  # Reject the wrong guest or export path before installing and starting the clock.
  [[ $ID == ubuntu && $VERSION_ID == 24.04 && $(uname -m) == x86_64 ]]
  [[ $3 == "$root/logs/observation" ]]
fi
research() {
  runuser -u fertile -- "$root/current/runtime/venv/bin/python" -I -B \
    /opt/drill/production_research.py "$root" "$commit" "$1"
}
migrate_controller() {
  if ! bash "$candidate/install.sh" --help | grep -F -- '--migrate-controller' >/dev/null; then return; fi
  local pid current
  pid=$(systemctl show -p MainPID --value fertile-finance-collector.service)
  current=$(readlink -f "$root/current")
  [[ $pid -gt 1 && -n $current ]]
  sha256sum /usr/local/bin/fertile >controller.check
  bash "$candidate/install.sh" production --migrate-controller --dry-run
  sha256sum -c controller.check
  bash "$candidate/install.sh" production --migrate-controller
  test "$(stat -c %u:%a /usr/local/bin/fertile-recover)" = 0:755
  /usr/local/bin/fertile-recover
  test "$pid" = "$(systemctl show -p MainPID --value fertile-finance-collector.service)"
  test "$current" = "$(readlink -f "$root/current")"
  fertile doctor
  echo 'PASS controller bootstrap migration and recovery launcher preserved collection'
}
if [[ $case == reboot && ( $3 == production || $3 == research ) ]]; then
  bash roles-guest.sh "$3" "$root" "$commit"
  if [[ $3 == production ]]; then python3 -IB production_access.py "$root" reboot; fi
  exit 0
fi
if [[ $case == reboot ]]; then
  [[ -f /opt/drill/installed && $(cat /opt/drill/installed) == "$commit" ]]
  systemctl is-enabled fertile.target
  until (( SECONDS > 720 )); do
    if fertile doctor > /opt/drill/reboot.log 2>&1; then
      fertile version | grep -F "$commit release"
      research verify
      if [[ $3 == fresh ]]; then bash production-timer.sh resumed "$commit" "$root"; fi
      echo "PASS actual systemd boot"
      exit 0
    fi
    sleep 2
  done
  cat /opt/drill/reboot.log
  exit 1
fi
[[ ! -e /usr/local/lib/fertile/state && ! -e /var/lib/fertile && ! -e $root ]]
if [[ $case == source ]]; then
  ! command -v python3 >/dev/null || { echo "dirty host, found python3" >&2; exit 1; }
  bash ./install.sh --help | grep -F -- '--from-source'
  bash ./install.sh --dry-run --root "$root" | grep -F '系统缺少 python3'
  [[ ! -e $root && ! -e /usr/bin/python3 ]]
  bash ./install.sh --from-source --commit "$commit" --root "$root"
  research seed
  bash ./install.sh --dry-run --root "$root" | grep -F '仅检查本机'
  bash ./install.sh --from-source --commit "$commit" --root "$root"
  research verify
else
  for executable in rustc cargo node pnpm git; do
    if command -v "$executable"; then echo "dirty host, found $executable" >&2; exit 1; fi
  done
  candidate=$PWD/candidate
  rclone --config /dev/null backend help drive | grep -F '### copyid'
  bash "$candidate/install.sh" --help | grep -F -- '--from-source'
  sha256sum candidate/manifest.json
  (cd candidate; sha256sum --check SHA256SUMS)
  version=$(python3 -I -c 'import json; print("v"+json.load(open("candidate/manifest.json"))["release"]["fertile_version"])')
  openssl genpkey -algorithm Ed25519 -out /root/drill-private.pem
  openssl pkey -in /root/drill-private.pem -pubout -out /root/drill.pub
  openssl pkeyutl -sign -rawin -inkey /root/drill-private.pem \
    -in candidate/SHA256SUMS -out candidate/SHA256SUMS.sig
  rm /root/drill-private.pem
  args=(--candidate-dir "$candidate" --trust-key /root/drill.pub --version "$version" --commit "$commit")
  if [[ $case == production || $case == research ]]; then
    bash roles-guest.sh "$case" "$root" "$commit" "${args[@]}"
    if [[ $case == production ]]; then python3 -IB production_access.py "$root" fresh "${args[@]}"; fi
    exit 0
  fi
  installer=(bash "$candidate/install.sh" --root "$root" "${args[@]}")
  "${installer[@]}" --dry-run
  test ! -e "$root"
  if [[ $case == observe ]]; then
    "${installer[@]}"
    fertile version | grep -F "$commit release"
    fertile doctor
    exec runuser -u fertile -- python3 -IB "$root/current/fertile/scripts/release_observe.py" \
      --root "$root" --seconds 14400 --interval 60 --stress --output "$3"
  fi
  if [[ $case == fresh ]]; then
    bash "$candidate/install.sh" --dry-run --root "$root"
    test ! -e "$root"
    # Real disk capacity and a live loopback listener, before the first write.
    if bash "$candidate/install.sh" --dry-run --root /mnt/space-limit/fertile 2>error; then exit 1; fi
    grep -Fq '磁盘不足' error
    test ! -e /mnt/space-limit/fertile
    python3 -I -B - "$candidate/install.sh" "$root" <<'PY'
import socket
import subprocess
import sys
with socket.socket() as busy:
    busy.bind(("127.0.0.1", 8090))
    busy.listen()
    attempt = subprocess.run(["bash", sys.argv[1], "--dry-run", "--root", sys.argv[2]],
                             capture_output=True, text=True)
    if attempt.returncode != 1 or "请先释放端口 127.0.0.1:8090" not in attempt.stderr:
        raise RuntimeError(attempt.stderr or "port collision not detected")
PY
    test ! -e "$root"
    echo 'PASS capacity and occupied port rejected without installation'
    # Failed transfer and invalid signature must not initialize the runtime.
    mv candidate/manifest.json manifest.save
    if "${installer[@]}" 2>error; then exit 1; fi
    grep -Fq manifest.json error
    mv manifest.save candidate/manifest.json
    mv candidate/SHA256SUMS.sig signature.save
    printf invalid >candidate/SHA256SUMS.sig
    if "${installer[@]}" 2>error; then exit 1; fi
    grep -Fq pkeyutl error
    mv signature.save candidate/SHA256SUMS.sig
    test ! -e "$root"
    mkdir -p "$root/cache"
    printf preserve > "$root/cache/sentinel"
    "${installer[@]}"
    migrate_controller
    research seed
    test "$(cat "$root"/cache.held-*/sentinel)" == preserve
    test "$(stat -c %U "$root/cache")" == fertile
    runuser -u fertile -- touch "$root/secrets/drill-sentinel"
    sha256sum "$root/config/runtime.env" >check
    "${installer[@]}"
    sha256sum -c check
    test -f "$root/secrets/drill-sentinel"
    research verify
    python3 -I -B host_setup_guest.py "$root" "${installer[@]}" --setup
    pid=$(systemctl show -p MainPID --value fertile-web.service)
    if fertile upgrade --help | grep -F -- '--maintenance' >/dev/null; then args+=(--maintenance); fi
    fertile upgrade --dry-run "${args[@]}"
    for lock in /usr/local/lib/fertile/state/operation.lock "$root/run/control.lock"; do
      (
        exec 7<"$lock"
        flock -xn 7
        if fertile upgrade "${args[@]}" 2>error; then exit 1; fi
        grep -Fq '已有安装、构建、升级或恢复操作' error
      )
      test "$pid" = "$(systemctl show -p MainPID --value fertile-web.service)"
    done
    echo 'PASS active service unchanged across dry run and both lock conflicts'
    # Corrupt a transport copy only. The running processes must survive.
    printf bad >>candidate/manifest.json
    if fertile upgrade "${args[@]}" 2>error; then exit 1; fi
    grep -Fq '摘要错误' error
    test "$pid" = "$(systemctl show -p MainPID --value fertile-web.service)"
    truncate -s -3 candidate/manifest.json
    (cd candidate; sha256sum --check SHA256SUMS)
    fertile restart
    runuser -u fertile -- python3 -I -B "$root/current/fertile/scripts/release_observe.py" \
      --root "$root" --seconds 4 --interval 2 --output "$root/logs/observation"
  else
    [[ $case == legacy ]]
    python3 -I -B upgrade.py "$root" "$commit" "$version"
  fi
fi
fertile version | grep -F "$commit release"
fertile status --json > /opt/drill/status.json
fertile logs web >/dev/null
fertile doctor
research verify
fertile stop
fertile start
systemctl is-enabled fertile.target
for service in postgres finance-api finance-collector finance-backtest-worker web; do
  test "$(systemctl show --property User --value "fertile-$service.service")" = fertile
done
if runuser -u fertile -- /usr/local/bin/fertile stop 2>error; then exit 1; fi
grep -Fq sudo error
fertile doctor
research verify
if [[ $case == fresh ]]; then bash production-timer.sh prepare "$commit" "$root"; fi
printf '%s\n' "$commit" >/opt/drill/installed
echo "PASS $ID $VERSION_ID $case $root"
