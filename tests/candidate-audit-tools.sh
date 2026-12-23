#!/usr/bin/env bash
# Prepare only the audit clients on the disposable host, before the authenticated step.
set -euo pipefail
umask 077
[[ ! -v GH_TOKEN && ! -v GITHUB_TOKEN ]]
source deploy/toolchain.env
tools="${RUNNER_TEMP:?}/audit-tools"
mkdir "$tools" "$tools/bin"
export RUSTUP_HOME="$tools/rustup" CARGO_HOME="$tools/cargo"
export UV_PYTHON_INSTALL_DIR="$tools/python" UV_CACHE_DIR="$tools/uv-cache"
export UV_PYTHON_PREFERENCE=only-managed

download() {
  local digest
  digest=$(awk -v name="$1" '$2==name { print $1 }' deploy/bootstrap.sha256)
  [[ $digest =~ ^[a-f0-9]{64}$ ]]
  curl --proto '=https' --proto-redir '=https' -fsSL --retry 5 --retry-all-errors \
    --connect-timeout 20 --max-time 600 "$2" -o "$tools/$3"
  printf '%s  %s\n' "$digest" "$tools/$3" | sha256sum --check -
}

download "rustup/$RUSTUP_VERSION/rustup-init" \
  "https://static.rust-lang.org/rustup/archive/$RUSTUP_VERSION/x86_64-unknown-linux-gnu/rustup-init" rustup-init
chmod 700 "$tools/rustup-init"
"$tools/rustup-init" -y --no-modify-path --profile minimal --default-toolchain "$RUST_VERSION"
download "uv-$UV_VERSION.tar.gz" \
  "https://github.com/astral-sh/uv/releases/download/$UV_VERSION/uv-x86_64-unknown-linux-gnu.tar.gz" uv.tar.gz
tar -xzf "$tools/uv.tar.gz" --strip-components=1 -C "$tools/bin" uv-x86_64-unknown-linux-gnu/uv
"$tools/bin/uv" python install --no-config --no-bin "$PYTHON_VERSION"
python=$("$tools/bin/uv" python find --no-config --no-project --system "$PYTHON_VERSION")
ln -s "$python" "$tools/bin/python3"
printf '%s\n' "$RUST_VERSION" > "$tools/rust-version"
