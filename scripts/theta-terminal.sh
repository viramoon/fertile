#!/usr/bin/env bash
set -euo pipefail
umask 077
root=${FERTILE_ROOT:?}
repo=$(cd -- "$(dirname -- "$0")/.." && pwd)
# shellcheck source=/dev/null
source "$repo/deploy/clients.sh"
cd -- "$root/tools/theta/$THETA_BOOTSTRAP_SHA256"
[[ $EUID != 0 && -s $root/secrets/thetadata/.env ]]
printf '%s  ThetaTerminalv3.jar\n' "$THETA_BOOTSTRAP_SHA256" | sha256sum --check --status
export FERTILE_THETA_LOCAL=1 LD_PRELOAD="$PWD/loopback.so"
exec ./java -Djava.net.preferIPv4Stack=true -jar ThetaTerminalv3.jar --dotenv-dir "$root/secrets/thetadata"
