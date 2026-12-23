#!/usr/bin/env bash
# 仅由 dev.sh 和 dev-doctor.sh 在 colab 或 research-node 范围内加载，调用方已读取 deploy/toolchain.env。
: "${scope:?通过 dev.sh 或 dev-doctor.sh 选择环境}"
colab_base="$FERTILE_ROOT/tools/$scope"
colab_uv="$colab_base/uv-$UV_VERSION/uv"
if [[ $scope == research-node ]]; then
  colab_lock=finance/uv.lock
  colab_version=
  colab_digest=$(sha256sum "$colab_lock" 2>/dev/null || printf missing)
else
  colab_lock=scripts/requirements-colab.txt
  colab_version=$(sed -n 's/^google-colab-cli==//p' scripts/requirements-colab.in)
  colab_digest=$(sha256sum "$colab_lock")
fi
colab_venv="$colab_base/cli-$PYTHON_VERSION-${colab_digest:0:12}"
rclone_version=1.76.0
colab_rclone="$colab_base/rclone-$rclone_version/rclone"

colab_environment() {
  printf 'export FERTILE_ROOT=%q\n' "$FERTILE_ROOT"
  printf "export PATH=%q:\"\$PATH\"\n" "$colab_venv/bin:${colab_rclone%/*}"
}

colab_source_ready() {
  [[ -f finance/python/fertile_finance/research_runner.py &&
     -f finance/.python-version && $(<finance/.python-version) == "$PYTHON_VERSION" ]]
}

# 即便只调用 version，官方 CLI 也会创建日志。使用临时 HOME，隔离已有账户和会话。
colab_cli_ready() (
  [[ -x $colab_venv/bin/colab && -x $colab_venv/bin/python3 ]] || return 1
  local scratch version
  scratch=$(mktemp -d) || return 1
  trap 'rm -rf -- "$scratch"' EXIT
  version=$(env -i HOME="$scratch" PATH=/usr/bin:/bin LC_ALL=C.UTF-8 PYTHONDONTWRITEBYTECODE=1 \
    "$colab_venv/bin/colab" version 2>/dev/null) || return 1
  [[ $version == "Version: $colab_version" ]] || return 1
  # version 只导入部分包，隔离模式下再核对所有已锁定的 CLI 依赖。
  "$colab_venv/bin/python3" -IB - "$colab_lock" <<'PY'
from importlib.metadata import PackageNotFoundError, version
from pathlib import Path
import sys

for line in Path(sys.argv[1]).read_text().splitlines():
    if not line or not line[0].isalnum():
        continue
    name, expected = line.split()[0].split("==")
    try:
        actual = version(name)
    except PackageNotFoundError:
        actual = "未安装"
    if actual != expected:
        raise SystemExit(f"{name} 预期 {expected}，实际 {actual}")
PY
)

colab_rclone_ready() {
  local version help
  local cmd=(env -i HOME=/dev/null PATH=/usr/bin:/bin "$colab_rclone" --config /dev/null)
  [[ -x $colab_rclone ]] || return 1
  version=$("${cmd[@]}" version 2>/dev/null) || return 1
  [[ ${version%%$'\n'*} == "rclone v$rclone_version" ]] || return 1
  help=$("${cmd[@]}" backend help drive 2>/dev/null) || return 1
  grep -Fxq '### copyid' <<< "$help"
}

colab_download() {
  local url=$1 archive=$2 expected=$3
  curl -q --fail --location --retry 4 --retry-all-errors --connect-timeout 20 --max-time 600 \
    --silent --show-error "$url" -o "$archive"
  printf '%s  %s\n' "$expected" "$archive" | sha256sum --check --status - ||
    { echo "下载文件校验失败：$url" >&2; return 1; }
}

research_node_ready() {
  [[ -f $colab_venv/pyvenv.cfg && -x $colab_venv/bin/python3 && -f finance/uv.lock ]] || return 1
  "$colab_venv/bin/python3" -IB - <<'PYTHON'
from importlib.metadata import distributions
from pathlib import Path
import tomllib
import exchange_calendars as calendars

packages = {p["name"]: p["version"] for p in tomllib.loads(Path("finance/uv.lock").read_text())["package"]}
for package in distributions():
    if packages.get(package.name.lower().replace("_", "-")) != package.version:
        raise SystemExit(1)
calendars.get_calendar("XNYS")
PYTHON
}

install_research_tools() (
  [[ $(uname -s) == Linux && $(uname -m) == x86_64 ]] ||
    { echo '研究工具安装仅支持 Linux x86_64' >&2; exit 2; }
  if ! colab_source_ready; then
    echo "请核对 finance 的 research_runner.py 和 Python $PYTHON_VERSION，保留当前检出。" >&2
    echo '若需对齐总仓，请先保存本地修改，再执行 git submodule update --init --checkout -- finance' >&2
    exit 1
  fi
  umask 077
  unset PYTHONHOME PYTHONPATH VIRTUAL_ENV CONDA_PREFIX
  export UV_PYTHON_INSTALL_DIR="$colab_base/python" UV_CACHE_DIR="$FERTILE_ROOT/cache/$scope"
  export UV_PYTHON_PREFERENCE=only-managed
  mkdir -p -- "$colab_base" "$UV_CACHE_DIR"
  exec 8>"$colab_base/install.lock"
  flock -x 8
  local stage python_path archive
  stage=$(mktemp -d "$colab_base/.setup.XXXXXX")
  trap 'rm -rf -- "$stage"' EXIT

  if [[ ! -x $colab_uv || "$("$colab_uv" --version) " != "uv $UV_VERSION "* ]]; then
    colab_download "https://github.com/astral-sh/uv/releases/download/$UV_VERSION/uv-x86_64-unknown-linux-gnu.tar.gz" \
      "$stage/uv.tar.gz" aa9fca823c03289fb6e3460b3dc864f3ea895cafaf9b99247701a67b17d1b018
    tar -xzf "$stage/uv.tar.gz" -C "$stage" --strip-components=1 uv-x86_64-unknown-linux-gnu/uv
    mkdir -p "${colab_uv%/*}"
    mv -fT "$stage/uv" "$colab_uv"
  fi
  [[ "$("$colab_uv" --version) " == "uv $UV_VERSION "* ]] ||
    { echo "需要 uv $UV_VERSION" >&2; exit 1; }
  "$colab_uv" python install --no-config --no-bin "$PYTHON_VERSION"
  python_path=$("$colab_uv" python find --no-config --no-project --system "$PYTHON_VERSION")
  [[ $("$python_path" --version) == "Python $PYTHON_VERSION" ]] ||
    { echo "需要 Python $PYTHON_VERSION" >&2; exit 1; }

  if ! colab_rclone_ready; then
    archive="rclone-v$rclone_version-linux-amd64"
    colab_download "https://downloads.rclone.org/v$rclone_version/$archive.zip" \
      "$stage/rclone.zip" b00f00b3266c3764413afe599d3ec316f6f43b3e0ea8a0bc1d186d2133e46df7
    "$python_path" -IB -m zipfile -e "$stage/rclone.zip" "$stage"
    chmod 700 "$stage/$archive/rclone"
    mkdir -p "${colab_rclone%/*}"
    mv -fT "$stage/$archive/rclone" "$colab_rclone"
    colab_rclone_ready || { echo 'rclone 版本或 Drive copyid 支持不符' >&2; exit 1; }
  fi
  # 只允许在本安装器创建的隔离环境中执行会移除多余包的 pip sync。
  [[ ! -L $colab_venv ]] || { echo "拒绝通过符号链接同步 $colab_venv" >&2; exit 1; }
  local fresh=false
  if [[ ! -x $colab_venv/bin/python3 ]]; then
    "$colab_uv" venv --no-config --quiet --python "$python_path" "$colab_venv"
    fresh=true
  fi
  [[ -f $colab_venv/pyvenv.cfg && $colab_venv/bin/python3 -ef $python_path ]] ||
    { echo "隔离虚拟环境与托管解释器不匹配，请检查 $colab_venv" >&2; exit 1; }
  if [[ $scope == research-node ]]; then
    # 使用锁定的交易日历传递闭包，不拉取嵌套源码或编译交易引擎。
    (cd finance && "$colab_uv" export --frozen --no-dev --no-emit-project \
      --prune nautilus-trader --prune apsw --no-header --no-annotate) > "$stage/node.txt"
    "$colab_uv" pip sync --no-config --quiet --python "$colab_venv/bin/python3" \
      --only-binary :all: --require-hashes --strict "$stage/node.txt"
    research_node_ready
    colab_environment > "$stage/research-node-env.sh"
    mv -fT "$stage/research-node-env.sh" "$FERTILE_ROOT/research-node-env.sh"
    exit 0
  fi
  local repair=()
  if ! $fresh && ! colab_cli_ready; then
    # 缺失的入口脚本等损坏不一定能靠版本解析发现。
    repair=(--reinstall)
  fi
  "$colab_uv" pip sync --no-config --quiet --python "$colab_venv/bin/python3" \
    --only-binary :all: --require-hashes --strict "${repair[@]}" "$colab_lock"
  colab_cli_ready || { echo "无法运行 google-colab-cli $colab_version" >&2; exit 1; }

  colab_environment > "$stage/colab-env.sh"
  mv -fT "$stage/colab-env.sh" "$FERTILE_ROOT/colab-env.sh"
)
