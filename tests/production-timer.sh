#!/usr/bin/env bash
# Only the network-disabled, disposable fresh-install guest. No business credentials.
set -Eeuo pipefail
umask 077
cd /opt/drill
phase=$1
commit=$2
host_root=$3
[[ $EUID == 0 && -f /run/fertile-disposable-drill && $(cat /proc/1/comm) == systemd ]]
[[ $commit =~ ^[0-9a-f]{40}$ && ( $phase == prepare || $phase == resumed ) ]]
[[ $host_root == /var/lib/fertile || $host_root == /srv/fertile-replay ]]
[[ ! -e /sys/class/net/eth0 ]]
user=timer-drill
home="/home/$user"
tools="$home/bundle"
signals=/opt/drill/monitor/signals.json

if [[ $phase == prepare ]]; then
  # No research service or timer should be part of the main installation.
  [[ -z $(systemctl list-unit-files --no-legend 'fertile-research-*') ]]
  [[ ! -e $host_root/.config/systemd/user ]]
  useradd --user-group --create-home --home-dir "$home" --shell /usr/sbin/nologin "$user"
  chmod 0700 "$home"
  install -d -m 2750 -o root -g "$user" /opt/drill/monitor
  loginctl enable-linger "$user"
fi

uid=$(id -u "$user")
[[ $uid != 0 && $uid != "$(id -u fertile)" ]]
# Check the actual manager before any runuser call can open a session after reboot.
for _ in {1..60}; do
  if systemctl is-active --quiet "user@$uid.service" && [[ -S /run/user/$uid/bus ]]; then break; fi
  sleep 1
done
systemctl is-active --quiet "user@$uid.service"
[[ -S /run/user/$uid/bus && $(loginctl show-user "$user" -p Linger --value) == yes ]]
identity=$(systemctl show "user@$uid.service" -p InvocationID --value)
[[ $identity =~ ^[0-9a-f]{32}$ ]]
worker=(runuser -u "$user" -- env -i HOME="$home" USER="$user" PATH=/usr/bin:/bin LANG=C.UTF-8
  XDG_RUNTIME_DIR="/run/user/$uid" DBUS_SESSION_BUS_ADDRESS="unix:path=/run/user/$uid/bus")
"${worker[@]}" test ! -x "$host_root"
if [[ $phase == prepare ]]; then
  printf '%s\n' "$identity" > /opt/drill/manager-id
  # Install a separate copy of the already verified package with the same
  # trusted controller. Never expose the service user's tree to this account.
  install -m 0644 candidate/manifest.json /opt/drill/bundle.json
  controller=$(python3 -I -B -c 'import json; print(json.load(open("bundle.json"))["controller_sha256"])')
  asset=$(python3 -I -B -c 'import json; print(json.load(open("bundle.json"))["asset"])')
  [[ $controller =~ ^[0-9a-f]{64}$ && $asset =~ ^fertile-v[0-9.]+-linux-amd64.tar.zst$ ]]
  helper="/usr/local/lib/fertile/controllers/$controller/scripts/install_runtime.py"
  "${worker[@]}" mkdir -p "$tools/releases" "$tools/tools/production"
  "${worker[@]}" FERTILE_ROOT="$tools" python3 -I -B "$helper" offline /opt/drill/bundle.json \
    < "candidate/$asset"
else
  [[ $(cat /opt/drill/manager-id) != "$identity" ]]
fi

# Only this guest's root can change the short-lived synthetic signal. A
# protected turn before reboot must not bill or lease a candidate.
python3 -I -B - "$signals" "$phase" <<'PY'
import json, os, sys, time
from pathlib import Path
path = Path(sys.argv[1])
now = int(time.time())
incoming = path.with_suffix(".incoming")
with incoming.open("x") as out:
    json.dump(dict(schema="research-signals.v2", observed=now, valid_until=now + 600,
                   clock_error=0, user_active=False, protected=sys.argv[2] == "prepare",
                   fresh=True, authorized=True, backlog=0, decision_ms=0, feed_age_ms=0), out)
    os.fchmod(out.fileno(), 0o640)
incoming.replace(path)
PY

release="$tools/releases/$commit"
"${worker[@]}" "$release/runtime/venv/bin/python" -I -B /opt/drill/production_timer.py \
  "$phase" "$commit" "$signals"
if [[ $phase == resumed ]]; then loginctl disable-linger "$user"; fi
