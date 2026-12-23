#!/usr/bin/env bash
# Only locked tools, an isolated HOME and synthetic inputs. Never authorize Drive.
set -euo pipefail
cd -- "$(dirname -- "${BASH_SOURCE[0]}")/.."
scratch=$(mktemp -d)
trap 'rm -rf -- "$scratch"' EXIT
export HOME="$scratch/home" FERTILE_ROOT="$scratch/node"
mkdir "$HOME"
bash scripts/dev.sh setup-research-node
UV_OFFLINE=1 bash scripts/dev.sh setup-research-node
bash scripts/dev.sh doctor research-node
[[ ! -e $HOME/.config/colab-cli && ! -e $HOME/.config/rclone ]]
[[ ! -e $FERTILE_ROOT/env.sh && ! -e $FERTILE_ROOT/data && ! -e $FERTILE_ROOT/tools/colab ]]
# shellcheck source=/dev/null
source "$FERTILE_ROOT/research-node-env.sh"
for command in python3 rclone; do
  [[ $(command -v "$command") == "$FERTILE_ROOT/tools/research-node/"* ]]
done
python3 -I -B - <<'PY'
from importlib.util import find_spec
from exchange_calendars import get_calendar

assert not any(find_spec(p) for p in ("nautilus_trader", "google_colab_cli", "apsw"))
assert get_calendar("XNYS").is_session("2025-03-03")
PY
python3 -I -B scripts/research.py demo
python3 -I -B scripts/research_service.py --help
study_home="$HOME/study-worker"
python3 -I -B scripts/research_service.py init --mode research --home "$study_home" --offline-host
python3 -I -B scripts/research_service.py status --home "$study_home" | python3 -I -B -c '
import json, sys
status = json.load(sys.stdin)
assert status["role"] == "worker" and not status["enabled"]
'
[[ ! -e $study_home/rclone.conf && ! -e $HOME/.config/systemd/user ]]
