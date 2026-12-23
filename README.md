# fertile

[四仓模块地图](docs/agent-map.md) · [研究流程与合成演练](docs/research-workflow.md) · [数据字典与排错](docs/research-operations.md) · [Finance 数学索引](https://github.com/viramoon/finance/blob/main/docs/math-index.md)

fertile 将 finance 的行情与回测、web 的 HTTP 网关和前端看板部署在同一台 Linux 主机上。浏览器访问 web，web 经 HTTP 调用 finance。finance 将行情写入 Nautilus Parquet catalog，worker 从持久队列执行回测。PostgreSQL 保存 web 的 app 和 blog 数据。IBKR 受管行情网关保持只读。独立的 Paper 模拟委托和 Live 真实委托各自需要对应账户、网关和单独授权。

[市场雷达](docs/configuration.md#市场雷达) 可选启用。从仪表盘进入 `/market/radar` 看盘前候选、IBKR 扫描榜单与底层覆盖、3 分钟异动、ThetaData 全期限大单与每日 OI、0DTE 和盘后漏报。无需账户可打开 `/market/radar?market=replay`，或用 `/market/radar?market=replay&view=scan` 直接试用扫描。IBKR OPRA 的两日接收时间轴和 0DTE 专注面板另见 `/options/interest?market=replay`。

[期权热力图与采集核验](ops/option-history.md) 从仪表盘进入 `/options/heatmap`，按实际期权根、交易日、行权价与到期日查询。可用 `/options/heatmap?market=replay` 离线体验。受管补录默认关闭，实收、当日顺序和次日两种历史配对分别保留。

[Paper 分钟策略](ops/paper-trial.md#固定计划)支持固定版与角色模板。管理员可登记规范文档、核验回读、查看完整研究记录并导出绑定草稿。只允许本机批准的唯一目标进入执行。独立的[策略同步](docs/configuration.md#私有分钟策略同步)和[席位快照](docs/configuration.md#从私有快照准备席位)分别管理策略与市场覆盖。

[分钟历史与空洞图](ops/minute-coverage.md) 支持从空库使用 IBKR 补录底层，以 ThetaData 获取期权分钟柱。用 `/market/coverage?market=replay` 查看合成缺口，按日期和分钟定位。

## 普通服务器快速安装

新实例使用安装入口 `install.sh`，支持 Debian 12 和 Ubuntu 24.04 的 x86_64、systemd 主机。默认根为 `/var/lib/fertile`，默认只在本机开放 `http://127.0.0.1:8090/`，使用合成 replay 行情。安装器分开处理系统权限与普通账户，完成 PostgreSQL 初始化、迁移、服务自启和行情就绪检查。

源码版本见 [VERSION](VERSION)，签名安装资产以实际获准发布的 GitHub Release 为准。历史标签 v1.0.0 没有签名二进制包。拿到经核对的总仓源码后，在仓库根目录可先执行以下检查。最后一行仅供隔离验收，使用已审核、已推送的完整提交，首次源码构建会花较长时间。

~~~bash
./install.sh --help
sudo ./install.sh --dry-run
sudo ./install.sh --from-source --commit "$(git rev-parse HEAD)"
~~~

首个签名 Release 获批后，用受信的独立安装器执行 `sudo ./install.sh --version "$TAG"`。已接管的实例用 `sudo fertile upgrade --version "$TAG"`，按需执行 `sudo fertile rollback`。`TAG` 必须是实际已发布的标签。生产服务器使用通过双模式验收的 release Wheel，安装无需 Rust、Node 或应用源码。具体资源、来源核对、现有 v1.0.0 接管和回滚边界见[生产安装与升级](deploy/installation.md)。开发机和无 systemd 的云盒子继续使用原有入口。

主生产机可在安装命令末尾加 `--setup`，已安装含此功能的版本也可运行 `sudo fertile setup`。需要同时安装只读 IB Gateway 时加 `--with-gateway`。保存终端仅显示一次的管理员密钥，使用 SSH 转发访问 [本机配置页](ops/host-setup.md)，在浏览器设置 rclone、IBKR、ThetaData、恢复加密快照并控制策略。保存凭据、恢复和开机均不会自动授权委托。

**只运行研究计算**请直接看[非 root 最短路径](docs/research-operations.md#只运行研究计算)。首次初始化用 `--mode research` 选定一个私有目录。后续只凭同一 `--home` 启停。普通安装即使省略 `--setup` 也会启动主服务。系统部署配置与研究目录各自独立。

## 开发机快速安装

在总仓根目录按任务选择一条命令。新机器没有 `just` 时可直接使用 Bash，安装会按需初始化缺失的子模块。

| 场景 | just 命令 | Bash 命令 |
| --- | --- | --- |
| 查看缺失项，不安装 | `just doctor` | `bash scripts/dev.sh doctor` |
| 完整开发环境 | `just setup` | `bash scripts/dev.sh setup` |
| 本地回测和研究 | `just setup-finance` | `bash scripts/dev.sh setup-finance` |
| 独立研究计算节点 | `just setup-research-node` | `bash scripts/dev.sh setup-research-node` |
| 可选的 Colab 研究控制端 | `just setup-colab` | `bash scripts/dev.sh setup-colab` |
| 离线检查 Colab 控制端 | `just doctor colab` | `bash scripts/dev.sh doctor colab` |
| 仅前端 | `just setup-frontend` | `bash scripts/dev.sh setup-frontend` |
| 按总仓提交构建 | `just build` | `bash scripts/dev.sh build` |

首次使用建议指定独立的 `FERTILE_ROOT`，例如 `export FERTILE_ROOT="$HOME/fertile-dev"`。安装成功后，复制最后一行 `source` 命令加载环境。安装不会启动服务或连接券商。构建默认切换该实例的 `current`，只暂存产物可用 `just build --stage-only`。分仓诊断、空间要求和示例见[开发环境](docs/dev-environment.md)。

[研究服务](deploy/research-service.md)默认关闭。同一台机器可以只运行研究。安装独立节点后执行 `bash scripts/dev.sh doctor research-node`，在私有目录选择一次 `init --mode research`，后续启停只需指定该目录。共用机器须接入可信业务信号。研究模式只计算开发分区，不启动交易、券商、Web 或管理服务。发布、独立评价和观察各自授权。接入前先核准逐计划用途、业务信号与两个研究专用远端。

Colab 工具仅在显式选择 `setup-colab` 时安装。安装和诊断都不登录 Google、不申请算力。可先按[研究控制端说明](docs/dev-environment.md#colab-研究控制端)用合成数据在本机验证。

## 部署与启动

Ubuntu 24.04 和 Debian 12（x86_64）的普通服务器按[部署指南](deploy/linux-server.md)准备运行账户、构建并安装 systemd 服务。无 systemd 的主机可使用 supervisord，容器以 tini 包装前台 supervisord。两种守护器共用一份进程清单，本地压测盒子的部署与恢复由 Ruler 管理。

递归克隆总仓即可取得匹配的 finance、web、frontend 和嵌套 Nautilus 源码。以下命令适用于新建的独立开发实例。先核对当前提交，重现实验时使用之前记录的完整提交。

~~~sh
git clone --recurse-submodules https://github.com/viramoon/fertile.git
cd fertile
scripts/check-submodules.sh
scripts/contract-diff.sh --check-pins
export FERTILE_ROOT="$HOME/fertile-dev"
scripts/bootstrap-box.sh
source "$FERTILE_ROOT/env.sh"
bash scripts/setup-supervisor.sh
scripts/fertile build --ref "$(git rev-parse HEAD)"
~~~

已有检出切换版本时，先保存各仓的本地改动，再按[发版说明](docs/release.md#还原发布版本)同步子模块。

以下示例选择 replay 行情并由 supervisord 启动。接入 IBKR 行情时，按 [Gateway 操作说明](docs/ibkr-gateway.md) 安装并配置只读登录，使用与 replay 独立的数据目录。

~~~sh
mkdir -p "$FERTILE_ROOT/config"
# 仅在新测试实例上创建；已有配置请编辑并保留原设置。
( set -C; printf '%s\n' FERTILE_MARKET_SOURCE=replay > "$FERTILE_ROOT/config/runtime.env" )
scripts/fertile ensure-up
scripts/fertile status --json
curl -fsS http://127.0.0.1:8090/api/v1/system/status
~~~

在部署机打开 `http://127.0.0.1:8090/dashboard` 查看服务和行情状态。只读访问无需管理令牌，回测提交需要 `WEB_ADMIN_TOKEN`。本地压测的部署复验使用 `tests/e2e-smoke.sh local --paper-only`。公网冒烟和巡检由普通服务器运维明确配置自己的 HTTPS origin 后启用。数据导入、提交和压测盒子运维见 [Ruler 手册](ops/ruler-runbook.md)。

## 运维和开发

| 工作 | 入口 |
| --- | --- |
| 普通服务器部署、systemd 与 HTTPS 反代 | [普通服务器部署指南](deploy/linux-server.md) |
| 构建、部署、回滚、重启与应急 | [部署清单](deploy/service.yaml) · [Ruler 手册](ops/ruler-runbook.md) |
| 暂存制品、升级与迁移回退 | [单进程热升级](deploy/hot-upgrade.md) · [受监管启停与手动排空](ops/ruler-runbook.md#受监管启停与手动排空) · [迁移前快照的隔离恢复](ops/ruler-runbook.md#从升级前快照回滚并切回新版) |
| 本机与公网健康、备份、恢复和告警 | [运维索引](ops/README.md) |
| 私人 Google Drive 的 age 公钥加密备份、整盘恢复水位和临时私钥恢复 | [异地备份](ops/backup.md#私人-google-drive-加密备份) |
| OpenAPI 与生成客户端 | [契约快照与验证](contracts/README.md) |
| v1 T3c（#60）第 3 批契约与隔离验收 | [集成说明](docs/v1-integration.md#t3c-第-3-批) · [运行时核对](ops/ruler-runbook.md#v1-t3c-第-3-批运行时核对) |
| v1 T3b（#54）第 2 批集成与隔离验收 | [集成说明](docs/v1-integration.md) · [运行时核对](ops/ruler-runbook.md#v1-t3b-第-2-批运行时核对) |
| v1 T7（#61）合成回放、结果读回和匿名分页 | [隔离验收命令](ops/ruler-runbook.md#v1-t7-隔离合成回放验收) |
| 工具链、配置与密钥 | [开发环境](docs/dev-environment.md) · [配置](docs/configuration.md) |
| 合成 fixture、私有数据与 Git/PR 检查 | [四仓数据发布政策](docs/data-policy.md) |
| 版本、子模块指针与脚本 | [发版规则](docs/release.md) · [脚本](scripts/README.md) |
| 架构、部署边界与协作 | [架构](docs/architecture.md) · [ADR-001](docs/adr/ADR-001-cloud-box-network-constraints.md) · [AGENTS.md](AGENTS.md) |

每次发布只在 fertile 创建版本标签。总仓的三个 gitlink 锁定各组件的完整提交号。部署定义统一维护在 deploy/。
