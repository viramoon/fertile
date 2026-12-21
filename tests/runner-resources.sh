#!/usr/bin/env bash
# Disposable GitHub-hosted runners only. Log both sides of space reclamation.
set -eu
[[ $GITHUB_ACTIONS == true && $RUNNER_ENVIRONMENT == github-hosted && $1 =~ ^[0-9]+$ ]]
df -h "$RUNNER_TEMP"
sudo rm -rf /usr/local/lib/android /usr/share/dotnet /opt/ghc /usr/local/.ghcup \
  /usr/share/swift /usr/local/share/boost /opt/hostedtoolcache/CodeQL
df -h "$RUNNER_TEMP"
free -m
(( $(nproc) >= 2 && $(awk '/^MemTotal:/ {print $2}' /proc/meminfo) >= 14000000 ))
(( $(df -Pm "$RUNNER_TEMP" | awk 'END {print $4}') >= $1 ))
