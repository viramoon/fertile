#!/usr/bin/env bash
# Prepare release notes from committed inputs. Tagging is a separate post-merge action.
set -euo pipefail
if [[ $# != 1 || ! $1 =~ ^--(dry-run|write|check)$ ]]; then
  echo 'Usage: scripts/release.sh --dry-run | --write | --check' >&2
  exit 2
fi
cd -- "$(dirname -- "${BASH_SOURCE[0]}")/.."
if [[ $1 != --dry-run ]]; then
  scripts/check-submodules.sh
  scripts/contract-diff.sh --check-pins
fi
exec python3 scripts/release-preview.py "$1"
