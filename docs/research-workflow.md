# 从资料到可复核报告

从[四仓地图](agent-map.md)选入口，按[数据字典](research-operations.md)核对数据版本、使用目的和故障类型。先跑合成例子，再为每条实际输入核对展示、派生、跨机、留出和保存授权。研究结论不会更改历史卡、审批状态或交易权限。

## 研究任务入口

先确认安装的总仓提交和 Finance 锁定版本。以下按本仓锁定的 Finance `45b776a0` 说明。只有获准的发布者能投递，Web 和前端只读研究进度。各入口使用独立目录、授权和执行证据，登记统一准入账本也不会代为投递或开通算力。

| 来源和入口 | 谁执行、如何授权 | 如何确认结果与释放 |
| --- | --- | --- |
| [Drive 任务包](#drive-研究任务) `colab-task.v1` | 发布者提交清单和载荷到专用 `research-in`。生产机在 8091 开启 `drive_colab_enabled` 并核准 `approved_research_data`、各源托管用途和研究账号。协调器按来源补数，按清单的 `colab.hardware` 申请资源 | 在 `research-out` 按清单摘要核对认领、输出和终态回执。确认专属会话释放，另以独立计量结算。回执本身不证明研究结论 |
| Agent SDK 的 `research.v4` 计划 | `scripts/research.py --workspace … --role controller submit --mode publish --plan-file …` 写入本地工作区。默认 `local_worker` 和显式 `hosted_colab` 都需要另行执行或投递，按计划、数据许可和预算核准 | `published` 表示**已登记到本地队列**。用 `track` 对照 `inbox/drafts/`、`catalog/object_catalog.v1.json` 和 `queue/plans_queue.v1.json`。没有收件箱读回、分片及结果清单时，分别标记投递未确认、未计算、未核验 |
| [生产机隔离调度器](configuration.md#研究快照和生产机调度器) 的 `research.v4` 托管计划 | 独立开关 `FERTILE_ENABLE_RESEARCH_DISPATCHER`，读取专用 `research-in/plans/`、策略许可及设备上限。当前版本缺少获准程序，保留检查和已有会话回收，新派单在预留和申请前阻断 | 查看 `held_reasons`、`colab_sessions.sqlite` 和 `run/research-dispatcher/dispatcher-status.json`。策略允许的档位不证明实时库存。研究页另读算力快照，缺少该快照时库存未知 |
| 原有 `research.v2`、`research.v3` 常驻任务 | 只沿用原交换区、工作节点和原任务锁。按[旧任务控制](research-acceptance.md)查询、暂停或取消，原发布侧用 `sync --stops-only` 传播 | 按原请求摘要核对控制修订、远端确认和核验回执。未确认前保留原账本，不转为代码包或重新派发 |
| Finance 旧版单会话 `research_runner.py` | `daily-ridge-v1` 控制端按计划选择设备，默认 CPU。只有 `run` 同时指定 `--allow-colab` 和 `--colab-account` 才可申请托管资源。真实快照另需 `--grant`，按原尝试次数和时长控制 | 用 `status` 查尝试及待处理记录，用 `verify` 独立复算。按[锁定版手册](https://github.com/viramoon/finance/blob/45b776a05f850c0abcea62c21ee3244b9173617a/docs/colab-research.md#旧控制端的-cli-启动和释放)核对释放 |

先从下方的本地 `demo` 验证流程。判断真实运行时，依次核对收件箱读回、唯一认领、实际执行地点与输入、有效观测、独立核验和会话释放。只写元数据、空分片、远端校验成功及主机回退均不能证明远端已计算。遇到阻断，按[准入和回退说明](research-acceptance.md)保留证据并核实余量。

## 先选主机

| 场景 | 入口和完成条件 |
| --- | --- |
| 普通生产机 | Ubuntu 24.04 或 Debian 12 x86_64，按[安装手册](../deploy/installation.md)核对签名资产和所选提交。`sudo fertile doctor` 检查 replay、Web、Finance、SQLx 和实际进程。普通安装不生成管理员令牌 |
| 开发机 | `bash scripts/dev.sh doctor` 后按需执行 `bash scripts/dev.sh setup` 或 `bash scripts/dev.sh setup-finance`。按最后一行加载独立工具链。可选 `bash scripts/dev.sh setup-colab` 与 `bash scripts/dev.sh doctor colab`，不自动登录 |
| 无交易权限的研究机 | 单独的 Linux 用户、持久根和获准提交，按下例安装。仅需 Finance 研究环境、交易日历与专用 rclone，无需运行 Web、券商或回测引擎。计算身份不能持有管理员令牌、主收件箱或留出 |

~~~bash
umask 077
export FERTILE_ROOT="$HOME/fertile-research-tools"
bash scripts/dev.sh setup-research-node
source "$FERTILE_ROOT/research-node-env.sh"
bash scripts/dev.sh doctor research-node
python3 -I -B scripts/research.py demo
~~~

`demo` 在临时目录验证发布方退出后的发现、四次接受和 CPU 留出复核，结果应为 `simulation`。需要自动接续时，在自己的私有目录按[共用或专用主机步骤](research-operations.md#只运行研究计算)初始化一次。切勿复制主机 `secrets`。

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

两系统的离线全新安装另跑 `tests/production-timer.sh` 和 `tests/production_timer.py`。使用同一制品和独立无特权账户，先以合成信号保护业务，在用户计时器启动后核实未领取、未计费。重启后检查新用户管理器自行恢复原计时器。只解除合成保护，核对一次候选、一次计费、零留出，停用并核实记录仍在。信号和交换区使用本地替身。源码安装另验没有 Python 时的自举。前台启动及多角色接续由 `tests/research_service_acceptance.py` 独立核验。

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

先核对[协议路由、旧任务控制和准入](research-acceptance.md)。启用统一账本后必须取得本机独立授权。V1 在访问研究池前对照研究账号、三个 Drive 目录及每个请求来源的托管批准。没有额外托管权利的 IBKR 资料留在本人获准的本地环境。未完成的能力单独关闭，合成结果不参与排名。

新的 `colab-task.v1` 代码包只从 Google Drive 的专用 `research-in` 投递。Web 与前端在新流程中只读进度。生产机先[配置目录、授权与负载信号](configuration.md#生产机-drive-研究调度)。未找到 Finance 协调器时显示 `waiting`，不会启动 Colab，原有行情采集、宏观导入和加密归档继续工作。

1. 上游发布不可变任务包。清单声明任务身份、所需来源、标的、交易日、频率、Colab 硬件与超时。研究载荷只在专用云端执行。只由一台生产机消费该入口。Finance 在本地持锁并按清单摘要、任务身份核对进度，重启先对账，同名异内容记冲突。
2. Finance 按 XNYS 交易日核对 `research-data`。已校验的云端分区直接复用。缺云端分区时，先查双副本 History 和本机分钟或期权账本。已有数据只补归档、导出和回读，无需再次请求供应商。行情价格、数量和成交量保留精确十进制，真实稀疏或无成交记录不补零。研究清洗、有效性判定和实验切分由外部研究端负责。
3. 双端均缺时，按来源登记异步需求。正股和指数走 IBKR，期权历史只走 ThetaData，OPRA 仅预留给引擎复查。宏观资料独立在 Drive 维护。先检查主机新鲜信号，再检查对应来源的可用资源。IBKR 受 100 条行情线的安全余量、节流冷却、前台确认与写入积压约束。ThetaData 独立核对 Terminal、订阅档位和请求限制。高负载时不提权，常规采集仍可运行。
4. 所需分区均在研究盘校验通过后，Finance 先写本地会话锁和 `research-out` 认领，再申请 Colab。仅提交清单与小型研究载荷，行情由研究身份直接读取。回执与产出写入 `research-out`。完成、异常或超时后均须停止会话，重启先核对未回收记录与活动实例，确认归零后才可继续。

下文记录既有模板、收件箱和离线回归流程，用于维护旧记录与复现测试。它们不向新的 Drive 协调器投递任务。旧交换区与新流程的三个文件夹必须分开。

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

采用分离评价身份时，独立评价者使用受控投影。正式报告留在核验身份本地，Web 仅取经过验证的进度、结论和报告摘要。核对 `inspect --brief` 的选择、回执和报告摘要。遇到未知应答先复核远端与本地记录，禁止通过新建评价根重置已用额度或揭示历史。角色初始化、启停、冷备和恢复见同一提交的 `deploy/research-service.md`。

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
2. 本地研究工作区用 `python3 -I -B scripts/research.py --workspace "$WORKSPACE" --role read_only catalog --category bars` 探查，接着用 `coverage`、`resolve`、`sample`、`factors`、`lineage`、`capacity` 查询。通过 `template`、`estimate` 和 `validate` 复核输入、预算和计划到期时间。控制器用 `submit`、`track`、`pause`、`resume`、`cancel`、`execute` 和 `results` 操作本地队列。用 `reuse --upstream` 指定已核验的请求 ID、研究 ID 或摘要，核对生成计划的固定版本引用。本地提交不会自动上传 Drive。
3. [隔离调度器](configuration.md#研究快照和生产机调度器)先回收本机有归属证据的旧会话，再检查 `research-in/plans/<摘要>.json`。当前生产入口缺少独立认可的托管计算程序，返回 `program_required` 或具体授权状态，新增会话数为零。只在离线替身中检验节点租约、并发、失败清理与故障接管。真实算子、跨机竞争、计量和回收须分别复验。常驻节点自动发现范围见[研究服务](../deploy/research-service.md)。
4. **合成全链路闭环验收**：在离线无账户环境运行 `python3 -B tests/e2e_closed_loop_acceptance.py`，以可控替身一次性验证阶段 B（快照隔离、篡改拒止、水位回执与旧库迁移回滚）、阶段 C（Agent CLI 检索抽样、24h 节点自检与策略授权撤销、Colab 并行分片、短租约仲裁与孤儿回收）、阶段 D（矩阵因子挖掘、神经网络前向反传、IC 相关性与组合复用）及阶段 E（双通道 Paper/Live 独立配置、多虚拟子账户同向合并与反向延迟、无跟踪号隔离、安全换策略及重启零自动委托）。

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
