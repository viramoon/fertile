# Fertile 四仓模块地图

查行情换月、名录、快照与资金差异，先读[持有者操作和调用链](../ops/market-contracts.md)。入口为 production_intent、production_listings、production_contracts 和 production_approvals。动态功能须联测四仓的实际提交。

接手一个问题时，先核对[协作规则](../AGENTS.md)和对应 issue 最新方案。issue #1 的初始化限制只适用于那次任务。定位当前版本请运行 `git rev-parse HEAD` 和 `git submodule status --recursive`，再查下表。链接中的 `main` 方便导航，判断实际能力须在本次 gitlink 上查源码和测试。服务部署以[系统清单](../deploy/service.yaml)和[进程清单](../deploy/services.yaml)为准。

| 我要查什么 | 先看谁调用谁 | 实现与独立验证 |
| --- | --- | --- |
| 进程拿到什么参数，写到哪里 | 总仓安装器 → 双守护 → 各进程。浏览器无权遍历磁盘 | 本页下表、[配置](configuration.md)、[权限和排错](research-operations.md) |
| 行情、期权、回测、历史、审批 | Finance 采集与归档 → API 或离线任务 → 已核验读模型 | [Finance 地图](https://github.com/viramoon/finance/blob/main/docs/agent-map.md)、[数学索引](https://github.com/viramoon/finance/blob/main/docs/math-index.md)、[研究契约](https://github.com/viramoon/finance/blob/main/docs/study-evidence.md) |
| 网关、资料发布、授权、提醒和托管 | Web 校验请求和返回值，按用途读 PostgreSQL、资料目录或 Finance HTTP | [Web 地图](https://github.com/viramoon/web/blob/main/docs/agent-map.md)、[资料手册](https://github.com/viramoon/web/blob/main/docs/library.md)、`src/lib.rs::check_access`、`src/auth.rs`、`src/research/`、`migrations/` |
| 页面、会话、数据加载和退出 | 前端 `src/app` 路由 → `src/features` → `src/api` → 同源 Web | [前端地图](https://github.com/viramoon/frontend/blob/main/docs/agent-map.md)、[前端文档](https://github.com/viramoon/frontend/blob/main/docs/README.md)、`src/testing/routes.test.tsx`、`research-library.test.tsx`、`study-plans.test.tsx` |
| 一个想法能否用现有数据检验 | 研究 Agent → 内部开发数据和指标函数 → 对照、反馈与下一轮 → 管理员看研究记录 | [统一研究入口](research-workflow.md#开发研究和交接)、[神经训练](hosted-neural.md)、[主机启动脚本](../scripts/strategy-lab-python) |
| 查目录、恢复补数、跨机看研究结果 | Agent 私有目录与 Finance 开发镜像 → 受控补数与复验 → 按摘要交接 → 实验室与研究页 | [目录和试验](research-workflow.md#目录与开发试验)、[主机接线](configuration.md#持有者研究视图)、[读回核对](research-operations.md#持有者读回核对)、`tests/research_data_only.py`、`tests/research_unified.py` |
| 从阅读复核到独立实验 | 资料管理员 → 预览和确认 → 发布、计算、独立评价 → Web 或离线读者 | [研究流程](research-workflow.md)、[数据字典和任务清单](research-operations.md)、[旧计划与 Paper](distributed-research.md) |
| 两种任务会否重复扣费 | 生产机与隔离控制器 → 同一私有准入库 → 分协议日志和回收 | [研究验收](research-acceptance.md)、`scripts/research_control.py`、`tests/research_routing_test.py` |
| `research.v4` 返回 `published` 后如何核对 | 本地登记 → Drive 读回 → 隔离调度器 → 分片与结果核验 | [研究任务入口](research-workflow.md#研究任务入口)、[调度器准入与回收](configuration.md#研究快照和生产机调度器) |
| `colab-task.v1` 旧任务为什么还在等 | 生产机配置 → 负载信号与两路采集 → Finance 协调器 → 研究数据池 → Colab | [入口与前置条件](research-workflow.md#drive-研究任务)、[本机设置](../ops/host-setup.md#配置-drive-研究任务)、[决策](adr/ADR-009-production-drive.md) |

下文“可用”指已有入口及合成验证。“需配置”还要求资源或明确授权。“实验”指隔离样本或未默认启用的集成模板。“计划”指没有可执行交付链的目标。合成测试、获准资料复算、外部互通和生产验收分别留证，任何一项均不替代另一项。

## 部署与进程

[安装入口](../deploy/installation.md) → [角色路由](../scripts/fertile_admin.py)。生产机由 [production_service](../scripts/production_service.py) 管理网关、Terminal、采集和归档，Web 经 `/api/v1/system/production` 只读摘要。已有 [research](../scripts/admin_research.py) 节点用 [node_worker](../scripts/node_worker.py) 复用现有计划、缓存与上传。先跑 `tests/production_test.py`、`tests/node_install_test.py`，真实 systemd 隔离演练见 `tests/roles-guest.sh`。

`R` 为 `FERTILE_ROOT`，普通 `stable` 默认 `/var/lib/fertile`，`cloudbox` 默认 `/home/box/fertile`。`B` 是一次解析的 `R/current` 真实目录，`D` 是 `FERTILE_DATA_ROOT`，回放默认 `R/data/replay`，IB 默认 `R/data`。`Q` 是 `FERTILE_RESEARCH_ROOT`，默认 `R/data/research`，与回放根分开。`S` 表示 `D/finance-state`。覆盖顺序与可接受路径见 `scripts/runtime_root.py::{resolve_root,market_data,research_root}`。先看 `R/config/runtime.env`，再看控制器进程的显式覆盖、启用标记、受限文件和实际挂载。卷声明用于依赖与检查，操作系统仍须限制访问。

| 进程与默认状态 | 调用入口、读写和真实消费者 | 合成验证或故障入口 |
| --- | --- | --- |
| `postgres`、`web`，可用 | `postgres.sh` 持有 `R/data/postgres`，Unix socket 在 `R/run/postgres`。`prepare-web-db.sql` 限定角色，`web migrate` 管理 SQLx，`web serve` 监听本机 8090，托管 `B/static`，读 app、blog 和同版 Finance | `tests/web-database.py`、`tests/t3b_integration.py`。迁移失败核对账本和快照，不手改校验值 |
| `finance-collector`、`finance-api`，安装器默认 replay | 8082 采集器写 `D/catalog` 与 `S/collector`。8081 API 读目录、指标、投影、因子和授权快照，写 `S/backtests`、`D/private-strategies` 与 `Q/research-v2`。网关只走环回 HTTP | `tests/production_research.py`、`tests/t3b_market.py`。先核对 `/api/v1/system/status` 的来源、新鲜度和版本 |
| `finance-backtest-worker`，可用 | 读 `Q` 的授权分区，消费 `S/backtests/jobs.sqlite3` 并写结果。`finance-backtest-worker-f13` 为默认禁用的实验模板 | `tests/t7_backtest_acceptance.py`、`tests/published_queue_readback.py`。重启前查作业租约与输入快照 |
| `finance-collector-hyperliquid`、`finance-projector`，需配置 | `FERTILE_ENABLE_FINANCE_HYPERLIQUID` 和 `FERTILE_ENABLE_FINANCE_PROJECTOR` 分别默认关闭。前者写 `S/market-wal/hyperliquid`，后者读 WAL 写 `S/market-projection`、`D/catalog/market-events` | `tests/backup_wal.py`。按水位复核已提交索引后再恢复写入 |
| `finance-collector-binance`、`finance-live-decision`，实验 | 进程清单默认禁用。分别写 `S/market-wal/binance`，或读 WAL 写 `S/decisions`。执行委托须另有授权 | `tests/supervision_plan.py`。核对模板当前可用性，禁止为消除缺配置告警启用 |
| 雷达与 `finance-options`，需配置 | 雷达归 `finance-api`，`FERTILE_ENABLE_MARKET_RADAR`、`FERTILE_ENABLE_OPTION_HISTORY` 默认关闭。`D/market-radar` 隔离实收、分钟和历史补录，`option_preflight.py` 检查输入 | `tests/option_history_test.py`、[补录](../ops/option-history.md)、[分钟覆盖](../ops/minute-coverage.md)。先查交易日、到期及授权 |
| `xvfb`、`ib-gateway`、`finance-accounts`，需配置 | `ibkr_config.py`、`ibgateway.py`、`ibgateway.sh`、`ibgateway-java` 管理只读网关。账户开关 `FERTILE_ENABLE_ACCOUNTS` 默认关。专用进程读决策、写 `D/private-accounts` 和私有诊断，授权查询经 API | `tests/ibgateway.py`、`tests/account_services_test.py`。核对账户种类和端口。不得用重复登录代替排障 |
| `host-setup`、`finance-strategy-sync`，需配置 | `host_setup.py::Console` 和 `deploy/setup/` 仅在主机选择配置页时监听 8091。`host_config.py`、`host_drive.py`、`host_gateway.py`、`host_strategy.py`、`host_subaccounts.py` 分管权限、快照、双通道只读网关（Paper `4002`／Live `4001`）、独立委托通道（Paper `4003`／Live `4004`，Live 默认关闭且要求不同 IBKR 登录与临时本地授权，重启永不自动恢复委托）和多虚拟子账户协调器监督。策略同步只操作 `D/private-strategies` | `tests/host_setup_test.py`、[主机页](../ops/host-setup.md)、[开关矩阵](configuration.md#私有分钟策略同步)。恢复配置、拉取策略及重启均无新增交易授权 |
| 账户绑定执行，需配套版本 | `host_subaccounts.py` 调用 `host_account_workers.py`，按原有 `D/private-subaccounts` 账本启动两条 Finance 执行命令的账户模式。仅原会话按实体授权后从监听切换到委托，重启回到监听 | [双通道许可](../ops/host-setup.md#双通道与执行账本的许可核对)、`tests/host_channels_test.py`、`tests/host_account_bridge.py`。核对报价许可、映射、独立开关、实际成交与持仓 |
| `finance-research-dispatcher`，需配置 | `FERTILE_ENABLE_RESEARCH_DISPATCHER` 默认关闭。`production_research_dispatcher.py` 以无特权、`Nice=10`、`NoNewPrivileges=yes` 运行，读取准入标识、必要主机配置与 `R/tools/colab`。专用凭据限定 `research-dev` 和 `research-in` 只读、`research-out` 写回。只写本机 `R/data/research-dispatcher` 与 `R/run/research-dispatcher`。无法访问 IBKR/ThetaData 密钥、交易库、WAL、`private-accounts` 与委托网关。生产路径核验准入、回收有归属证明的会话。配套版本写 `R/run/research-dispatcher/views` 下的计划和算力投影，仅 Finance API 接收只读路径。并行分片和短租约接管仅在离线替身验证 | `tests/component_guard_test.py`、`tests/e2e_closed_loop_acceptance.py`。未绑定可信程序不分配机器，仍核对原有会话 |
| `web-notifier`、外部日历，需配置 | 通知开关默认关，独立 SMTP 配置消费 PostgreSQL outbox。日历只在 Web 明确配置三项后抓取，以管理员路由读滚动缓存 | `tests/t3c_integration.py`、[日历](configuration.md#外部日历)。查出站限制和预算，演练用替身 |
| `healthwatch`、`diagnostics`，按环境配置 | `healthwatch.py`、`http_deadline.py`、`http_origin.py` 执行有时限的本机和外部探测。`diagnostics.py`、`diagnostic_events.py`、`diagnostic_archive.py` 管理 `D/private-diagnostics` 与独立加密归档 | `tests/healthwatch_test.py`、`tests/diagnostics_test.py`、[诊断手册](../ops/accounts-diagnostics.md)。探测未运行与实际失败要区分 |
| 旧实例的研究四角色与 24h 节点 | `research_service.py` 独立控制有限步循环，默认关闭，不属于主生产启动目标，受管节点由 `fertile-research.service` 与 `node_worker.py` 运行，支持 `--grant-policy` / `--revoke-policy`（`study-policy-grant.v1`）一次性策略自动授权及 `gpu_capabilities` / `node_selfcheck` 能力自检，兼容逐请求 `study-grant.v2`。读写权限见[角色表](research-operations.md#角色和隔离) | `tests/node_install_test.py`、`tests/research_service_test.py`、`tests/research_service_acceptance.py`。状态根和最终揭示账本需单独冷备 |
| [后台历史请求](../ops/market-sources.md#历史调度与等待原因) | `production_service.py` 和 `production_backfill.py` 在生产监管循环中采样，`production_market.py`、`production_macro.py` 和 `supervision.py` 传递同一私有信号 | `tests/market_sources_test.py`、`tests/production_test.py`、`tests/macro_schedule_test.py` 和两仓联测 `tests/history_candidate.py` |
| 旧 `colab-task.v1`，主机可配置 | `production_policy.py` 隔离三个 Drive 目录。`production_service.py` 管理单个 `production_jobs.py drive-colab` 子进程。Finance 负责账本、分源补数、云端核验与会话回收 | `tests/production_test.py`、`tests/host_setup_test.py`。默认关闭。发布缺少协调入口时 `research` 显示 `waiting`。不向生产状态文件增加组件、任务或路径 |

## 总仓代码定位

以下文件位于 `scripts/`，除非标明其他目录。先在独立实例复现，凭据字段和目录内容只在获准本机查看。

| 任务与状态 | 入口、关键符号和生成物 | 最小检查与恢复 |
| --- | --- | --- |
| 开发环境，可用 | `dev.sh`、`dev-doctor.sh`、`colab-tools.sh`，读取 `deploy/toolchain.env` 和锁文件。`bootstrap-box.sh`、`setup-supervisor.sh` 在独立根准备工具 | `./scripts/dev.sh doctor`、`./scripts/dev.sh test`、`bash tests/bootstrap-packages.sh`。按 [开发机](dev-environment.md)区分全栈、Finance、最小节点与 Colab |
| 来源和契约，可用 | `check-submodules.sh`、`check-toolchain.sh`、`contract-diff.sh`、`fetch-openapi-generator.sh`。Finance protocol → Web 生成客户端 → Web API → 前端客户端。`contracts/` 保存导出快照，`openapi/*.commit` 标识上游 | `bash scripts/contract-diff.sh --check-pins`，再查 [契约流程](../contracts/README.md)。重生成必须从上游已合入的提交开始 |
| 安装和切换，需配置 | `install.sh` → `fertile_admin.py::preflight` → `admin_host.py` 系统权限边界 → `install_runtime.py::init` 或 `source_install.sh` → `admin_transaction.py::probe`。保留 `R/config`、`R/data`、`R/secrets` 和事务记录 | `./install.sh --help`、`python3 -B tests/release_delivery_test.py`、[安装手册](../deploy/installation.md)。签名或来源不全时停止 |
| 构建和发布，需批准 | `build-release.sh`、`approved_wheels.py`、`release-manifest.py`、`release_identity.py` 绑定制品。`release_wheels.py`、`release_notices.py`、`release_bundle.py` 打包。`release_control.py`、`verify_candidate.py` 校验。`rebuild-nautilus.sh` 用于独立重编 | `python3 -B tests/release_gate_test.py`。`release-preview.py`、`release.sh` 管理版本记录，`release_observe.py`、`release_approval.py` 分别记录观察和核验授权。见[发版规则](release.md) |
| 双守护，可用 | `fertile` → `supervision.py::{runtime_settings,build_plan}`、`supervisor_rpc.py`。`systemd_units.py`、`systemd-service.sh`、`systemd_runtime.py` 读取同一进程清单。`runtime-root.sh` 与 Python 根解析一致 | `python3 -B tests/systemd.py`、`python3 -B tests/supervision_plan.py`。卷或身份漂移时先停服务核对单元和配置 |
| 旧部署维护，需配置 | `service_releases.py`、`hot_upgrade_cli.py`、`hot_upgrade.py`、`handoff_start.py` 管理受支持的指针切换。涉及卷、数据库或新安装时选择整栈维护 | `tests/hot_upgrade_recovery_test.py`、[恢复手册](../ops/ruler-runbook.md)。本轮新基线按整栈验证 |
| 数据保护，可用或需配置 | `data-guard.py`、`policy/` 和 `.githooks/` 审查公开内容。`backup.sh`、`restore.sh`、`backup.py`、`backup_job.py` 协调停写和快照。`backup_postgres.py`、`backup_wal.py` 核对一致性，`backup_crypt.py`、`backup_remote.py` 处理加密和异地恢复 | `python3 -B scripts/data-guard.py index`、`tests/backup_restore.py`、[备份边界](../ops/backup.md#数据与位置)。不要把独立研究根加入未核准备份 |
| 研究、Agent CLI 和全链路闭环，离线可用 | `research.py::command` 限定角色参数并提供统一 Agent CLI（`catalog`、`coverage`、`resolve`、`sample`、`factors`、`lineage`、`capacity`、`template`、`estimate`、`validate`、`submit`、`track`、`pause`、`cancel`、`results`、`reuse`、`rehearse-migration`）。`market_seats.py` 核对覆盖。`paper-report`、`paper_report.py`、`paper_analysis.py`、`paper_trial.py`、`soak_report.py` 汇总试验与观察 | `python3 -I -B scripts/research.py paper drill`、`python3 -B tests/e2e_closed_loop_acceptance.py`、`tests/paper_trial_test.py`。缺口和冲突保留为未知，先复核绑定与输入 |

## 跨仓消费者

- 行情交易从 `/dashboard`、`/workspace`、`/trading` 到 `/portfolio`、`/portfolio/risk`、`/options/flow`、`/options/exposure`。看板状态可匿名，账户、组合和受限行情使用 Web 权限。指标查 Finance `crates/finance-api/src/indicators/registry.rs` 和 `domain/strategy_indicators.py`。交易、分配、手续费与记账查 `minute_strategy.py`、`strategy_allocation.py`、`strategy_fee_search.py`、`accounting.py`。
- 量化研究从 `/research-library`、`/strategies?library=studies`、`/factors?view=screener` 到 `/backtests`、`/review-journal`。历史分区、已授权快照、研究目录和期权历史见[数据字典](research-operations.md)。日线研究在 `domain/daily_ridge.py` 和 `research_search.py`。搜索审计、区块抽样与多重试验核对见 `research_search_audit.py`、`research_search_statistics.py` 和[数学索引](https://github.com/viramoon/finance/blob/main/docs/math-index.md)。合成比较仅检验算法行为。
- 运维从 `/alerts`、`/calendar`、`/settings/integrations`、`/settings/notifications` 到 Web 授权、日志和 PostgreSQL。博客数据使用独立 `blog` schema。通知和研究条目的可见性均由实际请求权限决定。前端按钮和导航不授予后端权限。无独立前端生产进程。
- `finance/vendor/nautilus_trader` 仅作为递归固定的上游来源。上游版本与 Wheel 变更由 Finance 维护并审查，统一构建、摘要与复用规则见[构建](../deploy/build.md)。不在总仓修补 vendor 或手改生成物。

## 怎样判断改完了

先按[任务清单](research-operations.md#改动和交接清单)检查实际版本。`.github/workflows/docs-check.yml`、`data-policy.yml`、`python-static.yml` 分别覆盖文档、上传范围和脚本。`bootstrap-box.yml`、`supervisor.yml`、`healthwatch.yml`、`ibgateway.yml`、`recovery.yml` 验证环境、进程、巡检、网关和备份。`integration.yml` 负责[按版本阶段调度与汇总](ci.md)，日常执行轻量检查，版本 PR 和手动全量才执行跨仓集成。`release-validation.yml` 另走双模式与真实系统启动。`release.yml` 在获得独立授权后才处理签名和发布。CI 使用合成输入，不申请真实账户、私有 Drive、外部日历费用或交易权限。

进程重启回归同时核对 Supervisor 状态和新进程实际写出的 PID。热更恢复还需等到目标版本写入启动事件。两项检查都设有超时，避免旧一代状态导致误判。
