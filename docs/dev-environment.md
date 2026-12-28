# 开发与云盒子环境

构建和运行工具版本的维护源为 [deploy/toolchain.env](../deploy/toolchain.env)。本批选择 NautilusTrader v1.231.0（27a8e54e7ac3c57d6cbf8891f0283dfbaee97317），这是 GitHub Latest 且 prerelease=false 的 release；项目自身仍标 Beta。其 rust-toolchain / MSRV 为 1.97.1，Python 范围 >=3.12,<3.15，uv 必须 0.11.33。上游要求 clang 与 lld，未指定最低 clang 版本；本系统锁定 LLVM 22.1.8。其他精确版本见该文件，不在本文维护第二张版本表。

## 安装开发依赖

在总仓根目录运行 `./scripts/dev.sh` 查看命令列表。以只做前端开发为例，按以下步骤安装并检查。

```bash
git clone https://github.com/viramoon/fertile.git
cd fertile
export FERTILE_ROOT="$HOME/fertile-dev"
./scripts/dev.sh setup-frontend
source "$FERTILE_ROOT/frontend-env.sh"
./scripts/dev.sh doctor frontend
(cd frontend && pnpm dev)
```

| 命令 | 准备内容 | 成功后加载的文件 |
| --- | --- | --- |
| `setup-frontend` | 只检出 frontend，安装锁定的 Node.js、pnpm，执行 `pnpm install --frozen-lockfile`。不调用 apt，不安装 Rust 和 PostgreSQL。 | `$FERTILE_ROOT/frontend-env.sh` |
| `setup-finance` | 检出 finance 和嵌套的 Nautilus 源码，使用研究工具链，预取 Cargo 依赖，构建并验证源码 wheel，在同一虚拟环境同步 `research` 组，另装静态检查工具。 | `$FERTILE_ROOT/finance-env.sh` |
| `setup-research-node` | 仅供识别[旧节点](../deploy/research-service.md)依赖。使用锁定的 Finance 源码与交易日历依赖，安装 rclone。执行 `doctor research-node` 离线诊断。无需 apt、sudo、Nautilus、Web 或账户。 | `$FERTILE_ROOT/research-node-env.sh` |
| `setup-colab` | 只检出 finance，独立准备控制端的 Python、官方 Colab CLI 和 rclone。无需 apt、sudo 或 Nautilus 源码。 | `$FERTILE_ROOT/colab-env.sh` |
| `setup` | 检出三个子模块和 Nautilus，运行完整 bootstrap，准备前端、Finance 研究依赖、Web 的 Cargo 依赖、rustfmt、Clippy、Supervisor、PyYAML 和静态检查工具。 | `$FERTILE_ROOT/dev-env.sh` |

开发机未指定实例时使用 `$HOME/fertile-dev`。已设置 `FERTILE_ROOT`、`FERTILE_BOX_HOME` 或 `FERTILE_PROFILE` 时，沿用[实例根选择顺序](../deploy/bootstrap.md)。根目录使用源码目录之外、可写且无空格的绝对路径。安装脚本不会修改登录 Shell 配置。每次打开终端后，按安装命令最后的提示加载对应文件。完整 bootstrap 的 `env.sh` 仍供部署脚本使用，单独安装前端会保留该文件。

安装只初始化所需且尚未检出的子模块。已检出的开发分支和未提交改动会保留。提交偏离 gitlink 时会提示，Nautilus 源码和工具链版本仍须符合锁定要求。已有下载和编译缓存可复用，失败后修复原因并重跑同一安装命令。安装不会初始化数据库、执行迁移、启动服务或安装 IB Gateway。

### 前置条件与诊断

使用 Linux x86_64。新机器先准备 Bash、Git、curl、CA 证书、tar、gzip、xz 和常用 GNU 工具。完整工具链支持 Ubuntu 24.04 和 Debian 12。缺失的系统包需要管理员安装，或允许安装脚本用非交互式 sudo 执行 apt。运行 `bash scripts/bootstrap-box.sh --system-packages` 可查看完整清单。研究精简安装按 finance 的 Ubuntu 24.04 指南运行，首次准备工具链时需要 apt 权限。

首次编译 Nautilus 建议预留至少 40 GiB 可用磁盘与 8 GiB 内存，完整构建还需要 Web 和前端的产物空间。`setup-finance` 在同一根已有 `env.sh` 时复用完整工具链。独立研究工具默认位于 `$FERTILE_ROOT/tools/research`，构建与 wheel 缓存默认位于 `$FERTILE_ROOT/cache/finance`，分别支持 `FINANCE_RESEARCH_TOOLCHAIN_ROOT` 和 `FINANCE_BUILD_ROOT` 覆盖。研究依赖通过 `uv sync --locked --only-group research --inexact` 同步，保留从源码安装的 Nautilus。

`./scripts/dev.sh doctor` 检查全栈开发环境。`./scripts/dev.sh doctor frontend` 和 `./scripts/dev.sh doctor finance` 只检查对应范围。诊断可在安装前和安装后运行，无需提前加载环境文件。它读取选定目录下的工具版本、子模块、目录权限、系统包和资源信息，不拉取代码、不执行安装、不读取实例密钥。新机器缺少依赖时退出码为 1，按提示准备后重跑。仅有提醒时退出码为 0，例如可用空间低于首次编译建议或尚未准备契约检查工具。Bash 入口的参数错误返回 2。

### Colab 研究控制端

本节用于旧版单会话控制端的隔离验证。新课题见[研究任务入口](research-workflow.md#研究任务入口)，不得用手工申请绕过 v4 阻断。

在 Linux x86_64 上使用专用的普通用户和开发目录。除上述基础工具外需要 `flock`。在总仓根目录执行以下命令。首次安装需要访问 GitHub、PyPI 和 rclone 的官方发布站。

```bash
export FERTILE_ROOT="$HOME/fertile-colab"
./scripts/dev.sh setup-colab
./scripts/dev.sh doctor colab
source "$FERTILE_ROOT/colab-env.sh"
```

安装只初始化缺失的 finance。若本地已有旧版、缺少 `research_runner.py`，先检查 `git -C finance status`，保存本地工作，确认可以切换检出后用 `git submodule update --init --checkout -- finance` 对齐总仓。无需递归拉取 Nautilus。

默认的 `setup`、`setup-finance` 和 `doctor` 不包含 Colab。控制端使用独立的 `tools/colab` 和 `cache/colab`，沿用总仓 Python 和 uv 版本。即使已加载全栈环境，也会在控制端自身的目录查找受管解释器。安装校验 uv 和 rclone 的发布包摘要，按[独立锁文件](../scripts/requirements-colab.txt)校验并同步官方 CLI 的虚拟环境。重复运行可修复缺失的入口或依赖。加载环境文件只设置当前 Shell 的安装根和工具路径。切换回全栈开发时可在新终端加载原开发环境。

`doctor colab` 可在加载环境前执行。它检查 finance 检出和研究入口、Python、uv、CLI 及其依赖、rclone 的 Drive `copyid` 能力和环境文件。CLI 版本检查使用临时空主目录，rclone 忽略个人配置。检查通过只说明本机工具就绪。安装与诊断均不登录、不读取用户 Drive、不创建托管会话，也不检查额度。

加载后可先在本地用合成数据验证控制端。以下步骤仅用 Python 标准库，结果保存在临时目录中。

```bash
(
  set -eu
  cd finance
  export PYTHONPATH=python
  root=$(mktemp -d)
  research() { python3 -B -S -m fertile_finance.research_runner "$@"; }
  plan=$(research prepare --root "$root" --seed 42 --lookbacks 2 5 10)
  research run --root "$root" --plan "$plan" --validation-only
  research run --root "$root" --plan "$plan"
  research verify --root "$root" --plan "$plan"
)
```

最后一行应有 `cpu_verified` 和 `"trials": 4`。维护原任务时按[锁定版的启动和释放说明](https://github.com/viramoon/finance/blob/45b776a05f850c0abcea62c21ee3244b9173617a/docs/colab-research.md#旧控制端的-cli-启动和释放)核对原持久控制目录、Google 授权、专用 Drive 权限与预算。仅发布获批的 Parquet 时需要发布端的 PyArrow，可使用现有 finance 锁定环境。GPU 研究要求临时机预装计划指定的 PyTorch 和 CUDA。控制端安装不会引入这两类可选依赖。

### 构建与启动

全栈开发机完成 `./scripts/dev.sh setup` 后，按提示加载 `dev-env.sh`。`./scripts/dev.sh build` 调用 `scripts/fertile build`，按总仓提交固定的子模块版本构建，默认切换该实例的 `current`。它不会把各工作树的未提交修改打入发布包。只验证构建、保留原有 `current` 时用 `./scripts/dev.sh build --stage-only`，可同时传 `--ref <提交>`。部署与启动见[普通服务器部署](../deploy/linux-server.md)和[构建流程](../deploy/build.md)。

## 在开发机运行分仓检查

在独立开发检出中准备锁定工具链、子模块和各仓依赖。开发检查由 [dev.sh](../scripts/dev.sh) 调用各仓原生命令。

运行 `./scripts/dev.sh setup` 并加载 `dev-env.sh` 后，开发检查工具与 Finance 测试解释器已配置，可直接运行相应的 `./scripts/dev.sh check-…` 命令。完整契约检查另需 JDK 17 或更高版本、unzip、patch 和 flock，见[契约验证](../contracts/README.md#验证)。仅使用基础 bootstrap 时，也可手工准备静态检查虚拟环境。`FERTILE_FINANCE_CHECK_PYTHON` 指定已按锁文件和 Nautilus 源码准备好的 Finance 解释器，未设置时使用 `PATH` 中的 `python`。

```sh
check_tools=$(mktemp -d)
python -m venv "$check_tools"
"$check_tools/bin/python" -m pip install -r scripts/requirements-python-static.txt
export PATH="$check_tools/bin:$PATH"
export FERTILE_FINANCE_CHECK_PYTHON=/path/to/finance/venv/bin/python
./scripts/dev.sh check-all
```

| 入口 | 检查内容 |
| --- | --- |
| `./scripts/dev.sh check-frontend` | `pnpm typecheck`、`pnpm lint`、`pnpm test`、`pnpm build`。格式、生成客户端、浏览器及数据守卫继续由前端 CI 执行。 |
| `./scripts/dev.sh check-web` | Rust 格式、SQLx 离线模式下的全目标 Clippy、现有 `finance_client_wire` 和 `quality_publish` 测试及文档测试。Web CI 另外运行需要临时 PostgreSQL 和进程的完整测试。 |
| `./scripts/dev.sh check-finance` | Cargo 编译与 Clippy、`cargo test --workspace --locked`、`PYTHONPATH=python python -m unittest discover -s tests -v`、Ruff lint、Ruff format 检查、Pyright。测试的数据根为执行期间的临时目录。`FINANCE_STRATEGY_BIN` 默认指向当前 Cargo target 的 debug 二进制。 |
| `./scripts/dev.sh check-scripts` | 总仓 `scripts/` 的 Ruff 与 Pyright 检查。 |
| `./scripts/dev.sh check-contracts` | 分别运行 `bash scripts/contract-diff.sh` 和 `bash tests/contract-drift.sh`。需要仓库契约检查使用的生成器依赖。 |
| `./scripts/dev.sh test` 或 `./scripts/dev.sh check-all` | 依次运行以上检查，保留各步骤的输出，任一失败即返回非零。 |

各子模块入口打印实际检出的完整提交。总仓 gitlink 可能落后于子仓 main。对于尚无独立静态配置的 Finance 检出，入口直接检查其 `python/`、`tests/`、`scripts/` 并保留存量诊断的非零退出。若契约检出与 gitlink 或消费方标记的版本不同，请保留原检查的输出供定位。[契约快照说明](../contracts/README.md)

总仓静态检查与现有集成工作流分别运行。存量格式和 Pyright 诊断的处理见 [scripts 静态检查说明](../scripts/README.md#python-静态检查)。

## 新盒子与重启后

支持 Debian 12 和 Ubuntu 24.04（x86_64），需要 Bash 和 apt 安装权限。下面示例针对独立开发实例。压测盒子的 PID 1 是 tini，只有 `/home/box` 按持久处理，继续使用 supervisord。普通服务器的安装步骤见 [普通服务器部署指南](../deploy/linux-server.md)。

```sh
git clone --recurse-submodules https://github.com/viramoon/fertile.git
cd fertile
export FERTILE_ROOT="$HOME/fertile-dev"
bash scripts/bootstrap-box.sh
source "$FERTILE_ROOT/env.sh"
bash scripts/check-toolchain.sh
bash scripts/postgres.sh init
bash scripts/postgres.sh start
bash scripts/postgres.sh status
```

停止手工启动的数据库用 `bash scripts/postgres.sh stop`。初始化、启动和停止允许重复执行，已有数据主版本不匹配时拒绝自动迁移。手工 `start` 默认仅监听 `127.0.0.1:5432`，supervisord 和 systemd 启动的受管数据库只用持久根 `run/postgres` 下的 Unix socket。CI 使用端口编号 55432。

PostgreSQL 首次初始化时采用系统时区。持久集群的显式设置与验证步骤见 [PostgreSQL 时区](../deploy/bootstrap.md#postgresql-时区)。

已导出的 `FERTILE_ROOT` 优先。用 `FERTILE_BOX_HOME=/tmp/ci-box bash scripts/bootstrap-box.sh` 可以将默认根改为 `/tmp/ci-box/fertile`，后续命令加载该根下的 `env.sh`。bootstrap 接受无空格的绝对路径。`env.sh` 提供工具路径和缓存配置，保留现有 HOME 与用户 shell 配置。Rustup / Cargo、uv / Python、Node、pnpm、LLVM、PostgreSQL 二进制、缓存和数据都在持久根下。

系统包是可重建的编译与运行依赖。用 `scripts/bootstrap-box.sh --system-packages` 查看 apt 选择的包名。Ubuntu 24.04 优先选用 GTK、ALSA 的 t64 包，Debian 12 回退到传统包名。每次用 dpkg 检查安装状态，缺失时通过 apt 补装。若用 sudo 补装，需允许保留代理变量。网络下载带重试、超时和原子落盘，失败保留缓存。LLVM 归档只展开 clang / lld、共享库、libclang 和资源文件，减少空间。pnpm 12 直接安装官方 Linux 原生包。

## 跨仓库同步

finance 的 rust-toolchain.toml、.python-version、.uv-version、toolchain.env 是派生文件，由 `python scripts/sync-toolchain.py /path/to/fertile/deploy/toolchain.env` 生成。修改版本必须改 fertile 维护源并同批更新子仓库；检查模式加 --check。后续 web / frontend 同理，.nvmrc、packageManager 与维护源一致。源文件、锁文件与生成步骤同 PR 更新，不手改生成文件。finance 当前按源码 submodule 构建，见其 ADR-0003。

## CI 策略

所有仓库只使用 GitHub 托管 runner。bootstrap CI 在干净的 `ubuntu:24.04` 容器内执行首次真实安装、二次全 SKIP、source 后逐工具核对精确版本与前缀，以及 PostgreSQL 建表写入并跨重启读取。冷 / 热耗时通过公开报告检查后作为 artifact 保存。Debian 12 检查用该版本的 apt 索引验证包名解析。systemd CI 渲染并静态校验 unit，守护行为由隔离测试验证。Git 与制品检查见 [四仓数据发布政策](data-policy.md)。

finance CI 从上游源码构建 wheel，缓存以 source commit + 工具链 / lock / 构建脚本为依据，并运行上游离线最小示例。缓存只能加速，不能跳过来源校验与回测。部署与 CI 相互独立：CI 不访问 IBKR 账户、不登录 Gateway、不执行生产迁移。密钥与配置见 [configuration.md](configuration.md)，Gateway 方案见 [ibkr-gateway.md](ibkr-gateway.md)。

总仓 Actions 用内置只读令牌检出 fertile，并通过 GitHub API 验证三个公开仓库及锁定提交可读。Git 按 .gitmodules 的公开 HTTPS 地址递归取回源码，无需另配跨仓令牌。工作流校验远端主线归属、从源构建三个组件、重导出两份契约并重跑两个客户端生成器。变更 VERSION 或 RELEASES.md 时还要验证契约来源与 gitlink 完全相同、发布条目匹配。集成作业用独立 PostgreSQL 和回放行情检查队列、页面以及 Web 版本与提交号。备份恢复、Gateway 离线保护、巡检与 supervisor 各有独立作业。

集成作业在临时 PostgreSQL 中验证旧连接布局下的空库可由真实的 `web migrate` 初始化。作业另行恢复仅含 W1 前迁移记录的库，验证受管角色应用 `20261126000000`、保留既有数据并支持重复迁移。

Cross-repository integration 的 PR 与分支推送流程保留受监管合成回放冒烟。制品核验后，工作流用只读绑定挂载将确定性合成 CSV 临时提供给已锁定的 DemoStrategy 示例。示例摘要和 worker 冒烟执行原实现。作业停止服务后卸载该文件，再校验原制品的摘要和提交来源。若停止失败，合成挂载保留至 runner 销毁。T7 通过手动工作流的 `run_t7` 选项单独开启，默认关闭。[T7 验收说明](v1-integration.md#t7-合成回放验收)

### 总仓集成作业的 Nautilus wheel 缓存

[集成工作流](../.github/workflows/integration.yml) 先完成锁定工具链的安装和校验，再按精确 key 恢复 `$FINANCE_BUILD_ROOT/wheels`。该目录含源码构建的 wheel、`SHA256SUMS` 和 `source-commit`。key 将 finance gitlink（含构建脚本、锁文件、Nautilus gitlink）与总仓工具链配置、bootstrap 与发布构建脚本、工作流、runner 镜像版本、系统库版本绑定，并包含构建模式、精度、架构、Rust 和 Clang 版本输出及 Python SOABI。命中后，finance 仍按冻结锁文件同步环境，校验 wheel 的 SHA256 与源码提交，重新安装并导入原生扩展。发布构建也会验证 wheel 与发布目录。

CI 在 bootstrap 后清理安装归档与 PostgreSQL 源码。构建成功后清理 Nautilus 专用的 Cargo 产物和源码工作树，记录缓存目录大小及 `df -h`，随后在契约比对和部署演练前保存本次新生成的 wheel。finance、web 二进制和前端仍按各自锁文件构建，契约重导出会复用同一作业的总仓 Cargo 目录。

验证缓存时，先等首次作业的保存步骤记录成功和归档大小，再对同一个 PR 的同一提交重跑。用 `NATIVE_WHEEL_CACHE_HIT=true` 确认 Actions 恢复，用 `BUILD_CACHE_HIT=true` 确认 finance 复用，并对比 `BUILD_SECONDS`、`BOOTSTRAP_SECONDS` 和 `RELEASE_BUILD_SECONDS`。PR 写入的缓存属于该 PR 的合并引用。PR 也可以恢复默认分支和该 PR 基准分支的匹配条目。runner 镜像或锁定输入变更会生成新的 key。
