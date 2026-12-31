# 从资料到可复核报告

从[四仓地图](agent-map.md)选入口，按[数据字典](research-operations.md)核对数据版本、使用目的和故障类型。先跑合成例子，再为每条实际输入核对展示、派生、跨机、留出和保存授权。研究结论不会更改历史卡、审批状态或交易权限。

## 开发研究和交接

Agent 仓独立锁定工作流。按[任务加载](https://github.com/viramoon/agent/blob/c32df9045cc0d4d920ff4d753f3376344de1efd1/deploy/task-loading.md)选 `research` 角色。新课题锁定启动时最新的主线提交，续做保留原锁。与本版本联测的[研究指引](https://github.com/viramoon/agent/blob/c32df9045cc0d4d920ff4d753f3376344de1efd1/workflows/research-ideas.md)来自 `c32df9045cc0d4d920ff4d753f3376344de1efd1`。Finance 提供[数据、试验和模型工具](https://github.com/viramoon/finance/blob/b48ae483fa5b8e783d5c535ebfa7ffa16b381ca7/docs/unified-research.md)。旧安装没有对应包时，启动脚本会拒绝操作，不能借用另一个工作区的模块。

| 要做的事 | 由谁负责 | 检查点 |
| --- | --- | --- |
| 找到能证伪的问题 | Agent 查相关文档和已有轮次，网页只提供思路 | 声明预期、反例、数据域和试验预算 |
| 启动检查 | 用 [Agent 启动工具](https://github.com/viramoon/agent/blob/c32df9045cc0d4d920ff4d753f3376344de1efd1/scripts/research_start.py)核对已有角色锁和私有开发镜像 | 缺镜像、缺索引、无可列对象和校验失败分别返回下一步。缺少指定行情时[声明需求并恢复](#按需补采与恢复)，选定对象后用 `--audit` 复验 |
| 读取内部数据 | 操作者提供限定到 `research/development/` 的开发镜像，Agent 用 `ws.datasets()`、`ws.source` 和 `ws.audit` | 主次源清洗、实际收录、授权、交易日历和版本。扫描量、区间行数、可评分数分别核对 |
| 计算与复盘 | 用 `ws.test(idea)` 组合指标、策略和评估，只补必要的中间函数 | 读五组、收益曲线、风险、入场次数、分段与同日配对。每轮用 `review` 填发现、反例、框架和数据反馈及下一步 |
| 考察模型 | `ws.plan_neural`、`ws.test_neural` 负责训练和基准。`ws.replay_neural` 复用冻结参数。`ws.forecast` 可作中间变量 | 对照相同信号日与结算日。单独判断误差、交易和成本，空仓须指出。模型可用于打分、调仓、否决或特征，不向浏览器发送权重 |
| 交接研究证据 | 用[逐轮交接](https://github.com/viramoon/agent/blob/c32df9045cc0d4d920ff4d753f3376344de1efd1/docs/strategy-drive.md#逐轮交接)向主机提供审核后的摘要 | 研究端保留私有派生路径。主机独立核对版本、许可和父轮次。管理员可在策略实验室查阅证据和反馈 |
| 复跑策略 | 操作者经审核投影结构化目录并绑定数据，Web 管理员在同一范围加载参数、修改并重新回测 | 禁止直接执行研究函数。已审核的版本、程序和范围才可复跑。确认信号、绑定交易和启动执行各自授权 |

做策略对照时用 `Evaluation.focus` 预先指定主方案，调用 `result.cost_table()` 检查不同单边费率下的同日净差、区间和极端日影响。跨轮先核对数据版本、时钟和结算日，再看 `result.metrics["paired"]`。命名方案按名称和有序因子匹配，新增、移除或因子顺序变化会列入 `skipped`。需要比较不同名称时用 `result.compare(主方案, 对照, other=上一轮结果)`。每轮分别记录工具与数据的实际检查、问题影响和下一步。若任一项阻断，不得保留该轮方案。

在本机用当前安装的固定解释器运行。`FERTILE_LAB_ROOT` 指向当前身份独占的绝对运行目录。研究者不能改写生产的选择、模型、审批文件或执行授权。

```sh
LAB="$FERTILE_ROOT/current/fertile/scripts/strategy-lab-python"
"$LAB" -I -B -m fertile_finance.runtime.unified --root "$FERTILE_LAB_ROOT" datasets
"$LAB" -I -B -m fertile_finance.runtime.unified --root "$FERTILE_LAB_ROOT" recoverable
"$LAB" -I -B -m fertile_finance.runtime.unified --root "$FERTILE_LAB_ROOT" study "$STUDY_ID"
```

`receive-round`、`bind` 和 `extend` 都要求逐次传入 `--approved-sha256`。接收研究结论不会安装策略或启用交易。旧版目录和本机面板仍可读，新绑定从批准的数据域重建计算。只允许向后追加相同前缀和价格口径的行情。重绑后需要重新选择参数。原始价格、完整中间序列和权重不会逐份复制进目录 JSON。

在没有 `catalog.json` 的接收机上，可先用同一入口的 `studies` 核对获准轮次。全新接收根的 `scope` 为空，不会因此创建绑定或启用执行。配套的策略实验室研究页允许管理员只读查看这些记录。目录恢复后还要核对数据域、策略和因子版本，符合条件才能载入参数。不要创建空目录文件或扩大行情展示许可来恢复阅读。

小规模开发优先在本机执行。超过资源预算时先评估缩小范围，再确认跨机与托管许可。需要实际托管时走下一节。授权本机代跑用[模拟流程](hosted-neural.md)，与托管回执明确分开。不要用模拟结果申请真实交易。

联测用 `"$FERTILE_ROOT/current/runtime/venv/bin/python" -I -B tests/research_unified.py --release "$FERTILE_ROOT/current"`。当前检出和已安装的 Finance 版本须匹配，使用临时合成数据。检查发布版的导入、一次试算、按摘要重试、管理员读回与默认禁用信号。配套版本还核对[基准展示许可与输入失效](research-operations.md#策略净值可读买入持有基准缺失)。只给合成正例的主源授予展示许可，禁止为通过验收修改真实数据的许可。

## 目录与开发试验

使用前对照本机工作流锁、Finance 包和接收端版本。以下扩展需要配套的 [Agent 目录工具](https://github.com/viramoon/agent/blob/c32df9045cc0d4d920ff4d753f3376344de1efd1/docs/strategy-drive.md)、[Finance SDK](https://github.com/viramoon/finance/blob/b48ae483fa5b8e783d5c535ebfa7ffa16b381ca7/docs/unified-research.md) 与[持有者研究视图](configuration.md#持有者研究视图)。未升级时保留原有操作，旧版读者继续使用兼容投影。总仓普通改动不会更新安装或发布指针。

| 在哪里查 | 能确认什么 | 不能据此推断什么 |
| --- | --- | --- |
| 获准的原始文档、表格与历史附件 | 来源、修订、原文和授权范围。保留原件，另行验证摘要 | 已清洗行情、可用特征、策略绩效 |
| Agent 的 `registry/catalog/strategy-lab.v2.json` | 按需列举、读取定义和邻接关系。固定索引摘要和活动版本，多版本分别登记 | 索引不能代替原件。只有明确缺少 v2 且未要求 v2 时才可读同目录 v1，损坏或无权必须停下 |
| 本机 `catalog.json` | 已核准活动对象的兼容投影。版本切换后复核本机绑定 | 研究附表、模型权重、控制开关与执行权不会随投影导入 |
| 开发区 `ws.datasets()` 与 `ws.audit` | 按域、版本、摘要、标的、频率、清洗凭据与决策时钟复核切片 | 缺口、留出和未授权来源不能用目录条目补齐 |

1. 在开发机为每个输入单独调用 `ws.source`，限制日期。先用 `ws.estimate_mirror` 核对传输量和扫描量，再按预算调用 `ws.mirror(..., require_cleaning=True)`。将多源版本和可见时刻固定在同一轮。只用决策当时可见的数据，不前移实收时间。
2. 用 `Idea` 声明主次源和假设，`indicator` 或 `expression` 组合因子，纯 Python `Step` 仅本机使用。`Evaluation.horizons` 可选 2、7、13、37 等观察期限，`holding_bars` 单独定义持仓长度，可逐策略覆盖。若安装版本支持 `Search`，先固定方法、种子、目标与预算，只用训练段选参数，单独报告验证期、成本和反例。
3. 第 21 行可以保留。121 行附表的阅读预览最多 120 行、10 列，完整结果在私有工作区重新打开 `ws.study(id).result()`，用 `result.appendix(0, offset=120, limit=1)` 查第 121 行。核对 `metrics["presentation"]` 中的裁剪、遗漏和失败。预览范围与曲线点数分别核对。
4. 复盘后按 `export-round` 的交接摘要审核，接收端把该对象放入 `study-inbox/<摘要>.json`，用 `receive-round --approved-sha256` 独立复验。`plan_digests` 和 `transfer_requests` 只关联已有计算和补数。多策略超出单页预算时，可对含 `curve_digest` 的试验单独用 `ws.export_curve(id, number, trial)` 导出，经独立批准后在目标机用 `ws.receive_curve(sha256)` 核验。`trial` 从零计。未收到该项时只能读该轮已批准的摘要。
5. 保留方案后，兼容的单源日线策略沿用 `include-recipe` 与绑定审批。多源或自定义持仓的声明式候选使用 `research-replay.v1`，经批准将固定输入及 `compiled/<摘要>.json` 交给另一私有工作区，用 `ws.replay_candidate` 独立复算。目录 `include-replay` 仅登记研究引用。不可将回调、复算文件或计算状态直接转为活动策略。满足条件的声明可另行申请[账户审批](#从复算到可绑定版本)。

## 从复算到可绑定版本

只有配套账户模式提供以下路径。先在目标机核对 `compiled/<摘要>.json` 的真实字节、所有获准输入和回测证明。支持 `replay-candidate` 的发行版可在私有工作区运行以下命令。`CANDIDATE_SHA` 为操作者已审核的完整小写 SHA-256。

~~~sh
"$LAB" -I -B -m fertile_finance.runtime.unified --root "$FERTILE_LAB_ROOT" replay-candidate --approved-sha256 "$CANDIDATE_SHA"
~~~

复算成功后核对 `replayed/<摘要>.json` 回执，分别查看 `eligible_for_approval` 和 `reason`。公开时钟的假设可单独研究，生产审批要求真实收录时钟。缺少验证成交、验证指标、来源许可或合格接入时，保留研究材料并说明阻断。不得把多源、多日或分钟声明压成旧单日参数。

操作者按 [Finance 的批准与撤销说明](https://github.com/viramoon/finance/blob/b48ae483fa5b8e783d5c535ebfa7ffa16b381ca7/docs/subaccount-execution.md#从账户绑定运行)独立核准。持有者到[账户管理](../ops/host-setup.md#双通道与执行账本的许可核对)选择精确摘要。Paper 与 Live 使用同一目录和信号逻辑，分别核验账户开关、交易合约、行情用途、风控和通道许可。生产监听以账户绑定为准，不自动开通行情。复算、批准和绑定各自留痕，均不自动发单。

## 按需补采与恢复

研究端在[已授权的独立通道](configuration.md#独立行情请求与反馈)内使用配套 [Agent 启动工具](https://github.com/viramoon/agent/blob/c32df9045cc0d4d920ff4d753f3376344de1efd1/workflows/research-ideas.md#缺数自动投递与恢复)。锁定本轮工作流和 Finance 版本后，用完整标的、连续交易日期范围和 `1d` 或 `1m` 声明需求。普通只读清单检查不会下发计划。

```sh
start_research() {
  PYTHONPATH="$FINANCE_SRC/python" python3 -B "$AGENT_SRC/scripts/research_start.py" \
    --lock "$RESEARCH_LOCK" --root "$FERTILE_LAB_ROOT" "$@"
}
start_research --study "$STUDY" --instrument "$INSTRUMENT" --frequency 1m \
  --start "$START" --end "$END"
start_research --pending
start_research --resume "$TICKET" --wait-seconds 120
```

- 请求前先核对已清洗的开发区。同一工作区和通道的相同需求共享原编号。仅缺数时投递 `data_only`，不携带行情、研究代码、计算授权或下单指令。研究端记录返回的 `ticket` 为 `TICKET`。默认期限一天，优先级 1，不能因等待而重复投递。
- `waiting` 时先做独立课题、检验设计或反例核查。活跃会话可并发运行 `research_demand.continue_study`，复验通过后才执行本机回调。进程退出后按原锁和原工作区用 `--pending` 刷新，按原编号续做。过期或明确受阻须说明影响，核对原因后才考虑 `--renew`。
- `ready` 时按返回的 `source` 核对版本、许可、清洗摘要、逐交易日覆盖和时钟。分钟线或未赶上当时决策的日线仅可按 `observations_only` 做描述性核查。分钟线的下一开盘计数不适用。不要从网页、旧归档或留出区自行补数。越权、版本冲突和异常数据须停用并立即反馈。
- 阻断时和每轮结束时按[反馈交接](https://github.com/viramoon/agent/blob/c32df9045cc0d4d920ff4d753f3376344de1efd1/workflows/research-journal.md#反馈交接)区分框架与数据。保留观察、影响、复现方法、临时办法和下一步。结题说明结论与反例。待核查不能算通过，已续做不能证明问题已修复。默认只写本机，允许交接后仅传摘要。持有者在「策略实验室 → 研究反馈」查看进度和问题，已关联的 SDK 反馈可跳到对应轮次。

已安装 `Demand` 的 SDK 还可在 `Idea.data` 中显式声明待补来源，并向 `ws.test` 传入本机的 `requests`。未就绪时保留每一来源的票号，重开同一工作区与三个原通道后按票号恢复。普通缺失的域名不会触发补采。`observations_only` 仅用于事后关联或描述，不能推断当时能成交。等待同步时先核对回执和开发对象是否都到达，勿换票重投。

## 研究任务入口

**大规模托管计算只走 `research.v4` 的 Drive → Colab。** 外部 Agent 按[课题工作流](../AGENTS.md#研究从哪里开始以什么结题)锁定版本。一个课题可以没有计算或包含多次计算，每次用一份计划。续做沿用原锁。用完整计划摘要区分同一课题的各次结果。

**先核对安装的总仓提交和 Finance 指针。** 旧版 Finance `45b776a0` 尚无获准的生产托管计算程序，v4 新派单在预留和申请前阻断。即使 SDK 提示 `execute_plan` 或路由返回 `route_to_local_node_only`，也应记录阻断，禁止改派本机、常驻节点、旧任务包或手工控制端。

支持决策时钟的 Finance 可在 `scripts/research.py --workspace "$WORK" sample` 和 `template` 使用 `--clock public` 或 `--clock recorded`。前者按首次公开可见时点，后者还要等本地实收。按对象标识抽样可用 `--version` 锁定版本。分钟模板可显式指定 `--decision-delay-ns`，范围为 0 到 59,999,999,999 纳秒。此参数移动决策时点，不能提前数据可见时间。日线不加延迟。若合格样本不足，核对时钟、可见时间和样本区间，不能填充迟到的收盘价。托管计算仍须通过[独立准入](research-acceptance.md#v4-列计算准入与复核)。

| 来源和入口 | 谁执行、如何授权 | 如何确认结果与释放 |
| --- | --- | --- |
| `data_only` 纯数据 | 研究端声明需求，生产机快照作业复用原采集器 | 按[原编号复验](#按需补采与恢复)。无 Colab 会话与算力租约 |
| `research.v4` 本地计划 | Agent SDK 的 `controller` 用 `submit --mode publish` 登记。默认 `local_worker` 和显式 `hosted_colab` 均写本地工作区 | `published` 表示**已登记到本地队列**。用 [`track` 核对计划摘要](#增量研究快照统一-agent-cli-与并行算力闭环)。仅有本地登记时，Drive 投递未确认。未尝试的本地计划标为未计算，结果未核验 |
| `research.v4` 托管计划 | 仅获准发布者可另行投递 `execution_venue=hosted_colab` 的计划。[生产机隔离调度器](configuration.md#研究快照和生产机调度器)由 `FERTILE_ENABLE_RESEARCH_DISPATCHER` 独立控制，默认关闭。核对期限、许可、预算、主机健康、设备上限与租约 | 查单轮摘要的 `held_reasons`，结合 `run/research-dispatcher/dispatcher-status.json` 和 `colab_sessions.sqlite` 核对已有会话回收。策略允许的档位不证明实时库存。研究页缺少算力快照时库存未知 |
| `colab-task.v1` [旧 Drive 任务包](#drive-研究任务) | 原发布者的清单与载荷沿用专用 `research-in`。8091 的 `drive_colab_enabled` 只控制此协调器。按原账号、`approved_research_data`、逐来源托管许可及预算补数，依 `colab.hardware` 执行获准任务 | 按任务身份和清单原文摘要查 `research-out` 认领、输出和终态回执。按[原授权与控制记录](research-acceptance.md#谁可以做什么)查询、暂停或取消，确认专属会话释放，另以独立计量结算 |
| 原有 `research.v2`、`research.v3` 常驻任务 | 原节点沿用已有许可、任务锁和交换区接续。按[旧任务控制](research-acceptance.md#一次登记与恢复)查询、暂停或取消，原发布侧用 `sync --stops-only` 传播 | 按原请求摘要核对控制修订、远端确认和核验回执。未确认前保留原账本，不转为代码包或重新派发 |
| Finance 旧版单会话 `research_runner.py` | 仅核对原授权任务。`daily-ridge-v1` 控制端按计划选择设备，默认 CPU。只有 `run` 同时指定 `--allow-colab` 和 `--colab-account` 才可申请托管资源。真实快照另需 `--grant`，按原尝试次数和时长控制 | 用 `status` 查尝试及待处理记录，用 `verify` 独立复算。按[锁定版手册](https://github.com/viramoon/finance/blob/45b776a05f850c0abcea62c21ee3244b9173617a/docs/colab-research.md#旧控制端的-cli-启动和释放)核对释放 |

Web 与前端只读获准的研究进度。各入口隔离账号权限、账本与目录，即使目录同名也不能共用。统一准入登记不会代为投递或转移授权。远端状态缺证据时记为未知。旧入口仍可能运行，按原版本核实[对账与恢复](research-acceptance.md#一次登记与恢复)。新课题不安装或启用旧节点。

## 先选主机

| 场景 | 入口和完成条件 |
| --- | --- |
| 普通生产机 | Ubuntu 24.04 或 Debian 12 x86_64，按[安装手册](../deploy/installation.md)核对签名资产和所选提交。`sudo fertile doctor` 检查 replay、Web、Finance、SQLx 和实际进程。普通安装不生成管理员令牌 |
| 开发机 | `bash scripts/dev.sh doctor` 后按需执行 `bash scripts/dev.sh setup` 或 `bash scripts/dev.sh setup-finance`。按最后一行加载独立工具链 |
| 已有常驻研究机 | 只按原许可维护[旧实例](../deploy/research-service.md)。核对独立用户、持久根、批准的提交和专用 rclone。计算身份不能持有管理员令牌、主收件箱或留出 |

在开发机加载 Finance 环境后，从总仓根目录运行离线示例。

~~~bash
umask 077
python3 -I -B scripts/research.py demo
~~~

`demo` 在临时目录用合成数据验证发布方退出后的发现、四次接受和 CPU 留出复核，结果应为 `simulation`。不需要启动常驻服务或复制主机 `secrets`。此演练不验证 Drive 投递、Colab 实算或真实研究结论。

~~~mermaid
sequenceDiagram
    participant O as 运维
    participant I as 安装控制器
    participant U as 运行账户
    participant S as systemd
    O->>I: 帮助及离线主机预检
    I->>I: 核验签名候选或显式选择已审核源码
    I->>U: 同版解包或递归构建与双模式校验
    U->>U: 维护锁、停写、保存一致恢复点
    I->>S: 切换目标并启动
    S-->>I: SQLx、版本、进程和 replay 健康
    alt 中断或迁移失败
        I->>U: 读取事务，保留故障副本，恢复已核验快照
        I->>S: 复核上一健康版本和未完成任务
    end
~~~

首次安装没有旧实例可回退。已有实例按[升级与回滚](../deploy/installation.md)区分旧版接管、普通维护和手动对账。隔离验收复用 `tests/production-host.sh` 和 `tests/production-guest.sh`，仅在一次性 systemd 主机执行。

旧节点安装的隔离回归在两系统上另跑 `tests/production-timer.sh` 和 `tests/production_timer.py`。使用同一制品和独立无特权账户，先以合成信号保护业务，在用户计时器启动后核实未领取、未计费。重启后检查新用户管理器自行恢复原计时器。只解除合成保护，核对一次候选、一次计费、零留出，停用并核实记录仍在。信号和交换区使用本地替身。源码安装另验没有 Python 时的自举。前台启动及多角色接续由 `tests/research_service_acceptance.py` 独立核验。

## 采集与历史

~~~mermaid
sequenceDiagram
    participant C as 采集器
    participant D as 目录与 WAL
    participant A as Finance API
    participant W as Web
    participant F as 页面
    C->>D: 按来源写目录或追加市场事件
    D->>D: 获准投影器按提交水位生成索引
    A->>D: 校验来源、新鲜度和授权
    F->>W: 同源请求或授权订阅
    W->>A: HTTP 或流请求
    A-->>W: 读模型、缺口或不可用
    W-->>F: 展示来源和覆盖范围
~~~

离线示例从 `/dashboard` 或 `/market/coverage?market=replay` 开始，查看 `/api/v1/system/status`。回放、交易所历史、分钟补录和实收账本必须分开。`/api/v1/market/calendar/external` 的滚动候选只作提示，研究前必须核实原始发布和历史许可。受限接口拒绝访问时先查授权，禁止切到其他来源冒充成功。

## Drive 研究任务

本节仅供核对原有 `colab-task.v1` 实例。新课题见[研究任务入口](#研究任务入口)。先核对[协议路由、旧任务控制和准入](research-acceptance.md)。启用统一账本后必须取得本机独立授权。V1 在访问研究池前对照研究账号、三个 Drive 目录及每个请求来源的托管批准。没有额外托管权利的 IBKR 资料留在本人获准的本地环境。未完成的能力单独关闭，合成结果不参与排名。

在原 Google Drive 的专用 `research-in` 核对代码包。在生产机核对[目录、授权与负载信号](configuration.md#生产机-drive-研究调度)。未找到 Finance 协调器时显示 `waiting`，不会启动 Colab，原有行情采集、宏观导入和加密归档继续工作。

1. 上游发布不可变任务包。清单声明任务身份、所需来源、标的、交易日、频率、Colab 硬件与超时。研究载荷只在专用云端执行。只由一台生产机消费该入口。Finance 在本地持锁并按清单摘要、任务身份核对进度，重启先对账，同名异内容记冲突。
2. Finance 按 XNYS 交易日核对 `research-data`。已校验的云端分区直接复用。缺云端分区时，先查双副本 History 和本机分钟或期权账本。已有数据只补归档、导出和回读，无需再次请求供应商。行情价格、数量和成交量保留精确十进制，真实稀疏或无成交记录不补零。研究清洗、有效性判定和实验切分由外部研究端负责。
3. 双端均缺时，依原许可按来源登记异步需求。旧版把正股和指数列在 IBKR 下，不能据此恢复 IBKR 股票采集。期权历史只走 ThetaData，OPRA 仅预留给引擎复查。宏观资料独立在 Drive 维护。先检查主机新鲜信号，再检查对应来源的可用资源。IBKR 受 100 条行情线的安全余量、节流冷却、前台确认与写入积压约束。ThetaData 独立核对 Terminal、订阅档位和请求限制。在支持[统一历史调度](configuration.md#生产机历史请求调度)的组合中，高负载时常规和研究历史请求都会等待，实时订阅与时效性采集继续运行。
4. 所需分区均在研究盘校验通过后，Finance 先写本地会话锁和 `research-out` 认领，再申请 Colab。仅提交清单与小型研究载荷，行情由研究身份直接读取。回执与产出写入 `research-out`。完成、异常或超时后均须停止会话，重启先核对未回收记录与活动实例，确认归零后才可继续。

下文记录既有模板、收件箱和离线回归流程，用于维护旧记录与复现测试。旧交换区与上述三个文件夹及 v4 目录必须分开。

## 阅读与历史核对

~~~mermaid
sequenceDiagram
    participant A as 资料管理员
    participant P as 离线发布工具
    participant W as Web 研究区
    participant R as Finance 计划收件箱
    A->>P: 独立许可、结构化导出、区域和卡版本
    P->>P: 试算、加锁、原子发布、回读
    W->>P: 共享锁核验快照、读取凭据和历史
    W-->>A: 正文、原表、出处和数据缺口
    A->>W: 选择卡片，核对关联历史
    W->>R: GET /api/v1/research/plans
    R-->>W: 版本、修订、已核验结果与 Drive 进度
~~~

1. 逐父目录分页列出已获准原件，核对文件身份、标签或 gid、修订与范围。说明行、空行和表头按每个区域定义。显示精度和原始坐标留在阅读层。按[资料配置](configuration.md#研究与战绩)在发布目录执行 `--dry-run`、`--publish`、`--verify`。不执行 ZIP、HTML、单元格或文档指令。
2. 管理员在 `/research-library` 通过 `GET /api/v1/research/library` 查正文、引用、原表和缺口。检索正文后按节号与段号核对上下文。点击研究卡中的原表，按原表行号展开，核查日期、单位、编号、缺失值和完整精度。旧版单文件只用于阅读。
3. `study_ready` 反映当前派生许可与映射，任何值均不开放预填或写操作。核对原卡代号、版本、摘要、模板、成本、截止纳秒和核准映射。研究结论不改写原卡。
4. 在 `/strategies?library=studies` 通过 `GET /api/v1/research/plans` 查看任务、规范内容、修订和控制流水。日线与事件证据保留成本原文，矩阵任务核对分片、版本和计算回执。Drive 任务按清单摘要区分同名项。浏览器不导入、预览、登记或控制计划。
5. 从同一卡片「查看关联计划与报告」。核对报告摘要、有效观察、排除项、来源、开发、留出和代码版本，再从计划回到同版原表和原文。结束时「退出管理员会话」，返回页面应要求重新登录。

| 当前证据 | 读回结果 |
| --- | --- |
| 已有可用候选，尚无最终回执 | `running`。不能据此认定留出完成。 |
| 验证阶段没有任何可评分窗口，或最终回执中的有效留出观察为零 | `blocked/no_score`。查 `event_gaps.phase` 和排除原因，没有报告结论。 |
| 留出有有效观察但还不够一个冻结窗口 | 独立核验后可以是 `complete`。查看 `event_finding` 和有效观察数，`score` 为空，页面显示「观察不足，未评分」。 |
| 有效留出观察恰好满窗或更多 | 独立核验后查看 `event_finding.score` 及报告，不能由滚动评分推断独立显著性。 |

核对同一修订的 `cost_bps`、`event_finding.mean_net_return` 和 `score`，保留十进制原文和指数。以盘中方向为例，整窗费用只扣一次，费后严格为正才算命中。多笔收益接近抵消时，按[原始净额与入场价](https://github.com/viramoon/finance/blob/fb884f78814c2d2362ca8d9031cf48f31c73e371/docs/math-index.md#事件预测和修订)求均值，最后才舍入。对照 [Web 临界值样例](https://github.com/viramoon/web/blob/08c371c80fe62b7feacfbd463baa2e815d9eb181/docs/studies.md#复核费用临界值)与[页面读数](https://github.com/viramoon/frontend/blob/09361a33739f115e6c576013030bbaae465076fe/RUNBOOK.md#核对事件费用观察和结论)。真实事件中，评分或平均费后收益任一有值且非正，即构成反证。未评分时仍核对适用的净收益。遇到 `unresolved_mean` 时保留原尝试，不能填零或沿用旧报告。

更新七个事件模板共用的工作包后，按[同版重启和复核](https://github.com/viramoon/finance/blob/fb884f78814c2d2362ca8d9031cf48f31c73e371/docs/study-evidence.md#重启和复核)核对工作包摘要。请在获准查阅的私有原计划或原报告中读取 `plan.runner`，与同一版本的 `event_finding.code_sha256` 比较。摘要列表不提供 `plan.runner`。旧报告保留原始字节和原判定。需要重算时重新核准输入、许可和未揭示的独立留出，编译快照并登记新版本。

## 从获准原表到独立报告

1. 按[资料手册](https://github.com/viramoon/web/blob/main/docs/library.md)为每个数据区域核实派生许可。由资料管理员用制品中的 `web/scripts/research_library.py --typed MANIFEST OUTPUT --policy POLICY` 向新私有文件导出。对照 `library-values.v1` 的版本、适用期、修订、区域、列定义和原行号。展示许可不能替代派生许可。
2. 按[模板与投影规则](https://github.com/viramoon/finance/blob/main/docs/study-evidence.md)建立受控记录，保留来源修订和原行定位。只采用可核实的事前时点、对照和结算证据。缺项先登记缺口，禁止猜测公布时间、补造结算或从卡片文字执行公式。
3. 用同版 `scripts/research.py` 执行 `review-input --spec SPEC --records RECORDS --input-sha256 HASH`。`SPEC` 是内层规范文本，`HASH` 来自独立核对的输入字节。审核人核对设计、行数、期限和许可证后方可批准 `projection-grant.v1`。全零快照只作离线编译占位。按相同输入执行 `project --spec SPEC --records RECORDS --approval APPROVAL --source DEV --holdout-source HOLDOUT`，开发与留出分根保管。
4. 对照 `project` 输出的 `content` 和原请求摘要复核历史记录。逐角色核准 `study-grant.v2` 后，发布者按 `--request` 仅同步该请求及其开发分区，计算者只运行 `--phase candidate`。由唯一评价者核实选择、持久揭示史和独立留出，再运行 `--phase holdout`。`sync --verify --verify-existing` 必须核实最终回执后才能回写完成。

用[交接清单](research-operations.md#改动和交接清单)中的 `--browser` 命令在无业务环境演练两条路径。原表、授权、健康信号和远端均使用临时合成数据。投影场景按真实格式校验权限和分区，不能据此对真实资料下结论。

## 同版合成演练

在无业务数据的 Linux 账户上，从对应提交的完整递归检出运行。`CANDIDATE` 是已核验、已展开的同版制品。需要锁定的 PostgreSQL 工具、前端依赖和 Chromium。演练使用独立私有临时目录、同版 Finance 读模型和合成历史库，不会向真实研究目录写入。

~~~bash
python3 -B tests/research_acceptance.py --release "$CANDIDATE" --browser
~~~

检查日线和事件报告、历史控制、同版回链、分离留出与授权变化。Web 的计划提交返回 405，预览和控制返回 404。独立计算端须从已有证据恢复，取消后保留报告和历史流水。总仓禁止把 `--fixture` 和受保护的 `--source` 混用。真实数据只允许独立评价者带 `--phase holdout --request` 与获准 `--source` 执行。`sync --stops-only` 只传播停止，禁止与核验混用。

## 双机自动接续

以下仅复核 `research.v2`、`research.v3` 原任务和隔离演练。原发布侧传播暂停或取消后仍须核实远端确认。

~~~mermaid
sequenceDiagram
    participant R as 本机收件箱
    participant P as 发布者
    participant X as 研究专用交换区
    participant C as 计算节点
    participant E as 唯一评价者
    R->>P: 已确认请求、暂停或取消
    P->>X: 发布指定版本和获准开发分区
    C->>X: 发现清单、核验权限与当前资源
    C->>X: 提交候选结果并按身份回读
    E->>X: 核对冻结选择和全部候选
    E->>E: CPU 重算、核对揭示记录、打开独立留出
    E->>X: 最终回执及核验摘要
    P->>R: 按请求和修订回写，保留失败原因
~~~

采用分离评价身份时，独立评价者使用受控投影。正式报告留在核验身份本地，Web 仅取经过验证的进度、结论和报告摘要。核对 `inspect --brief` 的选择、回执和报告摘要。遇到未知应答先复核远端与本地记录，禁止通过新建评价根重置已用额度或揭示历史。角色初始化、启停、冷备和恢复见同一提交的[研究服务](../deploy/research-service.md)。

## 宏观版本和评价

~~~mermaid
sequenceDiagram
    participant D as 已授权离线包
    participant M as finance-macro
    participant A as 主副本和检查点
    participant P as 投影与人工审核
    participant E as 事件研究
    D->>M: 核对传输摘要并暂存单一来源
    M->>A: 双副本确认后固定检查点
    P->>A: 依检查点、决策时刻、可见口径读取
    P->>P: 审核交易带、成本、延迟、许可和切分
    P->>E: 固定开发和留出分区
    E-->>P: 事件报告、排除原因、局限
~~~

以下是**独立操作**。沿用上节 `bundle`、`python` 与 `study`。真实归档需明确授权，先在受控本机核对输出再执行对应下一步。`CONFIG` 是本地 `macro-config.v1`，`ALIAS` 指单一来源。审核文件与发布回执使用新的私有路径。传输摘要来自已核实的原包，`CHECKPOINT` 取自独立保管的双副本发布确认。

~~~bash
macro=("$bundle/finance/scripts/finance-macro" --config "$CONFIG" --series "$ALIAS")
FINANCE_PYTHON="$python" "${macro[@]}" audit-seed --archive "$ZIP" --archive-sha256 "$ZIP_SHA" --output "$AUDIT"
FINANCE_PYTHON="$python" "${macro[@]}" import-seed --archive "$ZIP" --archive-sha256 "$ZIP_SHA"
FINANCE_PYTHON="$python" "${macro[@]}" publish --output "$RECEIPT"
FINANCE_PYTHON="$python" "${macro[@]}" verify --checkpoint "$CHECKPOINT"
FINANCE_PYTHON="$python" "${macro[@]}" read --cutoff-ns "$AS_OF_NS" --visibility recorded \
  --checkpoint "$CHECKPOINT" --output "$HISTORY"
~~~

`SPEC` 是规范请求内文，不含外层 `content` 和换行。`TAPE`、`RECORDS` 是有许可的交易带和投影。`INPUT_SHA` 来自审核前已核实的投影输出。`GRANT` 是独立审批的 `projection-grant.v1`。下列入口不继承研究云盘、Web 或账户配置。

~~~bash
"${study[@]}" macro-input --spec "$SPEC" --config "$CONFIG" --checkpoint "$CHECKPOINT" \
  --tape "$TAPE" --tape-sha256 "$TAPE_SHA" --output "$RECORDS"
"${study[@]}" review-input --spec "$SPEC" --records "$RECORDS" --input-sha256 "$INPUT_SHA"
"${study[@]}" project --spec "$SPEC" --records "$RECORDS" --approval "$GRANT" \
  --source "$DEVELOPMENT" --holdout-source "$HOLDOUT" > "$BOUND"
~~~

用 `BOUND` 中的 `content` 和请求摘要核对历史证据。逐项核对[投影契约](https://github.com/viramoon/finance/blob/main/docs/study-evidence.md)。`public` 严格按已有发布证据，`recorded` 还要求当时已收录。缺交易带、无有效首报、已撤回、不可成交、窗口重叠和等待结算分别记录。修订生成新版本，历史复算仍指定原检查点。

## 审核、回测和 Paper

~~~mermaid
sequenceDiagram
    participant R as 研究员
    participant C as 因子目录
    participant S as 因子读模型
    participant W as Web
    participant B as 审核回测
    R->>C: 定义、版本、证据和当前 head
    C->>C: 样本外验证与人工观察审批
    C->>S: 核对旧摘要和逐项许可后发布
    W->>S: 经 Finance 读取 /api/v1/factors
    W-->>R: 展示证据和是否可选
    R->>B: 仅已批准定义、固定快照和回测参数
~~~

`factors --root "$BOOK" --head "$HEAD_SHA"` 核对目录。仅持发布授权者可另行运行 `factors --root "$BOOK" --data-root "$READ_ROOT" --approval "$APPROVAL"`。两条命令均经 `"${study[@]}"` 执行。复核 `/factors?view=screener` 历史版本和选择边界。单资产事件只形成报告，不能伪造横截面 IC、绕过状态迁移或自动提交回测。

~~~mermaid
sequenceDiagram
    participant A as 研究管理员
    participant M as 隔离的策略镜像
    participant P as Paper 离线回放
    participant O as 观察者
    A->>M: 只读复制批准版本及绑定
    P->>M: 复核摘要、回放输入和覆盖许可
    P->>P: 既有撮合语义、成本、分钟覆盖与反例
    P-->>O: 对照报告、缺失项和适用范围
~~~

合成使用 `python3 -I -B scripts/research.py paper drill` 和 `python3 -I -B scripts/research.py coverage drill`。获批的离线比较须使用[独立镜像](distributed-research.md#在隔离副本核对-paper)。首次成交边界、执行额度、网关授权和账本均不能由研究结果放宽。

## 增量研究快照、统一 Agent CLI 与并行算力闭环

1. 生产机按[独立许可](configuration.md#研究快照和生产机调度器)从本机账本向分开的 Drive 根发布研究快照。以 `first_available_ts_ns` 划分开发和留出数据。未改变的输入不生成新版本，修订生成新清单并保留旧引用。分别核对采集、远端归档、快照水位。关闭账户不影响这些作业。
2. 本地研究工作区用 `python3 -I -B scripts/research.py --workspace "$WORKSPACE" --role read_only catalog --category bars` 探查，接着用 `coverage`、`resolve`、`sample`、`factors`、`lineage`、`capacity` 查询。通过 `template`、`estimate` 和 `validate` 复核输入、预算和计划到期时间。
3. 用 `python3 -I -B scripts/research.py --workspace "$WORKSPACE" --role controller submit --mode publish --plan-file "$PLAN"` 登记后，将返回的完整计划摘要赋给 `DIGEST`。用 `python3 -I -B scripts/research.py --workspace "$WORKSPACE" --role read_only track --plan "$DIGEST"` 对照 `inbox/drafts/`、`catalog/object_catalog.v1.json` 和 `queue/plans_queue.v1.json`。本地 `pause`、`resume`、`cancel` 及 `results` 只反映工作区，另核对主机控制与 Drive 回执。
4. 获准发布者须从 Drive 读回 `research-in/plans/<计划摘要>.json`，核对规范计划摘要、托管地点、获准的 `research-dev` 输入版本和首次可见时间，隔离留出集。[隔离调度器](configuration.md#研究快照和生产机调度器)先核对并回收归属本机的旧会话，再检查计划。旧版 `recovery_only` 只核对与回收。受管版本还须经过[主机准入](research-acceptance.md#v4-列计算准入与复核)，绑定受审程序并通过授权、预算、健康和租约检查。未绑定时查 `program_required`，停派后仍继续回收。
5. 核验已有记录时，按完整摘要查 `research-out` 下的 `leases/`、`shards/` 与 `results/<计划摘要>/research-v4-result.v1.json`。逐项核实唯一认领、实际执行地点与输入、有效观测、独立复算、计量和会话释放。受管计算另查 `computations/<程序摘要>/reports/<计划摘要>.json`，`computation_verified` 仅表示对应程序的计算产物通过核验。计量结算、机器复算、人工审核与研究采信分别核对。历史版本的 `verified_complete` 可能只覆盖远端元数据、主机计算或合成观测，不能据此确认远端实算。复用已核验结果时用 `reuse --upstream "$DIGEST" --next-task <任务类型>` 核对固定版本引用。Agent 另行决定采信与结题。
6. **隔离演练**仅验证替身覆盖的行为。在离线无账户环境运行 `python3 -B tests/e2e_closed_loop_acceptance.py`，以可控替身一次性验证阶段 B（快照隔离、篡改拒止、水位回执与旧库迁移回滚）、阶段 C（Agent CLI 检索抽样、24h 节点自检与策略授权撤销、Colab 并行分片、短租约仲裁与孤儿回收）、阶段 D（矩阵因子挖掘、神经网络前向反传、IC 相关性与组合复用）及阶段 E（双通道 Paper/Live 独立配置、多虚拟子账户同向合并与反向延迟、无跟踪号隔离、安全换策略及重启零自动委托）。

### 隔离副本迁移与回退

`LEGACY` 指向只读副本，`STAGED` 指向另一个隔离目录。先核对重复、冲突、数量、引用映射及摘要。任一步报错即停，示例仅切换隔离目录指针。回退为独立操作，保留原件和演练报告。

~~~bash
set -eu
migrate() { python3 -I -B scripts/research.py rehearse-migration "$@"; }
migrate --source-root "$LEGACY" --dry-run
migrate --source-root "$LEGACY" --stage-isolated "$STAGED" --release-id rel-001
migrate --source-root "$LEGACY" --staged-root "$STAGED" --release-id rel-001 --verify
migrate --source-root "$LEGACY" --staged-root "$STAGED" --release-id rel-001 --switch-pointer
migrate --staged-root "$STAGED" --rollback
~~~
