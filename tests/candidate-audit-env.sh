#!/usr/bin/env bash
# BASH_ENV for the single pinned Finance audit invocation. Nothing is exported
# to git, curl, cargo, uv or the scanner except the isolated tool paths.
set +ax
set -euo pipefail
unset BASH_ENV audit_read
audit_read=${GH_TOKEN:?missing GitHub read authorization}
unset GH_TOKEN GITHUB_TOKEN
[[ $0 == finance/scripts/nautilus-audit.sh && $# == 1 && $1 == "$RUNNER_TEMP/nautilus-audit" ]]
tools="$RUNNER_TEMP/audit-tools"
export PATH="$tools/bin:$tools/cargo/bin:$PATH"
export RUSTUP_HOME="$tools/rustup" RUSTUP_TOOLCHAIN
RUSTUP_TOOLCHAIN=$(<"$tools/rust-version")
export UV_PYTHON_INSTALL_DIR="$tools/python" UV_CACHE_DIR="$tools/uv-cache"
export UV_PYTHON_PREFERENCE=only-managed

python3() {
  if [[ -v audit_read ]]; then
    [[ $PWD == "$GITHUB_WORKSPACE/finance" && $# == 4 && $1 == -B &&
       $2 == scripts/nautilus_upstream.py && $3 == --output && $4 == "$RUNNER_TEMP/nautilus-audit" ]] ||
      { echo 'Unexpected Finance upstream invocation' >&2; return 1; }
    builtin printf '%s' "$audit_read" | command python3 -ISB "$GITHUB_WORKSPACE/tests/candidate_audit.py" query "$4"
    unset audit_read
  else
    command python3 "$@"
  fi
}
