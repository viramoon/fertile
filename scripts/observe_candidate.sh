#!/usr/bin/env bash
# Run on an ephemeral self-hosted VM dedicated to a single validation job.
set -Eeuo pipefail
umask 077
cd -- "$(dirname -- "$0")/.."
[[ $# == 2 && $1 == /* && $2 == /* && ! -e $2 && ! -L $2 ]]
[[ ${RUNNER_ENVIRONMENT:-} == self-hosted && $(uname -sm) == "Linux x86_64" ]]
export GITHUB_SHA=${CANDIDATE_SHA:-${GITHUB_SHA:?}}
[[ $GITHUB_SHA =~ ^[0-9a-f]{40}$ && $GITHUB_SHA == "$(git rev-parse HEAD)" ]]
[[ $GITHUB_RUN_ID =~ ^[1-9][0-9]*$ && $GITHUB_RUN_ATTEMPT =~ ^[1-9][0-9]*$ ]]
started=$(date -u +%FT%TZ)
candidate_digest() {
  python3 -IB - "$1" <<'PY'
import os
from pathlib import Path
import sys
sys.path.insert(0, "scripts")
from release_control import verify_release
from release_identity import digest, require
from verify_candidate import files

folder = Path(sys.argv[1])
version = "v" + Path("VERSION").read_text().strip()
metadata = verify_release(folder, files(folder, version), version, os.environ["GITHUB_SHA"])
source = metadata["release"]["build_source"]
require(source["github_run_id"] == os.environ["GITHUB_RUN_ID"]
        and source["github_run_attempt"] == os.environ["GITHUB_RUN_ATTEMPT"],
        "candidate from another run or attempt")
print(digest(folder / "SHA256SUMS"))
PY
}
before=$(candidate_digest "$1")
mkdir -m 700 -- "$2"
# No checkout, runner file, credential or environment is mounted into the guest.
bash tests/production-host.sh ubuntu observe "$1" "$2"
after=$(candidate_digest "$1")
[[ $before == "$after" ]]
python3 -IB - "$1" "$2" "$started" <<'PY'
from datetime import datetime, UTC
import json
from pathlib import Path
import sys
sys.path.insert(0, "scripts")
from release_observe import verify_observation

result = verify_observation(json.loads((Path(sys.argv[1]) / "manifest.json").read_bytes()),
                            Path(sys.argv[2]), started_at=sys.argv[3],
                            completed_at=datetime.now(UTC).isoformat())
print("Verified", result["samples"], "samples over", result["seconds"], "seconds on", result["platform"])
PY
