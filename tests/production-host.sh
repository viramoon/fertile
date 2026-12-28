#!/usr/bin/env bash
# Only disposable, isolated systemd guests. No host mounts, sockets, registry or Git credentials.
set -Eeuo pipefail
cd -- "$(dirname -- "$0")/.."
host=$1
mode=$2
case $host in
  debian) base=debian:12@sha256:b67460dbc208490b4a9bc304fbf64bdbba683ac535343686e2fe5639eeffd9e6 ;;
  ubuntu) base=ubuntu:24.04@sha256:541f4bc68ba6724c7bbf055e3f8e9fd1be134f690a5521a22e7904249ed82f09 ;;
  *) exit 2 ;;
esac
case $mode in
  source) network=bridge; cases=(source) ;;
  offline) network=none; cases=(fresh legacy research production); payload=$RUNNER_TEMP/output/candidate ;;
  observe)
    [[ $host == ubuntu && ${RUNNER_ENVIRONMENT:-} == github-hosted && $# == 4 ]]
    network=none; cases=(observe); payload=$3 ;;
  *) exit 2 ;;
esac
[[ $GITHUB_SHA =~ ^[a-f0-9]{40}$ ]]
image="fertile-$host-$mode"
docker build --build-arg base="$base" --build-arg mode="$mode" -t "$image" - < tests/production-host.Dockerfile
cleanup() {
  if [[ -n ${guest:-} ]]; then docker rm -f "$guest" >/dev/null; fi
}
trap cleanup EXIT
trap 'exit 130' INT TERM
wait_manager() {
  for _ in {1..45}; do
    if docker exec "$guest" systemctl is-active --quiet multi-user.target; then return; fi
    sleep 1
  done
  docker logs --tail=40 "$guest"
  return 1
}
for test in "${cases[@]}"; do
  guest=$(docker run --detach --pull=never --network="$network" --privileged --init=false \
    --cgroupns=private --tmpfs=/run:mode=0755 --tmpfs=/tmp:rw,exec,nosuid,nodev,mode=1777 \
    --tmpfs=/mnt/space-limit:rw,nosuid,nodev,mode=0755,size=16m \
    "$image" /usr/lib/systemd/systemd --unit=multi-user.target --log-target=console)
  wait_manager
  docker exec "$guest" touch /run/fertile-disposable-drill
  docker cp tests/production-guest.sh "$guest:/opt/drill/guest.sh"
  if [[ $test != observe ]]; then
    docker cp tests/roles-guest.sh "$guest:/opt/drill/roles-guest.sh"
    docker cp tests/host_setup_guest.py "$guest:/opt/drill/host_setup_guest.py"
    docker cp tests/production_research.py "$guest:/opt/drill/production_research.py"
    docker cp tests/historical_studies.py "$guest:/opt/drill/historical_studies.py"
    docker exec "$guest" chmod 0644 /opt/drill/production_research.py /opt/drill/historical_studies.py
  fi
  if [[ $mode != source ]]; then
    docker cp "$payload" "$guest:/opt/drill/candidate"
    if [[ $test == production ]]; then
      docker cp tests/production_access.py "$guest:/opt/drill/production_access.py"
    fi
    if [[ $test == fresh ]]; then
      for file in production-timer.sh production_timer.py research_test_remote.py; do
        docker cp "tests/$file" "$guest:/opt/drill/$file"
        docker exec "$guest" chmod 0644 "/opt/drill/$file"
      done
    fi
    if [[ $test == legacy ]]; then
      docker cp "$RUNNER_TEMP/drill/legacy.tar.zst" "$guest:/opt/drill/legacy.tar.zst"
      docker cp tests/upgrade-drill.py "$guest:/opt/drill/upgrade.py"
      docker cp tests/managed_hot_guest.py "$guest:/opt/drill/managed_hot_guest.py"
    fi
  else
    # Only the trusted bootstrap controller. It must fetch all application sources itself.
    python3 -I -B - <<'PY' | docker exec -i "$guest" tar -xf - -C /opt/drill
import sys,tarfile
sys.path.insert(0, "scripts")
from release_control import CONTROL
with tarfile.open(fileobj=sys.stdout.buffer, mode="w|") as tar:
    for file in ("install.sh",*CONTROL):
        tar.add(file)
PY
  fi
  if [[ $test == observe ]]; then
    reports=/srv/fertile-replay/logs/observation
    docker exec "$guest" bash /opt/drill/guest.sh "$test" "$GITHUB_SHA" "$reports"
    for file in samples.jsonl summary.json; do
      # Read as the service user. One extra byte makes oversized reports fail verification.
      docker exec --user fertile "$guest" test -f "$reports/$file"
      docker exec --user fertile "$guest" test ! -L "$reports/$file"
      limit=16777216
      if [[ $file == summary.json ]]; then limit=65536; fi
      docker exec --user fertile "$guest" cat "$reports/$file" \
        | head -c "$((limit + 1))" >"$4/$file"
    done
    cleanup
    guest=
    continue
  fi
  docker exec "$guest" bash /opt/drill/guest.sh "$test" "$GITHUB_SHA"
  docker restart --time 90 "$guest" >/dev/null
  wait_manager
  docker exec "$guest" touch /run/fertile-disposable-drill
  docker exec "$guest" bash /opt/drill/guest.sh reboot "$GITHUB_SHA" "$test"
  cleanup
  guest=
done
