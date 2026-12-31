# 代码导出的接口快照

| 快照 | 生产者 | 直接消费者 |
| --- | --- | --- |
| [finance.openapi.json](finance.openapi.json) | finance-api 的 utoipa 导出命令 | web 的 OpenAPI Generator Rust 客户端，位于 `web/crates/finance-client` |
| [web.openapi.json](web.openapi.json) | web 的 utoipa 导出命令 | frontend 的 Hey API 客户端，位于 `frontend/src/api/generated` |

快照保留 gitlink 对应代码导出的原始字节。消费者分别保存输入快照和生产者的完整提交号，见 `web/openapi/finance.commit` 与 `frontend/openapi/web.commit`。Finance 的版本化市场协议位于子仓 `protocol/v1/`、`protocol/v2/` 和 `protocol/v3/`。v1 读流包含 WebSocket、SSE 和合成消息样例。浏览器 WebSocket 指令及运维 SSE 负载由 web 的 OpenAPI 导出。

Web 的 `GET /api/v1/research/library` 由生成的前端客户端读取，沿用研究管理员权限。来源为部署方的[私有研究资料库](../docs/configuration.md#研究与战绩)，表格内数值和标识均按文本保留。该功能没有新增 Finance 端点或数据库迁移。

部署控制器的热升级协议通过本机进程调用，定义了候选就绪、旧版回读、采集水位交接与回退证据。[热升级与本机接口](../deploy/hot-upgrade.md)

接口示例、生成快照及客户端测试输入适用 [四仓数据发布政策](../docs/data-policy.md)。行情 fixture 可复现并登记合成来源，CI 报告只发布获准公开的摘要。

## 1.1.1 的采集状态与研究反馈

相对 1.1.0，Finance 的 HTTP 快照与六份读流文件保持不变。Web 沿用原有路径和必填字段，增加以下响应值。升级时将 Web 与前端按[版本记录](../RELEASES.md)配套切换，避免旧客户端拒绝新增的枚举值。

- 持有者在「接口设置 → 生产机」查看「名录标的」时，`ProductionDetail.symbols_known` 为 `false` 表示数量未知。旧主机省略该字段且数量为零时也显示「未知」。只有数量已核实才显示零。组件与产品枚举均支持 `databento`，实际采集范围仍以[主机许可和回执](../ops/market-sources.md)为准。
- 策略实验室的交付反馈在 `LabMarketTransfer.coverage_unit` 为 `partition` 时按请求分区核对 `verified` 与 `required`。同一天可以有多个分区。频率新增 `event` 和 `mixed`。逐源核对计数和等待原因，不能据分区数推算已覆盖的交易日数。

数据库迁移终点仍为 `20261228000000`。回退时按[整套升级与回滚流程](../deploy/installation.md#升级故障恢复和回滚)保留升级后的数据与回执，恢复配套的服务和静态资源。

## 1.0.5 的接口兼容与换绑

[#256](https://github.com/viramoon/fertile/issues/256) 按 Finance → Web → 前端的顺序生成和验证。三项完整提交号见[版本记录](../RELEASES.md)。相对 1.0.4，Finance 和 Web 新增因子相关性读取，Web 另增策略实验室的账户策略与研究曲线读取。受管主机上的回测与复盘需要管理身份。期权权利金缺少计价证据时可能为空或缺省，不能按零值显示。定月期货按已核实的最后交易时刻结束分钟覆盖。

**旧客户端不能继续换绑。** Web 的 `POST /api/v1/execution/subaccounts/{account_id}/strategy-switch` 收紧了 `GatewayStrategySwitchRequest`。`begin`、`complete`、`abort` 都必须提交当前正整数 `binding_revision` 和完整的 `new_strategy`，包括策略标识、版本和摘要。完成或中止时须与待交接目标一致。缺字段的旧请求会被拒绝。遇到 `409 switch_state_changed_read_first` 时先重读详情，再由持有者确认，不能用新修订自动重试。完成或中止后复核修订和关闭状态，重新授权后才可启用执行。见[双通道核对](../ops/host-setup.md#双通道与执行账本的许可核对)。

**升级与回退。** 切换前断开旧写入客户端，停止两个通道的新增委托，核对未决订单、持仓和成交，单独备份受保护的子账户账本和审计记录。按[整套升级与回滚流程](../deploy/installation.md#升级故障恢复和回滚)切换同版服务和静态资源，刷新浏览器后再核对绑定。数据库迁移终点仍为 `20261228000000`。回退时保持停发，保留新旧账本并[单独对账](../ops/host-setup.md#维护和回退)，不要混用不同版本的写入端。停发不会撤单或平仓。

可在隔离环境用[账户交接演练](../tests/host_account_bridge.py)验证双通道，再核对 [Web 换绑测试](https://github.com/viramoon/web/blob/1adf01b8012391c1c338da0e775df93ebb799a2d/src/w1_http_tests/strategy_lab/account_strategies.rs)和客户端重生成检查。

## 分布式研究计划

[研究工作台](../docs/distributed-research.md)复用 Web 管理员会话及 `strategy_research` 权限。客户端只访问同源 Web，Web 通过生成的 Rust 客户端调用 Finance。两份快照仅公开 `GET /api/v1/research/plans` 读取计划。返回的 `StudyIndex` 包含版本、动作及对应修订的进度。缺少进度不能推断任务完成。数值报告保留精确十进制文本。

[Drive 研究任务](../docs/research-workflow.md#drive-研究任务)从获准的输入目录进入。预览、登记和控制写入端点已移除。旧客户端收到 404 或 405 时须停止提交，不能回退至其他写入口。日线与事件证据、矩阵任务的算力、目录和血缘仍可按原权限读取。只读研究资料、日线回测与 Paper 分钟策略保留各自的接口。

[隔离验收](../tests/research_acceptance.py)使用独立的合成历史记录，核对命令行、Finance、Web 和浏览器读回的摘要与报告，验证旧写入口已关闭。比对语义时展开 OpenAPI 引用，生成检查仍核对原始字节。生产者提交号及快照按下方流程核验。

## Paper 分钟策略

Finance 和 Web 各新增四个操作。浏览器经 Web 管理员会话和 `strategy_research` 权限访问，写请求遵循同源和 CSRF 检查。日线策略库及回测接口保持原契约。

| 操作 | 成功时返回 |
| --- | --- |
| `POST /api/v1/paper-strategies/validate` | 规范 JSON 字符串和元数据，不写库 |
| `POST /api/v1/paper-strategies` | 本机登记的版本元数据 |
| `GET /api/v1/paper-strategies` | 本机版本清单，不含正文 |
| `GET /api/v1/paper-strategies/{id}/versions/{version}` | 指定版本的规范 JSON 字符串和元数据 |

两个 POST 使用 `StrategyDocument`，只接收字符串 `format` 和 `content`，解码后正文最多 32 KiB。`content_sha256` 按规范字符串的 UTF-8 字节计算，不含尾换行。金额保持十进制字符串。同一 ID 和版本只能对应一份内容。登记超时或冲突时，先回查该版本并核对摘要。读取返回 409 时暂停登记并排查本机库，禁止据此判定版本不存在。

`verified_at_ms` 仅表示上次成功核验的 Unix 毫秒，可以为空。升级时先核对三个组件和快照，再按[私有分钟策略同步](../docs/configuration.md#私有分钟策略同步)核对默认只读拉取的回执。登记或同步不会启动交易。试跑使用[明确固定的计划](../ops/paper-trial.md#固定计划)。回退到不支持此库的版本前，先停同步、核对未决和持仓，保留私有目录及原账本。

## 市场雷达和持仓量

当日候选与线路、按日翻页的大单、两日公布 OI 使用 `/api/v1/market/radar`、`/api/v1/market/radar/alerts`、`/api/v1/market/radar/interest`。独立的 IBKR OPRA 接收时间轴使用 `/api/v1/options/open-interest`。web 要求管理员行情权限，保留十进制字符串与缺测信息。按[配置说明](../docs/configuration.md#市场雷达)验收。T3c 在临时 PostgreSQL 和真实服务二进制上追加[合成日线用例](../tests/t3c_radar.py)，检查权限、错误参数、关闭的网络来源和候选可用性。

[期权热力图](../ops/option-history.md)复用管理员只读网关，新增 `/api/v1/market/radar/heatmap`、`/api/v1/market/radar/prints` 和 `/api/v1/market/radar/reconciliation`。按实际根、纽约交易日、到期日、千分位行权价及 Call/Put 定位。大额数量、序号、金额和纳秒时刻通过精确文本传递。查询不发起补录。web 契约共享等价的参数和响应组件，省略可选查询参数的默认 `required: false`。

[分钟覆盖](../ops/minute-coverage.md)使用 `GET /api/v1/market/radar/coverage`。底层按 IBKR 代码查询，期权另带 `expiry`、`strike` 和 `right`，根代码保留在 `symbol`。按纽约日期提供 `start` 和 `end`，最多 93 个自然日。每个交易日从 `start_minute` 开始，每个字符表示一分钟。可加 `detail` 查看指定日实收的价格和数量，均用精确文本传输。只有授权匹配时才能读取对应的本机账本，页面访问不会发起补采。覆盖状态区分未返回、零成交、休市、盘中待复核、归档和独立种子，不能由 OI 推断成交记录。

## 验证

检出 fertile 对应的子模块，使用锁定的 Rust（含 rustfmt）、Node 和 pnpm，准备 JDK 17 或更高版本（含 `javac`）、`unzip`、`patch` 和 `flock`。T3a 回归使用 Python 3 和 `PyYAML==6.0.3`。Integration 通过 `scripts/setup-supervisor.sh` 安装锁定依赖，文档门禁的子进程从同一虚拟环境的解释器路径启动。在仓库根目录运行下列命令。

```sh
git submodule update --init --recursive
bash scripts/contract-diff.sh --check-integration-pins
pnpm --dir frontend install --frozen-lockfile
bash scripts/contract-diff.sh
bash tests/contract-drift.sh
python3 -B tests/t3a_contract_test.py
python3 -B tests/t3c_contract_test.py
```

完整漂移演练会将已安装的前端依赖复制到临时克隆，文件系统支持时使用写时复制。请为临时目录预留一份 `node_modules` 的空间。演练前后会比对原工作区的依赖链接，避免临时目录清理后浏览器和生成器失效。仅运行 `--pins-only` 无需安装前端依赖。

检查将三个子模块的 HEAD 与 fertile 的 Git 索引逐一核对，从锁定提交的临时 Git 归档重新导出两份 OpenAPI，再与快照逐字节比对。消费方记载的提交允许是同树 squash 前提交。若记载的是生产者 gitlink 的祖先，两份独立导出的 HTTP OpenAPI 必须逐字节一致。Finance 祖先还必须有相同的版本化协议文件，两边都重新导出并比对 v1 读流产物。两个消费方继续用原有生成器按各自输入验证客户端。导出使用 `CARGO_TARGET_DIR` 下的独立 `contract-exports` 缓存，持锁按顺序解包，解包时刷新源码时间戳，确保 Cargo 能识别不同提交的源码。依赖已经缓存时可通过 `CARGO_NET_OFFLINE=true` 离线运行。已有固定版本的 OpenAPI Generator JAR 时，可设置 `OPENAPI_GENERATOR_JAR`，web 仍会校验 SHA256。

T3b 起，`--check-pins` 要求两份消费方提交文件精确等于生产者 gitlink。`--check-integration-pins` 要求提交文件来自消费方锁定提交，且记录的生产者提交等于 gitlink 或是其祖先。祖先情形下，finance 的版本化 `protocol/` 及 web 的 `openapi/web.openapi.json` 必须与对应 gitlink 一致。两项预检均逐字节比对两份总仓 HTTP 快照与对应的子仓副本，以及 web 所存的六份 finance v1 读流文件与锁定生产者。L1b 升级 finance gitlink 后，web 继续使用此前生成的同契约客户端。

CI 在同一作业继续执行完整导出和生成检查。若祖先和新 gitlink 对应不同源码树，完整检查会从两个修订分别重新导出 HTTP OpenAPI，验证二者字节一致。Finance 还会从两个修订分别导出并验证 v1 读流。完整检查同时校验快照和两个生成客户端。子仓 main 的历史归属由提交检查另行验证。[子仓提交检查](../docs/release.md#验证固定提交)

完整演练还会执行 `bash tests/client-export-cache.sh`。Web 和前端各自复用同一个 Cargo 目标目录，按 A、B、A 顺序归档两个时间戳相同的历史提交。每轮都要实际运行仅依赖 Rust 标准库的合成导出器，核对修订标记和退出码 42，在写入客户端前结束。

每个合成提交都包含对应修订的市场名称输入。新版 Web 从 Finance 归档运行 Python 3 合成导出脚本。新版前端从 Web 归档读取名称 JSON，临时目录里的 `pnpm` 只接受指定的 Prettier 格式化命令，逐字节核对合成输入后原样输出。旧版生成器仍走原来的导出路径。缓存测试可单独离线运行，完整契约检查仍使用真实工具链。

负向演练在一次性克隆中分别改动快照格式、生产者提交号、Rust 和 TypeScript 生成代码及版本化读流文件。生产者提交号用例覆盖缺失提交、无祖先关系、未提交的消费方标记和祖先契约字节变化。只运行依赖 Git 的指针用例时，可使用 `bash tests/contract-drift.sh --pins-only`。W4 过渡条件只接受此前核对的固定提交组合。锁定 W6 时，演练还会切换至仍使用 W2a 快照的 U5 gitlink，核对契约检查拒绝该组合。

### 上线前组件验收（#104、#106、#110）

本轮锁定 finance `299bdd1`、web `0b19f9d`、frontend `e81ead4`。#110 将 finance 从 `78d5956` 更新到包含离线研究入口的提交。#106 仅将 #104 中的前端 `381bac1` 更新至 `e81ead4`。相对 #84 固定的 `643e57d`、`5c45707`、`cf0cf50`，两份 OpenAPI 快照、六份 v1 读流文件、生成客户端和数据库迁移终点保持不变。行情心跳使用 WebSocket 控制帧，浏览器沿用原有订阅指令。

- finance 按同一数据根读取投影，核对分区和 WAL 位置。采集器会在写入进程退出时撤销就绪状态。回测队列和模拟执行恢复时分别核对租约及已提交的执行记录。
- web 约束数据库等待，回收失联的行情与事件流订阅，并在邮件回执写回中断时复核原投递尝试。
- frontend 在会话切换时撤销旧请求，按纳秒区间匹配成交，普通报价更新复用现有标记。行情目录复验时，若标的、周期、授权分区和历史数据保持不变，主图保留已选 K 线和成交读数。撤销授权或移除标的时清空原有历史。

固定组件不会自动启动独立执行进程或启用券商连接。部署依赖与隔离验收见[行情投影与推送验收](../docs/release.md#行情投影与推送验收)。

相对 web `507e494`，新增管理员的 `GET /api/v1/system/dependencies`，以及 `ConnectionCheck`、`Dependency`、`DependencyHealth`、`DependencyProbeState`、`ProbeMethod` 五个模型。`Alert` 增加可选的 `incident_active` 与 `silenced_until`，`Rule` 增加可选的 `silenced_until`。原有路径和必填字段保持兼容。客户端来源分别为 finance `2801eec` 和 web `d706885`，按祖先提交和锁定提交独立导出核对。[升级与恢复](../docs/release.md#告警与回测组件升级)

### 分批指针验收

默认仍要求 `Closes #<号>` 和测试结果。仅本仓库向默认分支提交的 `-gitlink` 结尾分支，可按合并检出第一父提交已审查的 `.github/gitlink-approval.json` 单独引用父项。清单用 `branch` 指定确切分支，`label` 标识批次，`issue` 指定父项编号，`module` 指定子仓，`old` 和 `new` 记录完整的旧、新提交 SHA，`paths` 列出可一同变更的普通文件路径。当前没有生效的清单。PR 自带的清单不能授权本次变更。

[文档检查](../scripts/check_docs_pr.py)核实事件基准与第一父提交一致，gitlink 前后模式均为 `160000` 且旧、新指针精确匹配。获准批次必须单独一行写 `Refs #<父项号>`，不得使用关闭 issue 的关键字，仍须填写测试结果。更新目标位于子仓主线及集成验收的要求保持不变。

### W17 指针更新

W17 将 web 的 finance 客户端按路由组隔离熔断状态，继续使用既有 HTTP 与读流契约。fertile 在 `issue-44-web-w17-gitlink` 更新 web gitlink 并运行上述集成验证。PR 使用 `Refs #44`，端到端验收继续由 #44 跟踪。当时文档门禁从 GitHub 提供的 PR 基准比较合并候选，只接受 `87283ffa99ad36d1d57bdd44867741bc23eab247` 到 `9bab40608606489b3ef2ffaaab05e496d2fc3f3d` 的 web gitlink 变更及本次门禁、回归和文档更新。[隔离回归](../tests/t3a_contract_test.py)保留这组历史指针和路径。[W17](https://github.com/viramoon/web/pull/58) · [端到端验收](https://github.com/viramoon/fertile/issues/44)

### T7 回测提交与匿名续页

隔离验收经 web 的 `POST /api/v1/strategies/validate`、`POST /api/v1/strategies` 和版本详情选中已登记的策略。以 `Idempotency-Key` 调用 `POST /api/v1/backtests`，核对快照发布前的 `422 no_data` 和发布后的 `202`。通过 `/api/v1/backtests/by-key` 找回作业 ID，在详情核对选中版本、策略哈希、快照哈希和模拟结果。

匿名 `GET /api/v1/backtests?limit=1` 的下一页传回 `next_cursor`。非空游标为本页最后一个公开作业的整数 ID。私有作业间隔超过 100 条时仍须取全公开作业，只有私有尾部时游标为 `null`。匿名读取私有作业详情返回 `404 job_not_found`。这项验收复用现有 HTTP 契约及版本化流协议。[T7 隔离运行命令](../ops/ruler-runbook.md#v1-t7-隔离合成回放验收)

### T3c 第 3 批

F15 新增 `GET/PUT /api/v1/market/subscriptions/demand`。finance 按完整 F1 标的注册表校验需求，已启用的所有者在进程内接收去重后的自选与深度 focus。W15 先保存 web 选择，再向 finance 转发完整需求。成功响应以 `X-Finance-Subscription-State` 标明关闭或接收状态。转发出错时，web 保留已保存的选择，frontend 回读当前状态。[finance HTTP 契约](https://github.com/viramoon/finance/blob/e1c77c8abe12969247817a266c3bdbd3f3efcb87/docs/api.md#行情订阅需求) · [web W15 契约](https://github.com/viramoon/web/blob/87283ffa99ad36d1d57bdd44867741bc23eab247/docs/api.md#w15-订阅需求转发)

F16 与 W16 在各自 HTTP OpenAPI 中新增三条期权观察 GET 路径，分别是 `/api/v1/options/flow/ws`、`/api/v1/options/flow/sse` 和 `/api/v1/options/flow/snapshot`。web 按管理员会话或 bearer 保护请求，保留来源、许可、覆盖和精确十进制数据。SSE 客户端可用不透明 `Last-Event-ID` 续传。收到 `reset_required` 时，U11 关闭流，使用同合约的快照及新游标恢复。W9 历史核验继续使用已有 REST 路径。[web W16 契约](https://github.com/viramoon/web/blob/87283ffa99ad36d1d57bdd44867741bc23eab247/docs/api.md#w16-期权流推送与续传) · [frontend 契约差异](https://github.com/viramoon/frontend/blob/92ca1e06e34d0236dcdb4e0e887e92ab2d058acc/src/api/README.md#第-3-批契约差异)

新增的 `protocol/v1/option-flow-ws.schema.json`、`protocol/v1/option-flow-sse.schema.json` 和 `protocol/v1/option-flow-stream-examples.json` 由 finance 的读流导出流程生成，web 持有带 `finance.` 前缀的对应副本。原市场 WS、行情状态 SSE 与合成回放的三份 1.0 产物保持字节一致。U8 的预算与 U9 的主动静默复用现有 HTTP 路由。[finance 消息格式](https://github.com/viramoon/finance/blob/e1c77c8abe12969247817a266c3bdbd3f3efcb87/docs/market-protocol.md#期权流观察的-ws-与-sse-消息) · [T3c 验收范围](../docs/v1-integration.md#t3c-第-3-批)

### T3b（#54）第 2 批

finance 新增 F10b 的策略版本、因子详情、回测取消与 worker 状态、决策信号；F14 增加回测列表可见范围。F10c 加入 Binance profile 状态、Nasdaq 场所深度、订阅预算和覆盖、期权链、敞口与期权历史批次。F10d 增加 OPRA 观察与历史核验读取。[finance HTTP 契约](https://github.com/viramoon/finance/blob/86dcc8604b6881d648418a25e6cd13c24d4a9b01/docs/api.md)

web 新增 W2b 的策略校验、登记与版本查询以及因子评价读接口；配置回测沿用原提交路径，匿名列表与详情仅展示公开历史作业。W8 提供场所深度、期权链、敞口与期权历史等读取，W9 增加观察和核验专用路径。读取已接入的行情结果须经过管理员和相应产品展示许可校验。U7 依据这些响应更新策略、回测、因子和期权页面，保留原回测深链及无损整数游标。[web HTTP 契约](https://github.com/viramoon/web/blob/fcfda737d5152518d1d77cd55a5287c7185f3fb7/docs/api.md) · [frontend 契约差异](https://github.com/viramoon/frontend/blob/731d73dfaa10e726ee60e152c3b93f591c78728f/src/api/README.md#第-2-批契约差异)

finance 新增 `protocol/v3/event.schema.json`、`protocol/v3/capability.schema.json` 和 `protocol/v3/examples.json`，描述 `option_history_trade` 和 `option_history_quote` 历史证据及固定合成样例。上游 finance 的 WAL REST 可读 3.0 记录。web 的通用 WAL 和投影 REST 继续接收 1.0、2.0，收到 3.0 事件返回 `502 finance_invalid_response`。浏览器经 W9 专用 REST 读取核验证据，市场 WebSocket 仍发 1.0 帧，finance 原 v1 读流的两份 schema 和合成样例沿用相同字节。[finance 市场协议](https://github.com/viramoon/finance/blob/86dcc8604b6881d648418a25e6cd13c24d4a9b01/docs/market-protocol.md#v30-期权历史证据) · [T3b 验收范围](../docs/v1-integration.md#t3b-第-2-批)

### T3a（#53）首批记录

W6 `6e5fd80a56c3ab2fd0634fd69ecec3b7315dcd06` 的 `openapi/finance.commit` 精确匹配 finance `fc5e153e9727181f5748659c0610b2fbc2b49769`。finance 新增 F6 bars 与 indicators 路径，F4 在 v2 事件与能力 schema 中加入 `funding_rate`、`open_interest` 和相关控制帧。W6 保存同一 finance 提交导出的三份 1.0 读流产物。F12 独立测试目录由总仓锁定的 finance gitlink 归档创建。

前端 U6 `dda817d41cd9b66d75a49b70946ca38790e2fe7b` 的 `openapi/web.commit` 精确匹配 W6 `6e5fd80a56c3ab2fd0634fd69ecec3b7315dcd06`。`frontend/openapi/web.openapi.json` 与 W6 生产者快照及总仓快照逐字节一致。U6 重新生成客户端，恢复适配器直接使用 `QualityGapsPage`，系统页从覆盖项读取 `QualityWatermarks`。与 W2a 相比，W6 导出的差异涉及 `Event`、`Message`、`FundingRate`、`OpenInterest` 与质量水位组件。

W6 将 `/api/v1/quality/gaps` 使用的水位和源序号组件分别导出为 `QualityWatermarks` 和 `QualitySourceObservation`。质量接口水位字段为 `local_durable`、`projected`、`remote_verified`、`source_latest`。`/api/v1/market/watermarks` 沿用 finance 的 `MarketWatermarks` 和 `SourceObservation`。总仓测试检查质量响应结构，子仓 `quality_publish` 使用合成输入验证发布及读取路径。[T3a 验收范围](../docs/v1-integration.md#t3a-首批验收)

### 集成 CI 的生成器下载

[跨仓集成工作流](../.github/workflows/integration.yml)从锁定的 web 生成脚本读取 Maven Central 下载地址、版本和 SHA-256，以 `fertile-openapi-generator-<版本>-<SHA-256>` 精确匹配 Actions 缓存。缓存路径只包含 runner 临时目录里的单个公开 JAR。命中时在本地校验 JAR，无需访问 Maven Central。校验失败会停止作业，遇到损坏的缓存可删除对应键后重跑。

未命中时以 1、2、4 秒退避重试 HTTP 429、408、5xx 和常见网络故障，共最多四次尝试。每次连接最多等待 10 秒，单次下载最多 60 秒。下载先写入临时文件，通过 SHA-256 校验后才移入缓存路径并保存。后续契约检查和漂移演练共享 `OPENAPI_GENERATOR_JAR`，web 生成脚本仍执行自己的 SHA-256 校验。

## 更新

1. 生产者完成接口变更并提交。通过 web 的 `scripts/gen-finance-client.sh from-finance` 或 frontend 的 `scripts/gen-web-client.sh from-web` 引入对应生产者的提交，审查生成差异并测试消费者。直接运行这两个子仓归档生成命令时，为不同生产者提交指定独立的 `CARGO_TARGET_DIR`，避免归档的原始时间戳导致 Cargo 复用另一提交的制品。
2. 将新提交推送各自仓库，在 fertile 检出并暂存对应 gitlink。以 `bash scripts/contract-diff.sh --write` 从锁定的代码重新生成本目录两份快照。脚本会先验证消费方输入与生成代码，再写入两份输出。
3. 重跑契约检查，将两个子模块之间的接口变更、对应测试结果及升级影响写入集成 PR。快照与客户端均通过各自生成流程更新。

跨 HTTP 的价格、数量、金额使用精确类型与明确的序列化格式。评审应区分新增、兼容变更和破坏性变更。删除字段或改变字段类型、必填性时，需要关联 issue、生产者与消费者的发布顺序、兼容窗口、回滚方案及验收证据。跨仓依赖需要协调时由 CTO bot 拆为关联 issue。快照随 fertile 版本一起发布。
