# 从资料到可复核报告

从[四仓地图](agent-map.md)选入口，按[数据字典](research-operations.md)核对数据版本、使用目的和故障类型。先跑合成例子，再为每条实际输入核对展示、派生、跨机、留出和保存授权。研究结论不会更改历史卡、审批状态或交易权限。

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

新任务只从 Google Drive 的 `research-in` 投递。Web 与前端在新流程中只读进度。当前总仓保留已合入的子模块，尚未切到这套跨仓接口。生产机可先[配置目录、授权与负载信号](configuration.md#生产机-drive-研究调度)。未找到 Finance 协调器时显示 `waiting`，不会启动 Colab，原有行情采集、宏观导入和加密归档继续工作。以下流程须待三仓依次集成验收。

1. 上游发布不可变任务包。清单声明任务身份、所需来源、标的、交易日、频率、Colab 硬件与超时。研究载荷只在专用云端执行。只由一台生产机消费该入口。Finance 在本地持锁并按清单摘要、任务身份核对进度，重启先对账，同名异内容记冲突。
2. Finance 按 XNYS 交易日核对 `research-data`。已校验的云端分区直接复用。缺云端分区时，先查双副本 History 和本机分钟或期权账本。已有数据只补归档、导出和回读，无需再次请求供应商。行情价格、数量和成交量保留精确十进制，真实稀疏或无成交记录不补零。研究清洗、有效性判定和实验切分由外部研究端负责。
3. 双端均缺时，按来源登记异步需求。正股和指数走 IBKR，期权历史只走 ThetaData，OPRA 仅预留给引擎复查。宏观资料独立在 Drive 维护。先检查主机新鲜信号，再检查对应来源的可用资源。IBKR 受 100 条行情线的安全余量、节流冷却、前台确认与写入积压约束。ThetaData 独立核对 Terminal、订阅档位和请求限制。高负载时不提权，常规采集仍可运行。
4. 所需分区均在研究盘校验通过后，Finance 先写本地会话锁和 `research-out` 认领，再申请 Colab。仅提交清单与小型研究载荷，行情由研究身份直接读取。回执与产出写入 `research-out`。完成、异常或超时后均须停止会话，重启先核对未回收记录与活动实例，确认归零后才可继续。

下文记录当前 gitlink 的既有模板、收件箱和离线回归流程，用于维护旧记录与复现测试。它们不向新的 Drive 协调器投递任务。旧交换区与新流程的三个文件夹必须分开。

## 阅读、预览和确认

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
    A->>W: 选择卡片，审阅声明原文
    W->>R: preview
    R-->>A: 规范文本和摘要，尚未登记
    A->>W: 确认相同文本
    W->>R: register
    R-->>W: 固定版本和修订号
~~~

1. 逐父目录分页列出已获准原件，核对文件身份、标签或 gid、修订与范围。说明行、空行和表头按每个区域定义。显示精度和原始坐标留在阅读层。按[资料配置](configuration.md#研究与战绩)在发布目录执行 `--dry-run`、`--publish`、`--verify`。不执行 ZIP、HTML、单元格或文档指令。
2. 管理员在 `/research-library` 通过 `GET /api/v1/research/library` 查正文、引用、原表和缺口。检索正文后按节号与段号核对上下文。点击研究卡中的原表，按原表行号展开，核查日期、单位、编号、缺失值和完整精度。旧版单文件只用于阅读。
3. 选择研究卡的「预填合成模拟」仅核对计算流程。需要核查原表时，先按下节准备获准的非零快照。`study_ready` 为真时才能选择「预填真实研究计划」。原卡代号、版本、摘要、模板、成本、截止纳秒和核准映射必须与计划相符。研究结论不会改写原卡。
4. 在 `/strategies?library=studies` 核对预填的卡片、版本、训练与验证区间、成本等只读值，填写快照、到期时间、窗口和尝试数。也可以导入同版 JSON。点「校验并预览」通过 `POST /api/v1/research/plans/preview` 核对规范内容、输入、成本、期限和候选。此时没有登记。本人核对授权、时点、切分和冻结条件后再勾选确认，向 `POST /api/v1/research/plans` 提交同一文本。改动字段后重新预览并确认。预览后撤权时停止登记。遇到超时先用 GET 按摘要和修订回读。控制使用 `/api/v1/research/plans/control`，不能靠改文件重开已取消任务。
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
4. 只把 `project` 输出的 `content` 交给上节的预览和登记流程，保留返回的请求摘要复核。逐角色核准 `study-grant.v2` 后，发布者按 `--request` 仅同步该请求及其开发分区，计算者只运行 `--phase candidate`。由唯一评价者核实选择、持久揭示史和独立留出，再运行 `--phase holdout`。`sync --verify --verify-existing` 必须核实最终回执后才能回写完成。

用[交接清单](research-operations.md#改动和交接清单)中的 `--browser` 命令在无业务环境演练两条路径。原表、授权、健康信号和远端均使用临时合成数据。投影场景按真实格式校验权限和分区，不能据此对真实资料下结论。

## 同版合成演练

在无业务数据的 Linux 账户上运行。`CANDIDATE` 是已核验、已展开的完整制品目录。命令使用新建的私有绝对目录，禁止替换为现网根。退出后保留目录供本机复核。每次重试整体演练使用新目录。

~~~bash
set -eu
umask 077
bundle=$(readlink -f "$CANDIDATE")
python="$bundle/runtime/venv/bin/python"
study=("$python" -I -B "$bundle/fertile/scripts/research.py" --release "$bundle")
area=$(mktemp -d /var/tmp/fertile-synthetic.XXXXXXXX)
mkdir "$area/inbox"
"${study[@]}" example --template event-surprise-v1 > "$area/document"
"${study[@]}" preview "$area/inbox" < "$area/document" > "$area/preview"
"${study[@]}" list "$area/inbox"
"${study[@]}" register "$area/inbox" < "$area/document" > "$area/entry"
digest=$("$python" -I -B -c 'import json,sys;print(json.load(sys.stdin)["plan"]["digest"])' < "$area/entry")
scope=(--fixture "$area/share" --request "$digest")
sync_args=(--registry "$area/inbox" "${scope[@]}")
"${study[@]}" sync "${sync_args[@]}" --root "$area/publisher"
"${study[@]}" worker "${scope[@]}" --root "$area/compute" --phase candidate --steps 5
"${study[@]}" sync "${sync_args[@]}" --root "$area/evaluator" --verify --verify-existing
"${study[@]}" worker "${scope[@]}" --root "$area/evaluator" --steps 1
"${study[@]}" sync "${sync_args[@]}" --root "$area/evaluator" --verify --verify-existing
"${study[@]}" list "$area/inbox" > "$area/index"
"$python" -I -B - "$area" <<'PY'
from hashlib import sha256
import json, pathlib, sys
root = pathlib.Path(sys.argv[1])
item, = json.loads((root / "index").read_bytes())["items"]
assert item["plan"] == json.loads((root / "preview").read_bytes())
progress = item["progress"]
assert (progress["status"], progress["verdict"]) == ("complete", "simulation")
raw = (root / "evaluator" / ("report-" + progress["report"] + ".json")).read_bytes()
assert sha256(raw).hexdigest() == progress["report"]
assert json.loads(raw)["request"] == item["plan"]["digest"]
print("合成报告回读通过")
PY
~~~

三项候选完成后首次核验应显示 `running`，没有最终回执不得完成。合成演练只剩最后一步时，由独立空目录中的 worker 按精确请求生成合成留出。总仓禁止把 `--fixture` 和受保护的 `--source` 混用。真实数据只允许独立评价者带 `--phase holdout --request` 与获准 `--source` 执行。`sync --stops-only` 只传播停止，禁止与核验混用。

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

登记时只选 `BOUND` 中的 `content`，重新预览确认。逐项核对[投影契约](https://github.com/viramoon/finance/blob/main/docs/study-evidence.md)。`public` 严格按已有发布证据，`recorded` 还要求当时已收录。缺交易带、无有效首报、已撤回、不可成交、窗口重叠和等待结算分别记录。修订生成新版本，历史复算仍指定原检查点。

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
3. [隔离调度器](configuration.md#研究快照和生产机调度器)轮询 `research-in/plans/<摘要>.json`，核对托管许可、预算、健康状态和 `research-out` 短租约。已被认领的分片只在租约过期后接管。验收使用本地目录、预置的 24h 节点租约和 Colab 替身；并发分配、失败清理与孤儿回收均在离线环境检查。锁定的 Finance 默认分片核验使用主机计算，真实远端 GPU 算子、跨机竞争、配额和计费回收须分别复验。禁止托管的计划不得派到 Colab。常驻节点自动发现范围见[研究服务](../deploy/research-service.md)。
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
