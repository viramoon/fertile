# 研究数据字典和排错

先按[研究任务入口](research-workflow.md#研究任务入口)确认协议和版本，再按[模块地图](agent-map.md)定位进程，用[同版合成演练](research-workflow.md#同版合成演练)取得一份可核验报告。下文路径缩写与地图相同。处理私有输入前先核实[数据政策](data-policy.md)。公开工单只描述类别、复现条件和脱敏故障码，禁止附上用户路径、链接、文件身份、原文、摘要、报告或凭据。

## 读写与保存

研究 Agent 按[课题与计算索引](research-index.md)分开核对课题修订、v4 计划、分片和重试，生产机不读取私有档案。

核对发行包时，按该版实际引用检查会话工作进程、分片、执行轨迹、神经计算、本地演练和标的身份模块。也要检查按需加载的面板、镜像、交易日历和数据请求模块、补采回执与逐根校验模块、进度原因码表、分片事件日志和状态机、交付所需的发布模块，以及策略库依赖的原子文件写入模块。

统一研究工作区的工具随 Finance 版本变化。发行核验会解析同版 `runtime/unified/` 下工作区（`workspace.py`）、数据目录（`data.py`）和审计（`evidence.py`）入口的相对导入，包括方法内按需导入，逐项检查已引用的面板、镜像、数据请求、原始声明恢复（`declarations.py`）、验证日历（`validation.py`）与期权观测（`option_observations.py`）模块。对于期权观测，还会追踪它直接引用的产品定义等数据层和核心层模块。旧版没有引用的工具无需另行补入。独立包检查文件是否存在、非空且为普通文件，拒绝文件链接。有配套检出时还要逐字节核对同版源码。核验只读文件，不加载候选代码。

补采和历史分区入口还会静态追踪同版 SDK 在模块顶层直接声明的核心层和数据层相对导入，覆盖行情读取、历史归档、需求登记与采集索引。条件导入、动态加载和第三方依赖仍需通过对应场景验收。发现缺件时恢复同版完整包再验收，不能从另一版单独补文件。文件检查不启动会话，也不能证明已经取得托管许可。

生产机隔离调度器的单轮摘要 `scope` 按本轮已核验回执区分列计算 `managed_column`、神经训练 `managed_neural`、[矩阵计算](hosted-matrix.md) `managed_matrix`，以及多种用途并存的 `managed_mixed`。遇到未知用途记为 `managed_unknown`，查对应计划和回执。离线检查为 `validation_only`，没有已核验派单为 `recovery_only`。被暂扣的计划另看 `held_reasons`，会话释放和费用仍须分别对账。

| 对象与入口 | 粒度、版本、精度 | 谁持有，如何恢复 |
| --- | --- | --- |
| 阅读，Web `scripts/research_library.py` | `library-sources.v2` 用文件身份、页签、修订和区间定位。每一来源在独立 `library-access.v1` 核实展示与派生许可和 UTC 截止。卡用研究 ID、版本和 `card_digest` 追踪 | 资料管理员独占写入，Web 只读。v1 单文件独立保留。v2 的 `DEST`、`DEST.readable`、`DEST.versions/index.json`、归档、标记和锁作为整体放在同一私有目录。只允许通过[资料工具](https://github.com/viramoon/web/blob/main/docs/library.md)核验、回退或撤权 |
| 派生，`--typed` | `library-values.v1` 仅含数据区域。编号保留文本，百分数保留百分单位，十进制字符串用 Decimal，明确声明的缺失才转空值 | 新建独立受控文件。核对来源、当前已发布卡、许可有效期和派生用途。不能从阅读快照猜测公式与交易时点 |
| 行情与历史，Finance `data_layer/` | `historical_catalog.py` 管理 `D/catalog/historical`，`historical_factors.py` 读取 Ken French 和 FRED。`research_catalog.py`、`research_snapshot.py` 固定获准输入。`history_partitions.py`、`option_history/` 处理历史分区。区分观测日、首次可见和交易会话 | 研究导入须用隔离根。日线快照、分钟、期权、实收和补录各查来源与授权。`load_fred` 保持同观测日唯一，更多修订先由原生归档按时点选取。见[隔离历史作业](../ops/ruler-runbook.md#6-隔离验收官方四窗口历史作业) |
| 宏观和财报，Finance `scripts/finance-macro` | `macro-config.v1` 区分来源。`macro.v1` 按来源、序列、指标、期间和事件版本保留原单位、空值和修订。公告号可对应多行。`available_ns` 是有证据的可见时刻，`recorded_ns` 是首次收录。`public` 受前者约束，`recorded` 同时受两者约束 | 种子只作核账和导入。核验每个流、双副本与外存检查点后才可使用。重放保留首次收录。按[归档恢复](https://github.com/viramoon/finance/blob/main/docs/macro-history.md)处理损坏。滚动日历、调查和事后回查不代表真实首报 |
| 计划，Finance `research_plans/`、`core/study_request.py` | `Q/research-v2/requests.sqlite` 存确认过的计划和修订。`research.v2` 绑定 `daily-ridge-v1`。`research.v3` 以精确文本绑定模板、卡、成本、样本、冻结和输入。矩阵 `research.v4` 记录对象引用与分片证据 | Web 和 CLI 只回读已存在的请求。控制流水以原摘要和对应修订为准。收件箱独立冷备 |
| 双协议主机准入 | `data/research-dispatcher/admission-v1` 以身份摘要、协议、代次、到期 UTC 秒及整数微 CU 绑定授权与尝试。V1 另存托管路线及逐来源批准摘要，身份或目录变更时在同步前阻断 | [登记、控制与回退](research-acceptance.md)。已启动尝试持续占用预留，须同时核对释放和计量。主机所有者独占写入 |
| `colab-task.v1` 存量 | 已停止接收和新认领。原账本负责释放和回执 | 核对收尾和有效需求的迁移记录 |
| 投影与证据，Finance `runtime/research/` | `projection-grant.v1` 核准设计和输入。规范 JSONL 依 `(decision_ns, ref)` 严格递增。实验绑定计划、版本、输入、分片、选择和回执。`study-evidence.v2` 是日线证据，`event-evidence.v1` 是事件报告 | 开发、留出和最终报告分根。发布前核实许可，撤权后停发。评价者从 `report-<摘要>.json` 逐字节复核报告及其请求，再按请求、卡和来源反查。Web 只读批准的有限统计 |
| 因子，Finance `runtime/research/factor_store.py`、`domain/factor_dag.py` | `factor-review.v1` 记录定义、版本、状态和证据。`factor-publication.v1` 批准一次增量发布，绑定外存 head、旧摘要和逐项许可。读端 `S/factor-research/read-v1.json`。`factor_definition`、`factor_panel`、`factor_corr_matrix` 与 `model_artifact` 统一采用不可变 `ObjectRef`（`fertile://<kind>/<id>@<version>#sha256:<digest>`）与血缘信封 | 审核者私有目录与 API 读目录分离。按[因子手册](https://github.com/viramoon/finance/blob/main/docs/factor-research.md)恢复同一代目录、外部 head 和报告，复核旧项后原子发布。撤权先隔离读服务 |
| Drive 研究快照与七类目录，Finance `data_layer/research_drive_snapshot.py`、`drive_library_migration.py` | 目录索引覆盖七大逻辑类别（行情、期权衍生品、宏观与财报事件、研究资料、因子、研究计划与结果、策略），强制精确 `Decimal` 与 PIT `first_available_ts_ns`，按时点与许可将 `dev` 与 `holdout` 分发至两个物理隔离 Drive 文件夹 | 生产机 `production_jobs.py research-snapshot` 独占增量发布，绝不写入 `catalog_key`；研究端仅持 `dev` 只读凭据按需拉取并逐分区校验 SHA-256。旧批次通过 `rehearse-migration` 在隔离目录验证后原子切换指针 |
| `research.v4` 矩阵计划、策略授权与节点能力，Finance `core/study_v4.py`、`runtime/research/{policy_grant,gpu_capabilities,colab_dispatcher,colab_reaper}.py` | `research.v4` 声明四类矩阵任务、显存与 CU 预算和校验容差。`study-policy-grant.v1` 由 `PolicyGrantLedger` 持久扣减滚动额度并支持即时撤销。`gpu-capability-manifest.v1` 区分真实硬件探针 `hardware_verified` 与模拟/CPU 环境 `simulated_verification` | `finance-research-dispatcher` 与 24h 节点的 `shard-lease.v1` 接管通过本地替身验证。生产托管须通过[独立准入](research-acceptance.md#v4-列计算准入与复核)，停派后仍按 `colab_sessions.sqlite`、账户及会话绑定限制停止目标。缺少归属证据时禁止仅凭名字前缀停机 |

持有者可在生产管理页查看各来源水位，并在雷达按标的与日期检查回执。生产作业将当前授权的开发快照摘要及交易日证据原子写入 `data/finance-state/research-snapshots/publish_watermarks.sqlite3`，将有效宏观检查点的时间和隔离计数写入 `data/finance-state/macro/projection.sqlite`。这些只读投影不包含原始记录、密钥、留出数据或独立 feeds 产品。切换或停用来源时清除旧投影。原配置发布失败时，仍以最后一次成功提交的快照为准，主机显示作业异常。恢复或更换缓存后由下一轮成功作业重建。

管理页的可处理缺口样例优先列出阻塞和重试。IB 分钟账本中经至少两轮确认、数量与逐分钟标记一致的稀疏会话仍计入原始稀疏总数，详情区分整日无成交和部分分钟无成交。IB 重试取任务到期和全局限流结束两者中较晚的时刻。期权链与持仓量每天每根合并计一次，逐笔断流和宏观隔离各按自己的账本统计。

阅读快照上限 6 MiB、100 篇、100 表，每表最多 48 列、20,000 行，全库共 240,000 个数据单元格。导读、重复视图、空行与实际观测分别计数。按区域去重，超限时分选获准材料或留在研究存储。不得扩大上限或悄悄截断。

跨接口的 UTC 纳秒采用十进制字符串，用整数比较与排序。精确交易数值及成本保留十进制文本，成本单位为基点。可见性和交易日分开核对，交易时段由锁定的 `exchange_calendars` 按 XNYS 处理，另查提前收市和夏令时。预测形成、首次可见、未来目标期和实际公布分别记录。缺失价、未结算、排除和真实零值不能互换。

## 持有者读回核对

先确认[所选发行版和目录](configuration.md#持有者研究视图)支持对应字段。表中均为获准读模型。金融量沿用精确十进制文本，光标提示和导出读实际值。屏幕宽度、设备像素比只影响绘制，禁止由像素反算读数。旧数据无字段时显示缺失，不生成零值。

| 页面 | 核验来源与边界 |
| --- | --- |
| 因子、筛选与相关性 | Finance 的 `finance-state/factor-research`。按期限看滚动 IC，按组看净值，各逻辑序列分别保留最近 1,500 个真实点。超过范围时查 `series_truncated`，即使不足请求条数也要按 `next_cursor` 翻页。筛选明细同时指定因子、版本、股票池。`GET /api/v1/factors/correlations` 用 URL 编码的完整矩阵引用，轴号从零计，单页最多 64。未授权或已撤销时停读 |
| 计划、算力与成果 | `GET /api/v1/research/plans` 按协议、外层状态或课题筛选，用 `next_cursor` 续读。对照计划摘要、分片、阶段时间、阻断原因、租约和算力快照。结果分布、头部试验与训练损失均须有真实回执。采信状态另查独立审核，不能按任务成功自动采信 |
| 数据与研究反馈 | 旧任务进度和实验室 `market-request.v2` 回执分开核对。逐来源列需求数、已验数、状态和原因。无法验证的覆盖范围保持未知 |
| 策略实验室 | 主机启动器只向获准的 Web 会话提供阅读结果。每条策略曲线最多 1,500 点，核对起点、验证分界与末点。同一课题可跨多页，按 `next_cursor` 续读并核对轮次、摘要和父轮次。多策略摘要受限时，持有者按 `study`、`number`、`digest` 和从零计的 `trial` 查询 `GET /api/v1/strategy-lab/study-curve`。旧轮次无分界沿用原验证段。分钟点按精确 UTC 时刻排序，基准缺失不补零。模型损失、重要性与校准仅在可核实时显示 |
| 血缘与期权 | 版本化目录的邻接指标按完整对象引用核对。已订阅期权只取同一分钟当时可见的期限结构和实测波动率，不开启新订阅 |
| 账户与缺口 | 只读账户已获准时逐账户核对估值、净现金流及时间加权收益，逐子账户核对每日归因。各序列支持 1,500 个真实点，同日多次估值不合并。账户回执按通道、实体、子账户、版本、摘要及修订核对。`submitted` 仅表示已提交，实际成交和费用仍查原账本。缺口按 UTC 左闭右开区间及有据原因显示 |
| 跨页定位 | 使用对象类型、ID、版本和 `sha256:` 摘要四项定位。旧记录缺字段时沿用原详情，禁止按名称跳到其他版本 |

因子截面和试验分数直方图通常用 24 至 64 箱，默认 32。末箱包含上界，常量可退化成一个等界箱，低样本按实际数量显示。缺样本无分箱，旧快照保留原粒度。

### 期权补采和订阅变更

生产机持有者调整 ThetaData 订阅后，在管理页核对当前档位、归档与跨设备许可，并检查「采集与存储」中的采集设置是否已经同步。对受管安装，研究申请和交付都要满足当前档位及本机采集配置。可用历史从两者中较晚的起始日算起。切换期间以较窄的范围为准，提升档位也不会自动打开尚未启用的采集项。

- Value 不提供日终希腊值、成交配对报价和分钟二阶希腊值。Standard 可核准前两项。分钟二阶希腊值还要求 Pro 和采集器已启用相应数据流。
- 研究 Agent 用原请求编号核对分项进度。申请后档位变化时，已收集数据仍需在交付时重新核对。若有分项受限，请先核实订阅及采集日期，不要把拒绝视为零条数据。既有终态保留原回执。确需再次申请时，按新条件重新核对范围和预算。
- 其他来源独立按各自许可判断。未受管安装继续使用独立快照和采集设置。以上步骤不发起 Colab 计算。

### 策略净值可读，买入持有基准缺失

先按原轮次核对提供收盘价的主源和接收端最近同步的许可。逐点 `benchmark_return` 可还原相对收盘价，需要主源具备当前展示许可。计算、跨机交接、登录及次源的展示许可均不能代替它。仅缺展示许可时，策略净值、日期、回撤和验证分界仍可核对，基准留空。输入过期、撤销或无法复核时，保留历史摘要、复核和反馈，停止读取增强曲线。

配套版本只在实际省略基准时给轮次和增强响应各自附上 `projection_digest`。按[基准展示与证据核验](https://github.com/viramoon/finance/blob/main/docs/unified-research.md#基准展示与证据核验)分别验证当前读数。原 `digest` 和 `curve_digest` 仍指向原件，用于跨页和回查。重新读取时清除旧基准。不要用旧缓存、其他绑定或补零填充缺口，也不要把阅读副本当作交接原件。

## 证据能回答什么

下表是七个[受限模板](https://github.com/viramoon/finance/blob/main/docs/study-evidence.md)的输入要求。使用 `example --template` 可独立检查合成请求。资料工具和研究入口按同版白名单核对。历史阅读、等待数据、已复算、反证、样本不足和人工审核分别保留，页面可读不证明结论成立。

| 任务 | 模板 | 独立复核和缺口 |
| --- | --- | --- |
| 预测核查 | `prediction-audit-v1` | 分开原帖、重建和自报，逐次核对修订、期限、当时基准和结算，自报不计分 |
| 回撤分组 | `drawdown-audit-v1` | 核对历史峰值、同目标概率、滚动命中和共同失效。缺逐期输入、资格筛选或扩展窗规则时只保留历史对照 |
| 当日到期期权 | `expiry-pricing-v1` | 核对到期、IV、盘口、数量、跳动和结算。单腿结果不代表多腿同步成交，缺当时报价则待数据 |
| 盘中波动方向 | `intraday-direction-v1` | 对齐半小时标签、分段、延迟与重叠排除，缺盘中行情不得以日收盘替代 |
| 宏观或盈利意外 | `event-surprise-v1` | 核对事前快照与同口径首报。发行人、财期、单位和拆股口径需一致。SEC 接收时刻只证明申报可得 |
| 利率决定 | `decision-window-v1` | 核对共同公布指标及严格事前的前值，方向冲突、未变化、非点值和缺失均排除 |
| 消息窗口 | `news-window-v1` | 核对来源、时区、发布、收录、修订、撤回和标的。正文不进入交换区 |

`study_scope` 由资料维护者核准并随卡保存。十一项涵盖类型和核实级别（`category`、`verification`）、可见口径与来源（`visibility`、`source_id`）、标的（`instrument`）、窗口和延迟（`window_ns`、`latency_ns`）、时区（`timezone`）、基准（`baseline`）、训练和验证长度（`train`、`validation`）。不得根据自然语言推断映射。

`study_ready` 由 Web 每次按当前授权计算，不写回快照。未映射的旧卡缺少该字段。真实投影要求 `historical`、无数据缺口、至少一个有值的数据区域、所涉原表都获准派生、阅读版本有效且未失效。`snapshot` 不能全零，`expires_at` 不得超过 `valid_until`。历史查看不会授予写权限。撤权后保留既有控制流水，按[原表投影流程](research-workflow.md#从获准原表到独立报告)复核既有证据。

单资产结论最多支持相应事件报告。截面目录按 `research → out_of_sample_validation → observe_only → backtest_selectable` 逐级人工审批。依次核对冻结协议、同版样本外有效 IC、至少一期超过九个配对资产的有效截面及审核理由。退回观察后停止新选用。复算方法、精度与反例见[数学索引](https://github.com/viramoon/finance/blob/main/docs/math-index.md)。回测、Paper 和 Live 分别审批。

## 只运行研究计算

以下仅供核对旧常驻节点及隔离演练。新课题见[研究任务入口](research-workflow.md#研究任务入口)。原实例以独立非 root 用户在原获准提交下维护，`ROLE_HOME` 指向原角色的私有目录。已有实例跳过 `init`，先用 `status` 核对身份、授权与待处理记录。下例供识别原初始化记录。原流程在工作树、服务卷和云盘之外的空目录中二选一，只初始化一次。

~~~bash
umask 077
ROLE_HOME="$HOME/study-worker"
SERVICE="$PWD/scripts/research_service.py"
~~~

**共用主机**先由巡检进程提供受信的 `research-signals.v2`。`SIGNALS` 是该进程发布的 `signals.json` 绝对路径，`MONITOR_UID` 是发布身份的数字 UID。生产者独占写入，目录 2750，信号文件 0640，计算账户只读。不得把演练信号用于业务主机。

~~~bash
python3 -I -B "$SERVICE" init --home "$ROLE_HOME" --mode research \
  --signals "$SIGNALS" --signals-owner "$MONITOR_UID"
~~~

**专用无业务主机**只处理有期限的获批历史快照，且无交易和其他业务时，才可改用下列命令。仍核对交易日历、内核时钟、用户活动和资源。

~~~bash
python3 -I -B "$SERVICE" init --home "$ROLE_HOME" --mode research --offline-host
~~~

按同版[研究服务](../deploy/research-service.md)核对逐请求的 `study-grant.v2`、本机策略与专用双根 rclone。`--mode research` 仅消费开发分区，状态角色为 `worker`，不能与 `--role` 同用。收件箱管理、发布和留出复核均须另行授权。在原用户下按需选择命令。`start` 会核验交换区的读写权限，仅在获准后执行。

~~~bash
python3 -I -B "$SERVICE" doctor --home "$ROLE_HOME"
python3 -I -B "$SERVICE" start --home "$ROLE_HOME"
python3 -I -B "$SERVICE" status --home "$ROLE_HOME"
python3 -I -B "$SERVICE" stop --home "$ROLE_HOME"
~~~

默认由本用户的 systemd 计时器接续。无人登录时需管理员批准并启用该账户的 linger，核对 `loginctl show-user "$USER" -p Linger`。没有用户管理器时用 `start --foreground`。`status` 若以退出码 2 返回 `blocked`，按原因核查信号、授权或额度。`stop` 停止接单，`uninstall` 卸下本目录的计时器，均保留费用和揭示史。恢复时使用原目录。

## 角色和隔离

旧节点的开发环境默认不启用常驻服务。发布与评价使用分开的系统身份，计算进程只分配开发输入。每个运行目录有独立持久根，目录 0700、普通文件 0600，凭据、授权、输入、状态、报告、灾备和诊断按用途分开。用系统身份、挂载与远端权限共同约束。不得传递 Web 管理令牌、交易账户、主机 setup 的 rclone 或个人云盘配置。

| 角色 | 逐请求授权 | research-in / research-out | 本地读取边界 |
| --- | --- | --- | --- |
| publisher | publish、report | 读写 / 只读 | 主收件箱、已批开发分区，无留出 |
| worker | research | 只读 / 读写 | 仅开发任务和独立状态 |
| evaluator | research、report、holdout、publish | 读写 / 读写 | 唯一揭示账本与独立留出，分置时 `--replica` 使用受控投影 |
| observer | report | 只读 / 只读 | 只读摘要与本地见证 |

评价者的 `--observe-only` 模式免 publish，仅只读输入区，仍须向输出区写最终回执并回写本地收件箱。发布者与分置评价者共用本机只读协调目录。仅获批历史快照专用、无交易进程的计算机可选 `--offline-host`，混用主机须接可信导出器 `--signals` 和 `--signals-owner`。

按同版 `deploy/research-service.md` 分身份配置。`scripts/research_service.py` 负责 `init`、`doctor`、`start`、`status`、`stop` 和 `uninstall`。`research_service_config.py` 固定安装和策略，`research_process.py` 与 `research_cycle.py` 管理有限步，`research_signal_export.py`、`research_signals.py` 校验资源，`research_account.py` 核账，`research_bridge.py` 协调分置回写，`research_recovery.py` 负责冷备和对账。先在各角色本机运行以下只读诊断。仅在另获授权后用 `doctor --online`。

~~~bash
python3 -I -B "$SERVICE" doctor --home "$ROLE_HOME"
python3 -I -B "$SERVICE" status --home "$ROLE_HOME"
~~~

[通用备份](../ops/backup.md#数据与位置)跳过收件箱及独立私有运行目录。专用冷备前传播暂停、核对租约和待发记录、停下所有相关写者。`backup` 分别保存 `research-history.v1` 和独立可信检查点，另保管输入和许可。角色重新启用后旧冷备失去恢复资格。`restore` 只到同角色全新空根，保持原节点停机。`reconcile` 对账通过后仍需明确启动。禁止用旧检查点回退消耗或揭示史。

## 故障处理

**纯数据请求先按原编号排查。** 在[配置页](configuration.md#独立行情请求与反馈)确认绑定、许可和健康，再核对[研究端待办与反馈](research-workflow.md#按需补采与恢复)。配置页计数仅反映最近一次扫描，已处理的终态不会重复计数。

| 现象 | 核对与恢复 |
| --- | --- |
| 一直等待 | 检查两个独立目录、快照作业、期限和健康。已登记缺口等原采集器补采，资源紧张会让行，归档或镜像落后时按原编号重试 |
| 出现受阻或异常 | 检查完整标的、上市有效期、授权起始日、是否免计量和跨机、交易时段、清洗证明及新历史事前登记。错误数据不要引用 |
| 回执已发布，研究端仍等待 | 核对开发区镜像同步顺序。首次同步可能晚于回执，固定后的数据消失或摘要不同应按异常处理 |
| 补数请求显示 `offline`、`syncing` | 核对原请求是否已到 `market-in`、原票号回执与开发分区是否齐全。恢复原通道后按票号复验，若已阻断则查具体授权、校验或到期错误 |
| 计划或算力缺项 | 核对服务所选发行版、调度器开关、只读投影路径与时间。`views unavailable` 或 `view unavailable` 表示视图不可用，查原计划回执和实际租约。禁止以补图为由重新派单 |
| 曲线或长表缺项 | 核对轮次摘要、附表预览和独立曲线的批准摘要。完整附表保留在开发机，缺数不靠改展示阈值修复 |
| 管理页没有反馈或显示未更新 | 分别核实当前主机与研究快照的反馈开关、收发目录、私有实验室和 Web 配置、配套版本。关闭反馈会同时停止写入补采进度，已授权的补采仍可单独完成。反馈已授权但隔离目录临时未挂载时，持有机保留与原目录和收发通道绑定的终态回执摘要，不创建实验室。恢复后按原请求核对回执，只补写进度，不重复采集。改换实验室或通道不会接收该重试。仅报告脱敏计数和问题码 |


| 现象 | 先做什么 | 恢复条件 |
| --- | --- | --- |
| 安装找不到签名资产 | 停止并核对目标、来源、签名和本机平台 | 按[安装](../deploy/installation.md)使用已审核来源。不得把普通源码包当签名制品 |
| 生产机 `research` 显示 `disabled`、`waiting` 或 `unconfigured` | 查[本机开关](../ops/host-setup.md#配置-drive-研究任务)、所选发布内的 Finance 协调器和专用 CLI 目录 | 默认关闭。发布缺少模块时等待。若同时运行隔离调度器，单独核对 `research_dispatcher` 摘要。工具缺失时由管理员准备，禁止自动登录 |
| 生产机缺少隔离调度器摘要，或摘要提示等待、需关注 | 按[隔离调度器配置](configuration.md#研究快照和生产机调度器)核对本机 `run/research-dispatcher/dispatcher-status.json` 的 `last_orphan_reap_at`。每轮对账都会更新时间。超过 300 秒、未来时间及缺少有效时间的运行记录不再进入摘要 | `healthy` 和 `idle` 表示调度器运行中，`paused_health_guard` 表示等待，`degraded_low_cu` 表示需关注。缺少摘要时状态未知。这里的会话上限不代表空闲 GPU，研究页另读获准快照。不要把原始节点信息复制到研究目录 |
| 常规或研究历史请求等待 | 先看「采集与存储」的分源原因，再查[历史调度信号](configuration.md#生产机历史请求调度)、有效期、系统时钟、许可和对应采集服务 | 等待两次有效采样。分别检查 IBKR 节流与行情线余量、ThetaData 档位与 Terminal。不得复制旧信号、填零或改用 OPRA 补期权历史 |
| 生产机 `research` 显示 `attention`、`retrying`，或会话状态不明 | 检查目录隔离、权限、账号摘要、配置与本地账本。保留 `research-out` 的认领和回执 | 先核实原账号活动会话与费用，确认回收并对账。失败子进程独立退避，不能重投同名新任务或清空历史。主机 `running` 只说明进程运行，不代表任务已完成 |
| `library_unconfigured`、`library_unavailable` | 查 Web 独有路径、当前身份、锁、读取凭据、索引和期限 | 在原授权内整套验证，必要时隔离重发。匿名拒绝属于正常行为 |
| `source_changed`、`published_pending_recovery`、`withdrawal_pending` | 停止分发，核对来源、事务与撤回标记。出现 `stop_service_required` 时先停读服务 | 按资料手册恢复或继续撤权。禁止手删标记或单拷快照 |
| `derivation_denied`、`study_not_permitted` 或 `permission` | 依次核实原表派生权、当前卡和映射、资料期限、投影及角色授权 | 原授权不足时保持停止。重新核准后复查快照与请求，不能复制另一身份的许可 |
| HTTP 429 `rate_limited` | 核对管理员共享写入限额和 `Retry-After` | 生产默认每分钟 10 次。先查操作回执，待窗口恢复后只执行必要步骤 |
| `calendar_unavailable` | 核对当前 Python、`exchange_calendars` 和 XNYS。检查是否加载了 `research-node-env.sh` | 按[最小安装](research-workflow.md#先选主机)恢复锁定依赖，执行 `doctor research-node` 和该目录的 `doctor --home`。期间保持市场时段保护 |
| CLI 有最终报告，Web 读计划报 502 | 核对同版 Finance 与 Web 契约、受限报告字段和三个 gitlink | 运行下列契约与同版回读测试。不要删除回执、放宽验证或再次揭示留出 |
| `waiting`、`offline`、`warming` | 查资源信号、当日时段、配置归属、策略、余额及授权 | 等新鲜信号与实际额度，不能伪造时间、改离线模式或跳过日历 |
| `running`、`unverified` 或无最终回执 | 核对实验和修订、冻结、候选、持久评价账本和待发记录 | 取回原回执并独立验算。`blocked/no_score` 查 `event_gaps` 的阶段和排除原因，禁止手改完成 |
| `account_unsealed`、`account_changed`、`checkpoint_mismatch`、`exposure_conflict`、`registry_missing` | 保持停机，保留数据库、日志、意向、见证、独立检查点与原卷 | 按[原机记账中断后恢复](../deploy/research-service.md#原机记账中断后恢复)核实授权、支出、揭示史和控制修订。不得手工删日志或更改写账上限，缺证据时交数据负责人，不建空账替代 |
| `sealed_history_changed`、`history_unavailable`、`checkpoint_history_required` | 停稳共用收件箱或协调目录的全部角色，保留各卷及日志、独立点和快照 | 按[专用冷备](../deploy/research-service.md#专用冷备恢复和回退)核对登记、控制、计费及揭示。旧清单缺证据时不得用现库补签 |
| `backup_source_changed`、`backup_history_required`、`archive_integrity` | 停机保留意向、原卷和快照，核对独立点是否已推进 | 按[中断处理](../deploy/research-service.md#专用冷备恢复和回退)排除错误挂载或实际写入。仅日志整理可原参数续做，真实变化须独立对账 |
| 日历 `stale` 或 `budget_exhausted` | 核对[三项配置和预算](configuration.md#外部日历)，检查最后成功时间 | 默认关。保留缓存和预算，授权后等可用额度，不能改账重试 |

## 改动和交接清单

1. 复现原问题，确认 issue、方案和对应分支。按 Finance → Web → Frontend → Fertile 顺序只引用已合入且可达的上游提交。契约、迁移、Wheel 审批和发布记录按各自工具及规则处理。
2. 从总仓完整递归检出运行下列检查。`CANDIDATE` 须含与当前 HEAD 和三个 gitlink 一致的 `manifest.json`。使用非 root 隔离账户、锁定依赖、PostgreSQL 工具、Node 和 Chrome 或 Chromium。仅用合成输入和替身。

~~~bash
git diff --check
bash scripts/check-submodules.sh
bash scripts/contract-diff.sh --check-pins
bash scripts/contract-diff.sh --check-integration-pins
bash scripts/contract-diff.sh --check
python3 -B tests/research_launcher_test.py
python3 -I -B -S tests/research_calendar.py
python3 -I -B scripts/research.py demo
python3 -B tests/e2e_closed_loop_acceptance.py
python3 -B tests/research_acceptance.py --release "$CANDIDATE" --browser
python3 -I -B tests/research_service_acceptance.py --release "$CANDIDATE"
~~~

3. 按[验收说明](distributed-research.md)核对两条权限路径、同卡历史与禁写检查、分根执行、失败接续、报告回读和撤权。`tests/research_evidence.py` 保留待数据卡的合成模拟，另用未改配置的独立 Web 核实前 10 次不完整策略校验返回 422、第 11 次为 429、收件箱仍为空。`tests/research_projection.py` 验证撤权前后写入均被拒绝。`tests/research_browser.mjs` 点验两条路径和退出清理。另核对双模式构建及两系统安装、重启、升级与回退。各自留存同版任务链接、公开制品身份和缺口。

浏览器验收按已显示的表名定位行号框和明细，在同版原表上核对原始数值。分别检查合成历史、获准投影、撤权与恢复。若出现 `history-filter` 或 `prediction-filter`，先核实页面已显示对应表名，再查原表行号。`history-row` 和 `prediction-row` 表示核对展开行或原值时失败。`history`、`revoke`、`renew` 分别对应历史核对、撤权和恢复。只记录验收路径和阶段码，禁止复制认证数据、请求原文和浏览器堆栈。
4. 真实只读核账、专用交换区、交易、付费与正式发布授权互相独立。合成、私有环境、生产主机分别记录。缺授权时写明未测范围。遵守[发版规则](release.md)，提交版本准备不授予打标签或发布权限。
