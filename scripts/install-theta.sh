#!/usr/bin/env bash
# Prepare the official v3 bootstrap and a Java 21 runtime. Never log in here.
set -euo pipefail
umask 077
root=${FERTILE_ROOT:?}
[[ $root == /* && $root != / && $root == "$(realpath -e -- "$root")" && $EUID != 0 ]]
repo=$(cd -- "$(dirname -- "$0")/.." && pwd)
# shellcheck source=/dev/null
source "$repo/deploy/clients.sh"
cache=$root/cache/downloads/theta
bin=$root/tools/theta/$THETA_BOOTSTRAP_SHA256
mkdir -p "$cache" "$bin"
exec 9>"$cache/install.lock"
flock 9
stage=$(mktemp -d "$bin/.install.XXXXXXXX")
trap 'rm -rf -- "$stage"' EXIT
case ${1:-} in --offline|'') ;; *) exit 2 ;; esac
offline=${1:-}
asset() {
    local url=$1 sha=$2
    if [[ ! -f $cache/$sha ]]; then
        [[ -z $offline ]] || { echo "Missing cached Theta dependency" >&2; exit 1; }
        curl --fail --location --silent --show-error --retry 3 --connect-timeout 20 --max-time 900 \
             --proto '=https' --proto-redir '=https' "$url" -o "$stage/asset"
        printf '%s  %s\n' "$sha" "$stage/asset" | sha256sum --check --status
        mv -T -- "$stage/asset" "$cache/$sha"
    fi
    printf '%s  %s\n' "$sha" "$cache/$sha" | sha256sum --check --status
}
if [[ ! -e $bin/ThetaTerminalv3.jar ]]; then
    asset https://downloads.thetadata.us/ThetaTerminalv3.jar "$THETA_BOOTSTRAP_SHA256"
    cp -- "$cache/$THETA_BOOTSTRAP_SHA256" "$stage/terminal"
    mv -T -- "$stage/terminal" "$bin/ThetaTerminalv3.jar"
fi
printf '%s  %s\n' "$THETA_BOOTSTRAP_SHA256" "$bin/ThetaTerminalv3.jar" | sha256sum --check --status
if ! /usr/bin/java -version 2>&1 | grep -E 'version "(2[1-9]|[3-9][0-9])\.' >/dev/null; then
    if [[ ! -e $bin/jre ]]; then
        asset "$THETA_JRE_URL" "$THETA_JRE_SHA256"
        mkdir "$stage/jre"
        tar -xzf "$cache/$THETA_JRE_SHA256" --strip-components=1 --no-same-owner -C "$stage/jre"
        [[ -x $stage/jre/bin/java ]]
        mv -T -- "$stage/jre" "$bin/jre"
    fi
    java=$bin/jre/bin/java
else
    java=/usr/bin/java
fi
"$java" -version 2>&1 | grep -E 'version "(2[1-9]|[3-9][0-9])\.' >/dev/null
cc -Wall -Wextra -Werror -shared -fPIC -O2 "$repo/deploy/ibgateway/loopback.c" -ldl -o "$stage/loopback.so"
mv -T -- "$stage/loopback.so" "$bin/loopback.so"
ln -s -- "$java" "$stage/java"
mv -Tf -- "$stage/java" "$bin/java"
echo "Theta Terminal v3 ready"
