# fertile

[四仓模块地图](docs/agent-map.md) · [研究流程与合成演练](docs/research-workflow.md) · [数据字典与排错](docs/research-operations.md) · [Finance 数学索引](https://github.com/viramoon/finance/blob/main/docs/math-index.md)

fertile 将 finance 的行情与回测、web 的 HTTP 网关和前端看板部署在同一台 Linux 主机上。浏览器访问 web，web 经 HTTP 调用 finance。finance 将行情写入 Nautilus Parquet catalog，worker 从持久队列执行回测。PostgreSQL 保存 web 的 app 和 blog 数据。IBKR 受管行情网关保持只读。独立的 Paper 模拟委托和 Live 真实委托各自需要对应账户、网关和单独授权。

在受管生产机上，游客默认进入[公开看板](docs/configuration.md#生产游客看板)，只能查看持有者选择公开的匿名收益、公开研究内容、通用事件和博客。首次安装不公开账户或策略。系统、行情、回测、私人研究和交易配置需要管理会话。

持有者可在[市场雷达](docs/configuration.md#市场雷达)、[期权热力图](ops/option-history.md)和[分钟覆盖](ops/minute-coverage.md)查看获准的行情。生产采集按[三源分工](ops/market-sources.md)分别授权。股票与 ETF 使用 Databento，期权使用 ThetaData，IBKR 只采集获准的期货和指数。市场宽度用当时可见的闭合成分数据计算。持有者按[品种清单与合约核对](ops/market-contracts.md)检查迁移、行情换月与交易限制。合成回放与真实接收分开核对，修改自选不改变采集范围。

[Paper 分钟策略](ops/paper-trial.md#固定计划)支持固定版与角色模板。管理员可登记规范文档、核验回读、查看研究记录并导出绑定草稿。旧 IB 股票分钟跟随已停用。交易前报价、[双通道与单账户授权](ops/host-setup.md#双通道与执行账本的许可核对)须另行确认。

## 普通服务器快速安装

在 Debian 12 或 Ubuntu 24.04 的 x86_64 systemd 主机上，先按[首次信任和取得单个安装器](deploy/installation.md#首次信任和取得单个安装器)独立核对正式 Release 的 `install.sh`，再部署生产机。

~~~bash
sudo bash install.sh production
~~~

保存终端仅显示一次的管理密钥。按[同站 HTTPS 设置](ops/host-setup.md#通过同站-https-操作)配置域名、证书和 `WEB_PUBLIC_ORIGIN`，登录后打开「接口设置 → 管理生产机」。在此绑定 Drive、选择行情源、核对许可与缺口或恢复加密快照。8091 只供本机维护。保存配置不会开启委托。

新课题按[研究任务入口](docs/research-workflow.md#研究任务入口)通过 Drive 投递 `research.v4` 计划。在[研究调度](docs/managed-research.md)预检配置，按[计算准入](docs/research-acceptance.md#v4-列计算准入与复核)分别核对程序、输入、预算、许可和计算回执。`sudo ./install.sh research` 用于维护旧常驻服务，新课题不要执行。

默认只使用受信任的稳定签名包。Git 标签和候选不能作为正式安装包。安装可重复执行，保留配置和进度。见[发布条件、升级与回滚](deploy/installation.md)及[旧实例维护](deploy/research-service.md)。

已登记且支持交接的生产机可从任意目录执行 `sudo fertile upgrade --dry-run` 预检，再用 `sudo fertile upgrade` 仅做安全的热升级。需要整栈停机时会阻断，另行安排[维护窗口或旧入口迁移](deploy/installation.md#已登记实例的操作)。中断后先查 `sudo fertile upgrade-status`，再用 `sudo fertile recover` 恢复原事务。

## 开发机快速安装

在总仓根目录运行 `./scripts/dev.sh` 查看开发命令。安装会按需初始化缺失的子模块。

| 场景 | 开发命令 |
| --- | --- |
| 查看缺失项 | `./scripts/dev.sh doctor` |
| 完整开发环境 | `./scripts/dev.sh setup` |
| 本地回测和研究 | `./scripts/dev.sh setup-finance` |
| 旧常驻节点的开发依赖，仅供识别 | `./scripts/dev.sh setup-research-node` |
| 旧版单会话控制端的离线验证 | `./scripts/dev.sh setup-colab` |
| 离线检查 Colab 控制端 | `./scripts/dev.sh doctor colab` |
| 仅前端 | `./scripts/dev.sh setup-frontend` |
| 按总仓提交构建 | `./scripts/dev.sh build` |
| 分仓测试、静态检查与契约核对 | `./scripts/dev.sh test` |

首次使用建议指定独立的 `FERTILE_ROOT`，例如 `export FERTILE_ROOT="$HOME/fertile-dev"`。安装成功后，复制最后一行 `source` 命令加载环境。安装不会启动服务或连接券商。构建默认切换该实例的 `current`，只暂存产物可用 `./scripts/dev.sh build --stage-only`。分仓诊断、空间要求和示例见[开发环境](docs/dev-environment.md)。

在开发机加载 Finance 环境后，从总仓根目录运行 `python3 -I -B scripts/research.py demo`。看到 `simulation` 即完成[隔离合成演练](docs/research-workflow.md#先选主机)，无需研究节点或云端账号。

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
