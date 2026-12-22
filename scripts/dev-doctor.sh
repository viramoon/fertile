#!/usr/bin/env bash
# 由 dev.sh 解析开发根。诊断不加载实例 env.sh，不更新子模块，不调用 sudo。
set -euo pipefail
scope=${1:?请通过 scripts/dev.sh doctor 运行}
env_file=${2:?请通过 scripts/dev.sh doctor 运行}
root=${FERTILE_ROOT:?请通过 scripts/dev.sh doctor 运行}
export GIT_NO_LAZY_FETCH=1 GIT_OPTIONAL_LOCKS=0
# shellcheck source=deploy/toolchain.env
source deploy/toolchain.env
errors=0
warnings=0
ok() { printf '[OK] %s\n' "$*"; }
warn() { printf '[WARN] %s\n' "$*"; warnings=$((warnings + 1)); }
missing() { printf '[FAIL] %s\n' "$*"; errors=$((errors + 1)); }

check_storage() {
  local dest=$1 parent=$1 free
  while [[ ! -e $parent ]]; do parent=$(dirname -- "$parent"); done
  if [[ ! -d $parent || ! -w $parent || ! -x $parent ]]; then
    missing "无法写入 $dest，请选择可写的安装目录"
  fi
  if free=$(df -Pk -- "$parent" | awk 'NR==2 {print int($4/1048576)}') && [[ $free =~ ^[0-9]+$ ]]; then
    if [[ $scope != frontend && $scope != colab && $scope != research-node && $free -lt 40 ]]; then
      warn "$dest 所在磁盘剩余 $free GiB，首次编译 Nautilus 建议预留 40 GiB"
    else
      ok "$dest 所在磁盘剩余 $free GiB"
    fi
  else
    warn "无法确定 $dest 的可用空间"
  fi
}

check_module() {
  local parent=$1 name=$2 path="$1/$2" pin head
  if [[ ! -e $path/.git ]] || ! head=$(git -C "$path" rev-parse HEAD 2>/dev/null); then
    missing "$path 尚未初始化，安装时将按需检出"
  elif ! pin=$(git -C "$parent" rev-parse ":$name" 2>/dev/null); then
    missing "无法读取 $path 的 gitlink"
  elif [[ $head != "$pin" ]]; then
    warn "$path 当前提交 $head 与总仓或上级锁定的 $pin 不同，安装会保留现有检出"
  else
    ok "$path $head"
  fi
}

check_packages() {
  local list pkg plan
  local absent=()
  if [[ $scope == all ]]; then
    if ! list=$(bash scripts/bootstrap-box.sh --system-packages); then
      missing "系统包解析失败，请检查 apt 索引和系统版本"
      return
    fi
  elif [[ -f finance/scripts/bootstrap-research.sh ]]; then
    if ! plan=$(bash finance/scripts/bootstrap-research.sh --dry-run); then
      missing "无法读取研究环境的软件包清单"
      return
    fi
    list=$(awk '/^System packages: / { for (i=3; i<=NF; i++) print $i }' <<< "$plan")
    [[ -n $list ]] || { missing "研究环境的软件包清单为空"; return; }
  else
    warn "finance 未检出，暂时无法列出研究编译依赖"
    return
  fi
  while IFS= read -r pkg; do
    if [[ $(dpkg-query -W -f='${Status}' "$pkg" 2>/dev/null) != 'install ok installed' ]]; then
      absent+=("$pkg")
    fi
  done <<< "$list"
  if (( ${#absent[@]} )); then
    missing "需要管理员通过 apt 补齐 ${absent[*]}"
    if (( EUID != 0 )) && ! command -v sudo >/dev/null; then
      missing "当前用户没有 sudo 命令，请联系管理员预装系统依赖"
    fi
  else
    ok '系统编译依赖'
  fi
}

# 仅检查所选安装根内的二进制，避免 PATH 中的版本管理器触发下载。
check_version() {
  local exe=$1 version=$2 output
  if [[ ! -x $exe ]]; then
    missing "缺少 ${exe##*/} $version"
  elif ! output=$("$exe" --version 2>/dev/null); then
    missing "${exe##*/} 无法运行，预期 $version"
  elif [[ " ${output%%$'\n'*} " != *" $version "* ]]; then
    missing "${exe##*/} 预期 $version，实际 ${output%%$'\n'*}"
  else
    ok "${exe##*/} $version"
  fi
}

printf '开发环境 %s  %s\n' "$scope" "$root"
if [[ $(uname -s) != Linux || $(uname -m) != x86_64 ]]; then
  missing '安装器仅支持 Linux x86_64'
elif [[ -f /etc/os-release ]]; then
  # shellcheck source=/dev/null
  source /etc/os-release
  case "${ID:-}-${VERSION_ID:-}" in
    ubuntu-24.04|debian-12) ok "$PRETTY_NAME" ;;
    *) warn "${PRETTY_NAME:-未知发行版} 未在项目支持列表中，推荐 Ubuntu 24.04 或 Debian 12" ;;
  esac
fi
host_tools=(git curl tar gzip sha256sum)
if [[ $scope == colab || $scope == research-node ]]; then host_tools+=(flock cmp); else host_tools+=(xz); fi
for tool in "${host_tools[@]}"; do
  command -v "$tool" >/dev/null || missing "宿主缺少 $tool"
done
check_storage "$root"

if [[ $scope == colab || $scope == research-node ]]; then
  source scripts/colab-tools.sh
  check_module . finance
  colab_source_ready || missing "finance 缺少研究入口或未锁定 Python $PYTHON_VERSION，请核对检出版本"
  check_version "$colab_uv" "$UV_VERSION"
  if [[ -L $colab_venv ]]; then
    missing "拒绝通过符号链接检查 $colab_venv"
  else
    check_version "$colab_venv/bin/python3" "$PYTHON_VERSION"
    if [[ $scope == research-node ]]; then
      if research_node_ready; then ok '隔离计算环境和交易日历'; else missing '缺少研究计算依赖或交易日历'; fi
    elif [[ -f $colab_venv/pyvenv.cfg ]] && colab_cli_ready; then
      ok "google-colab-cli $colab_version"
    else
      missing "需要可运行的 google-colab-cli $colab_version"
    fi
  fi
  if colab_rclone_ready; then
    ok "rclone $rclone_version 支持 Drive copyid"
  else
    missing "需要支持 Drive copyid 的 rclone $rclone_version"
  fi
  if [[ -f $env_file ]] && ! cmp -s "$env_file" <(colab_environment); then
    missing "$scope-env.sh 与当前安装目录或依赖版本不符"
  fi
elif [[ $scope != frontend ]]; then
  if [[ $FINANCE_BUILD_ROOT != "$root"/* ]]; then check_storage "$FINANCE_BUILD_ROOT"; fi
  if [[ -r /proc/meminfo ]]; then
    memory=$(awk '/^MemTotal:/ { printf "%.0f", $2 * 1024; exit }' /proc/meminfo)
    if [[ -r /sys/fs/cgroup/memory.max ]]; then
      read -r limit < /sys/fs/cgroup/memory.max
      if [[ $limit =~ ^[0-9]+$ && $limit -lt $memory ]]; then memory=$limit; fi
    fi
    if (( memory < 8 * 1024**3 )); then
      warn '首次编译 Nautilus 建议至少 8 GiB 内存'
    else
      ok "内存上限 $((memory / 1024**3)) GiB"
    fi
  fi
  check_module . finance
  if [[ -e finance/.git ]]; then
    check_module finance vendor/nautilus_trader
    if [[ -e finance/vendor/nautilus_trader/.git ]] &&
       [[ $(git -C finance/vendor/nautilus_trader rev-parse HEAD) != "$NAUTILUS_COMMIT" ]]; then
      missing "Nautilus 源码与 $NAUTILUS_TAG 的锁定提交不符"
    fi
  fi
  if [[ $scope == all ]]; then check_module . web; fi
  check_packages
  export RUSTUP_AUTO_INSTALL=0 RUSTUP_TOOLCHAIN="$RUST_VERSION"
  if [[ $env_file != "$root/env.sh" ]]; then
    tools=$FINANCE_RESEARCH_TOOLCHAIN_ROOT
    bin="$tools/bin"
    llvm="$FINANCE_BUILD_ROOT/tools/llvm-$LLVM_VERSION"
    uv="$tools/uv-$UV_VERSION/uv"
  else
    tools="$root/tools"
    bin="$root/bin"
    llvm="$tools/llvm-$LLVM_VERSION"
    uv="$bin/uv"
  fi
  export RUSTUP_HOME="$tools/rustup" CARGO_HOME="$tools/cargo"
  export LD_LIBRARY_PATH="$llvm/lib${LD_LIBRARY_PATH:+:$LD_LIBRARY_PATH}"
  check_version "$CARGO_HOME/bin/rustc" "$RUST_VERSION"
  check_version "$CARGO_HOME/bin/cargo" "$RUST_VERSION"
  check_version "$bin/python3" "$PYTHON_VERSION"
  check_version "$uv" "$UV_VERSION"
  check_version "$llvm/bin/clang" "$LLVM_VERSION"
  check_version "$llvm/bin/ld.lld" "$LLVM_VERSION"
  [[ -f $env_file ]] || missing "未找到工具链环境文件 $env_file"
  if [[ $scope == all ]]; then
    for tool in rustfmt cargo-clippy; do
      if ! "$CARGO_HOME/bin/$tool" --version >/dev/null 2>&1; then
        missing "缺少 Rust 开发工具 $tool"
      fi
    done
    check_version "$tools/postgresql-$POSTGRES_VERSION/bin/pg_ctl" "$POSTGRES_VERSION"
    [[ -x $tools/supervisor/bin/supervisord ]] || missing '缺少 Supervisor 控制端'
    for tool in java javac; do
      if ! version=$("$tool" -version 2>&1) || [[ ! $version =~ [[:space:]\"]([0-9]+) ]] ||
         (( BASH_REMATCH[1] < 17 )); then
        warn "契约检查需要 JDK 17 或以上版本，请检查 $tool"
      fi
    done
    for tool in patch unzip flock; do
      command -v "$tool" >/dev/null || warn "契约检查另需 $tool"
    done
  fi
  finance_python="$FINANCE_BUILD_ROOT/venv/bin/python"
  if [[ -x $finance_python ]] && "$finance_python" -IB - "${NAUTILUS_TAG#v}" 2>/dev/null <<'PY'
from importlib.metadata import version
import sys
version("scipy")
version("statsmodels")
sys.exit(version("nautilus-trader") != sys.argv[1])
PY
  then
    ok "Nautilus $NAUTILUS_TAG 和研究依赖"
  else
    missing "缺少 Nautilus $NAUTILUS_TAG 或研究依赖，请完成源码构建和 research 组安装"
  fi
fi

if [[ $scope == all || $scope == frontend ]]; then
  check_module . frontend
  check_version "$root/tools/node-$NODE_VERSION/bin/node" "v$NODE_VERSION"
  check_version "$root/bin/pnpm" "$PNPM_VERSION"
  if [[ -x frontend/node_modules/.bin/vite ]]; then ok '前端依赖'; else missing '尚未安装前端依赖'; fi
fi

case $scope in
  all) command=setup; activation=dev-env.sh ;;
  finance) command=setup-finance; activation=finance-env.sh ;;
  colab|research-node) command=setup-$scope; activation=$scope-env.sh ;;
  frontend) command=setup-frontend; activation=frontend-env.sh ;;
esac
if [[ $scope != colab && $scope != research-node && ! -f $root/$activation && -f $root/dev-env.sh ]]; then activation=dev-env.sh; fi
[[ -f $root/$activation ]] || missing "缺少 $activation"
if [[ $scope == all || $scope == finance ]]; then
  checks_scope=$scope
  if [[ $activation == dev-env.sh ]]; then checks_scope=all; fi
  for tool in ruff pyright; do
    [[ -x $root/tools/checks-$checks_scope/bin/$tool ]] || missing "开发环境缺少 $tool"
  done
fi
printf '诊断结果：%d 项未就绪，%d 项提醒。\n' "$errors" "$warnings"
if (( errors )); then
  printf '修复建议：检查上述提示后执行 bash scripts/dev.sh %s\n' "$command"
  exit 1
fi
printf '加载环境：source %q\n' "$root/$activation"
