#!/usr/bin/env bash
# 开发机安装、构建与检查。安装不切换发布，也不启动服务。
set -Eeuo pipefail
repo=$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")/.." && pwd -P)
cd "$repo"
# shellcheck source=scripts/runtime-root.sh
source scripts/runtime-root.sh

usage() {
  cat <<'HELP'
用法：./scripts/dev.sh <命令>
  doctor [all|finance|frontend|colab|research-node]  只读检查所选环境
  setup                           安装全栈开发依赖
  setup-finance                   安装回测和研究依赖
  setup-research-node             安装独立计算节点的 Python、交易日历和 rclone，不连接远端
  setup-colab                     只安装 Colab 研究控制端，不登录 Google
  setup-frontend                  安装前端依赖
  build [--ref SHA] [--stage-only] 按总仓提交构建，默认切换 current
  test | check-all                依次运行以下五组检查，汇总失败状态
  check-frontend | check-web | check-finance
  check-scripts | check-contracts
HELP
}
fail() { printf 'dev: %s\n' "$*" >&2; exit 1; }

outside_checkout() {
  local path
  [[ $1 == /* ]] || fail "$2 必须是绝对路径"
  path=$(realpath -m -- "$1")
  [[ $path != / && $path != "$repo" && $path != "$repo/"* && $repo != "$path/"* ]] ||
    fail "$2 必须指向源码工作树之外的独立目录"
}

# 只检查当前工作树，保留开发分支和未提交的文件。
check_checkout() {
  local module=$1 prefix commit
  if ! prefix=$(git -C "$module" rev-parse --show-prefix) || [[ -n $prefix ]]; then
    fail "请先初始化 $module 子模块"
  fi
  commit=$(git -C "$module" rev-parse --verify HEAD)
  printf '%s HEAD %s\n' "$module" "$commit"
  cd "$module"
}

case ${1:-} in
  ""|-h|--help) usage; exit 0 ;;
  test|check-all|check-frontend|check-web|check-finance|check-scripts|check-contracts)
    [[ $# == 1 ]] || { usage >&2; exit 2; }
    status=0
    case $1 in
      test|check-all)
        for check in check-frontend check-web check-finance check-scripts check-contracts; do
          bash scripts/dev.sh "$check" || status=1
        done ;;
      check-frontend)
        check_checkout frontend
        pnpm typecheck
        pnpm lint
        pnpm test
        pnpm build ;;
      check-web)
        check_checkout web
        cargo fmt --all -- --check
        export SQLX_OFFLINE=true
        cargo clippy --workspace --locked --all-targets -- -D warnings
        cargo test --workspace --locked --test finance_client_wire --test quality_publish
        cargo test --workspace --locked --doc ;;
      check-finance)
        check_checkout finance
        test_root=$(mktemp -d)
        trap 'rm -rf -- "$test_root"' EXIT
        mkdir "$test_root/data" "$test_root/research"
        export FERTILE_DATA_ROOT="$test_root/data" FERTILE_RESEARCH_ROOT="$test_root/research"
        FINANCE_STRATEGY_BIN=${FINANCE_STRATEGY_BIN:-$(realpath -m "${CARGO_TARGET_DIR:-target}/debug/finance-strategy")}
        export FINANCE_STRATEGY_BIN
        python_executable=${FERTILE_FINANCE_CHECK_PYTHON:-python}
        cargo build --workspace --locked || status=1
        cargo test --workspace --locked || status=1
        cargo clippy --workspace --locked --all-targets -- -D warnings || status=1
        PYTHONPATH=python "$python_executable" -B -m unittest discover -s tests -v || status=1
        if [[ -f scripts/check_python_static.py ]]; then
          ruff check --no-cache || status=1
          "$python_executable" -B scripts/check_python_static.py format || status=1
          "$python_executable" -B scripts/check_python_static.py types --pythonpath "$(command -v "$python_executable")" || status=1
        else
          echo 'Finance 检出尚无独立静态检查基线，直接检查全部文件。'
          ruff check --no-cache --config ../scripts/ruff.toml python tests scripts || status=1
          ruff format --no-cache --config ../scripts/ruff.toml --check python tests scripts || status=1
          PYTHONPATH=python pyright --pythonpath "$(command -v "$python_executable")" --pythonversion 3.12 python tests scripts || status=1
        fi ;;
      check-scripts)
        python -B scripts/check_python_static.py ;;
      check-contracts)
        bash scripts/contract-diff.sh || status=1
        bash tests/contract-drift.sh || status=1 ;;
    esac
    exit "$status" ;;
  doctor)
    scope=${2-all}
    [[ $# -le 2 && $scope =~ ^(all|finance|frontend|colab|research-node)$ ]] || { usage >&2; exit 2; } ;;
  setup|setup-finance|setup-frontend|setup-colab|setup-research-node)
    [[ $# == 1 ]] || { usage >&2; exit 2; }
    scope=${1#setup-}
    if [[ $scope == setup ]]; then scope=all; fi ;;
  build) scope=all ;;
  *) usage >&2; exit 2 ;;
esac

# 显式实例沿用既有解析顺序。普通开发机不会误用云盒子的默认实例。
if [[ -z ${FERTILE_ROOT:-} && -z ${FERTILE_BOX_HOME:-} && -z ${FERTILE_PROFILE:-} ]]; then
  FERTILE_ROOT="$HOME/fertile-dev"
fi
[[ -n ${FERTILE_ROOT:-} || ${FERTILE_BOX_HOME:-} != / ]] || fail "FERTILE_BOX_HOME 不能为 /"
root=$(fertile_root)
[[ $root == /* && $root != *[!a-zA-Z0-9_./-]* ]] || fail "FERTILE_ROOT 须为无空格的绝对路径"
root=$(realpath -m -- "$root")
[[ $root != / && $root != *[!a-zA-Z0-9_./-]* ]] || fail "FERTILE_ROOT 解析后不能为 / 或含空格"
outside_checkout "$root" FERTILE_ROOT
export FERTILE_ROOT="$root"

if [[ $1 == build ]]; then
  shift
  [[ -f $root/env.sh ]] || fail "未找到 $root/env.sh，请先执行 bash scripts/dev.sh setup 或指定已有的 FERTILE_ROOT"
  exec scripts/fertile build "$@"
fi

export FINANCE_BUILD_ROOT="${FINANCE_BUILD_ROOT:-$root/cache/finance}"
export FINANCE_RESEARCH_TOOLCHAIN_ROOT="${FINANCE_RESEARCH_TOOLCHAIN_ROOT:-$root/tools/research}"
env_file="$root/env.sh"
if [[ $scope == colab || $scope == research-node ]]; then
  env_file="$root/$scope-env.sh"
elif [[ $scope != frontend ]]; then
  outside_checkout "$FINANCE_BUILD_ROOT" FINANCE_BUILD_ROOT
  outside_checkout "$FINANCE_RESEARCH_TOOLCHAIN_ROOT" FINANCE_RESEARCH_TOOLCHAIN_ROOT
  # 同一开发根已有完整工具链时，复用它，避免再装一套 LLVM 和 Rust。
  if [[ $scope == finance && ! -f $env_file ]]; then
    [[ $(realpath -m -- "$FINANCE_RESEARCH_TOOLCHAIN_ROOT") != "$root" ]] ||
      fail "FINANCE_RESEARCH_TOOLCHAIN_ROOT 请使用独立子目录，避免覆盖部署用的 env.sh"
    env_file="$FINANCE_RESEARCH_TOOLCHAIN_ROOT/env.sh"
  fi
fi
if [[ $1 == doctor ]]; then
  exec bash scripts/dev-doctor.sh "$scope" "$env_file"
fi
mkdir -p -- "$root" || fail "无法创建 $root，请设置可写的 FERTILE_ROOT"
[[ -w $root && -x $root ]] || fail "请设置可写的 FERTILE_ROOT"

# 只补齐缺失的检出。切换已在开发的分支会影响未提交的改动。
ensure_checkout() {
  local parent=$1 name=$2 path="$1/$2" head pin
  if [[ ! -e $path/.git ]]; then
    git -C "$parent" submodule update --init --checkout -- "$name"
  fi
  [[ -e $path/.git ]] || fail "$path 未初始化，请检查子模块配置和 Git 访问权限"
  head=$(git -C "$path" rev-parse HEAD)
  pin=$(git -C "$parent" rev-parse ":$name")
  printf '%s HEAD %s\n' "$path" "$head"
  if [[ $head != "$pin" ]]; then
    printf '注意：%s 与锁定提交 %s 不同，保留当前检出。\n' "$path" "$pin" >&2
  fi
}

# 大型的 Nautilus 检出留到系统依赖和工具链就绪之后。
case $scope in
  colab|research-node)
    ensure_checkout . finance
    source deploy/toolchain.env
    source scripts/colab-tools.sh
    if [[ $scope == research-node ]]; then
      if [[ $(git -C finance rev-parse HEAD) != "$(git rev-parse HEAD:finance)" ]] ||
          ! git -C finance diff --quiet HEAD -- python pyproject.toml uv.lock .python-version; then
        fail '请用已审核提交锁定的 Finance 源码准备计算节点'
      fi
      install_research_tools
      printf '计算节点依赖已安装，尚未启用同步。请在当前终端执行\n  source %q\n' "$env_file"
      exit 0
    fi
    install_research_tools
    printf '控制端安装完成。Google 授权须手动进行。请在当前终端执行\n  source %q\n' "$env_file"
    exit 0 ;;
  frontend)
    ensure_checkout . frontend
    bash scripts/bootstrap-box.sh --frontend
    env_file="$root/frontend-env.sh" ;;
  finance)
    ensure_checkout . finance
    if [[ $env_file != "$root/env.sh" ]] &&
       { [[ ! -f $env_file ]] || ! bash scripts/dev-doctor.sh finance "$env_file" >/dev/null; }; then
      bash finance/scripts/bootstrap-research.sh
    fi ;;
  all)
    bash scripts/bootstrap-box.sh
    ensure_checkout . finance
    ensure_checkout . web
    ensure_checkout . frontend ;;
esac
# shellcheck source=/dev/null
source "$env_file"

if [[ $scope != frontend ]]; then
  python3 finance/scripts/sync-toolchain.py deploy/toolchain.env --check
  ensure_checkout finance vendor/nautilus_trader
fi
if [[ $scope != finance ]]; then
  (cd frontend && pnpm install --frozen-lockfile)
fi
if [[ $scope == all ]]; then
  bash scripts/setup-supervisor.sh
  rustup component add rustfmt clippy
  (cd web && cargo fetch --locked)
fi
if [[ $scope != frontend ]]; then
  export FINANCE_TOOLCHAIN_ENV="$env_file"
  (cd finance && cargo fetch --locked)
  # Nautilus 只能通过 finance 的源码构建入口安装。研究组保留该本地 wheel。
  bash finance/scripts/build.sh
  (
    cd finance
    UV_PROJECT_ENVIRONMENT="$FINANCE_BUILD_ROOT/venv" UV_CACHE_DIR="$FINANCE_BUILD_ROOT/uv-cache" \
      uv sync --locked --only-group research --inexact --python "$(cat .python-version)"
  )

  requirements=scripts/requirements-python-static.txt
  activation="$root/dev-env.sh"
  if [[ $scope == finance ]]; then
    requirements=finance/scripts/requirements-python-static.txt
    activation="$root/finance-env.sh"
  fi
  checks="$root/tools/checks-$scope"
  if [[ ! -x $checks/bin/python ]]; then uv venv --python python3 "$checks"; fi
  uv pip install --python "$checks/bin/python" -r "$requirements"
  # 使用独立的开发环境文件，保留 bootstrap 生成的部署环境。
  tmp=$(mktemp "$root/.dev-env.XXXXXX")
  {
    printf 'source %q\n' "$env_file"
    printf 'export FERTILE_ROOT=%q\n' "$root"
    printf 'export FINANCE_TOOLCHAIN_ENV=%q\n' "$env_file"
    printf 'export FINANCE_BUILD_ROOT=%q\n' "$FINANCE_BUILD_ROOT"
    printf 'export FINANCE_RESEARCH_TOOLCHAIN_ROOT=%q\n' "$FINANCE_RESEARCH_TOOLCHAIN_ROOT"
    printf 'export FERTILE_FINANCE_CHECK_PYTHON=%q\n' "$FINANCE_BUILD_ROOT/venv/bin/python"
    printf "export PATH=%q:\"\$PATH\"\n" "$checks/bin"
  } > "$tmp"
  mv -fT -- "$tmp" "$activation"
  env_file=$activation
fi
printf '安装完成。请在当前终端执行\n  source %q\n' "$env_file"
