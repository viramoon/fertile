# 分布式研究、Paper 回放与周报验收

## 先判断能做什么

一次登记后连续接续见[双机研究服务](../deploy/research-service.md)。角色各自授权，调度默认关闭，旧引擎缺少分阶段或仅复核能力时阻断启用。[ADR-008](adr/ADR-008-research-service.md)说明独立评价、回写与恢复的边界。

[研究工具](../scripts/research.py)一次只执行一个已知操作，结束后退出。工作节点从交换区发现不可变请求，在本机决定是否领取。已有异步回测、单机控制端、策略版本及历史审批继续使用原来的入口。研究工作不具备交易权限，计划中没有命令、包地址、凭据、设备登记或本机资源授权。

| 角色 | 入口 | 所需条件 |
| --- | --- | --- |
| 本地或临时研究节点 | `example`、`demo`、`worker`、`measure`、`qualify`、`weekly` | 总仓锁定的 Finance 源码和相应研究环境。真实计算另需独立许可、受保护策略、当前观测与分权交换配置 |
| 报告读取 | `inspect --brief`、`inspect` | 只读授权与本地私有缓存。先看摘要，再按需重建状态 |
| 管理员或获准的 Agent | Web 研究计划或 `preview`、`register`、`list`、`control` | 浏览器经管理员会话访问 Web。命令行需要显式选取可信构建和私有收件箱 |
| 发布与汇总 | `sync`、`sync --observe-only`、`sync --verify` | 显式选取构建及收件箱。只读核对、发布、独立复算各自授予所需权限 |
| 合成基线对照 | `benchmark`、`benchmark --details` | 只使用随 Finance 固定的合成场景、候选集合和种子 |
| 离线诊断 | `paper drill`、`paper compare`、`coverage drill`、`coverage check`、`coverage match` | 只接触获准副本。演练仅用合成输入。归档回放和证据匹配需要同版编译器，回放另需独立策略镜像 |

用与锁定提交匹配的 Python 运行，建议启用隔离模式。裸节点不必安装 Web、数据库或交易终端。有构建的角色在操作名前指定 `--release` 和已核验构建的绝对目录。工具一次解析构建，避免正在切换版本时组合不同来源。不得将任务内容当成工具路径、命令或运行环境。

## 无外部连接的最小演练

先按[开发说明](dev-environment.md)准备检出和研究依赖。Paper 演练需要包含项目交易日历的环境。以下操作不会登记真实计划，`demo` 使用临时本地交换。真实 Drive 或加速设备验收不能由合成通过推断。

```sh
python3 -I -B scripts/research.py demo
python3 -I -B scripts/research.py benchmark
python3 -I -B scripts/research.py paper drill
python3 -I -B scripts/research.py coverage drill
python3 -B tests/research_launcher_test.py
```

同预算对照使用网格、随机、Sobol 和贝叶斯搜索。先比较候选评价次数，再分别看验证差距、换状态后的差距、无结果比例、边界命中和并列情况。穷举参照和迁移评价另计。平坦面上的并列、状态变化后的排名逆转都能推翻仅凭最佳值作出的选择。运行 `benchmark --details` 可回查每次候选和观测。验收重新计算明细摘要，再单独运行简版复核。相同评价次数不代表实际耗时相同。额外的滚动验证与统计诊断按 [Finance 研究说明](https://github.com/viramoon/finance/blob/6a1dc1f911d2dbf8e5a738a466be3ec00a998da6/docs/research-search.md#时点成本与多重比较)分开计量。

要保留每一步的证据，选用一个同版候选构建和本地临时目录。下例里的变量代表测试环境中的目录。演练不要与已有研究或服务同根。生成一次示例并复用原文，重新生成会改变到期时间。

```bash
umask 077
case_dir=$(mktemp -d)
mkdir "$case_dir/inbox"
run_research_example() {
  python3 -I -B scripts/research.py --release "$CANDIDATE" "$@"
}
run_research_example example > "$case_dir/request"
run_research_example preview "$case_dir/inbox" < "$case_dir/request"
run_research_example register "$case_dir/inbox" < "$case_dir/request"
run_research_example sync --registry "$case_dir/inbox" --fixture "$case_dir/exchange" --root "$case_dir/publisher"
run_research_example worker --root "$case_dir/one" --fixture "$case_dir/exchange"
run_research_example worker --root "$case_dir/two" --fixture "$case_dir/exchange" --steps 8
run_research_example sync --registry "$case_dir/inbox" --fixture "$case_dir/exchange" --root "$case_dir/publisher" --verify
run_research_example inspect --brief --root "$case_dir/reader" --fixture "$case_dir/exchange"
run_research_example list "$case_dir/inbox"
```

核对预览、登记、回读的摘要一致，完成的合成报告标为 `simulation`。两个计算端启动时发布进程已经退出。一次尝试只处理有权领取的实验。看不到获准工作时允许空闲。真正的跨机器传输、实际硬件和数据授权另验。

## 打包组件和浏览器

在有当前总仓提交、完整 gitlink 历史和**相同提交构建产物**的临时测试环境执行。使用非特权用户，准备项目要求的 PostgreSQL 工具。额外的浏览器场景需要锁定的前端依赖、Node 和 Chrome 或 Chromium。验收自行建立临时数据库、回环服务、一次性管理员测试会话和合成交换区，拒绝非本次构建。不要传入运行中的服务地址或任何真实凭据。

```sh
bash scripts/contract-diff.sh --check-pins
bash scripts/contract-diff.sh --check
python3 -B tests/research_acceptance.py --release "$CANDIDATE" --browser
```

[接口演练](../tests/research_acceptance.py)核对匿名拒绝、原文预览、重复键、同版异文、回执丢失、预算收紧、过期修订、暂停、续跑及终态取消。读回的报告摘要须与私有原件相符。取消不能擦掉历史证据。没有资源样本时周报保持未知。[浏览器演练](../tests/research_browser.mjs)从本地工具导入同一文档，核对页面摘要、登记和控制流水。随后更换会话，从窄屏页面核对日线合成报告并取消计划。事件研究另验[原表核查、报告回链和退出](research-workflow.md#阅读预览和确认)。

每个演练使用独立临时状态，保持同源校验。Web 的 `stable` 配置默认允许管理员每分钟共用 10 次写入。用未改配置的独立实例连续预览未授权的卡片，前 10 次应为 403，第 11 次为 429，收件箱仍为空。只有[原表投影演练](../tests/research_projection.py)在临时配置副本中使用每秒 96 次的测试限额，以逐项核对卡片、时点、成本和授权的拒绝原因。该设置不写入制品或生产配置。

[缺日历演练](../tests/research_calendar.py)使用空虚拟环境，按共用和专用主机两种方式初始化研究计算。缺少 `exchange_calendars` 时，`doctor` 必须在调用传输工具前返回 `calendar_unavailable`，服务保持禁用且不计费。恢复时按[最小安装](research-workflow.md#先选主机)重新核对锁定环境和 XNYS 日历，不要关闭市场时段保护。

[默认传输验收](../tests/research_drive.py)在同版运行环境中接入 Finance 的内存文件服务替身。每个角色使用临时独立配置，禁止访问真实远端。检查输入先于清单、文件 ID 回读、清单提交后丢失回执、恢复不重复发布、受保护节点停接单、空缓存接续和只读端核对报告。计算和复核走实际 CPU 路径，文件服务、资源观测和研究输入均为合成。该验收不证明真实 OAuth 权限、服务可用性或传输性能。

并发领取、租约过期、传输失败、同一实验分歧、异步轮次分叉、加速回退和异常退出由 [Finance 协议验收](https://github.com/viramoon/finance/blob/6a1dc1f911d2dbf8e5a738a466be3ec00a998da6/docs/distributed-research.md#agent-交接与验收)覆盖。验收时区分传输替身、模拟资源观测、CPU 实测和真实设备实测。合成历史只用于核对逻辑。

## 只在批准环境启用实际输入

- 默认传输为独立配置的 Drive。未配置就停止。使用本地 `--drive-config` 或角色环境中的 `FINANCE_RESEARCH_DRIVE_CONFIG`。无传输许可时只运行演练。显式 `--fixture` 仅用于本地合成交换，不能同时带入真实传输、授权、数据源、加速证明或私有摘要。
- Web 通过 Finance API 登记。命令行登记和同步使用与 API 相同的受保护研究根。按[部署目录说明](../deploy/README.md#核心服务的目录与启动边界)核对绝对路径、挂载和属主。研究根只读时须提前提供仅属主可写的 `research-v2` 本地子目录。收件箱参数指向父目录，不能再追加子目录名。先在只读模式比对计划摘要及修订，防止把另一个空收件箱当作停机。该根与节点的私有 `--root` 作用不同。不要向计算端授权收件箱。
- 传输工具默认在系统标准目录中查找。使用独立安装时，在 `--release`（如有）之后、`worker`、`sync` 或 `inspect` 之前指定 `--rclone "$REVIEWED_RCLONE"`，值为本地核验过的 rclone 可执行文件的绝对路径。使用项目 [Colab 安装](dev-environment.md) 时先运行 `doctor colab`，激活对应环境后核对 `command -v rclone` 指向受信版本。启动器不会继承当前 shell 的完整搜索路径。显式指定后只搜索该工具目录，不能与合成交换选项混用。
- 发布者核对请求、版本和输入许可，先写依赖再写不可变清单。计算端读取输入并写入结果区。独立留出由批准的唯一持久揭示账本和单独评价权限保护。按 [Finance 分权规定](https://github.com/viramoon/finance/blob/6a1dc1f911d2dbf8e5a738a466be3ec00a998da6/docs/distributed-research.md#drive-交换授权与恢复)核对用途。审批、凭据、锁和待传原件都留在本地。单独批准归档不能推导出跨设备权利。
- 每个角色使用独立账户权限和目录，研究进程不得挂载交易控制、原始交易库、密钥、备份或服务写目录。启动工具仅转交专用配置和必要的环境变量。它无法代替文件系统和账户隔离。仓库、真实资产和暂存区保持分离。
- 先用 `measure` 根据获准业务信号和资源策略采集本机观测，再启动有限次 `worker`。实际任务需要私有的 `--root`、`--policy`、`--health`，并按授权提供 `--grant`。依赖缺失、交易保护、用户恢复工作、业务积压、样本过旧或盘不可用时遵循[资源规则](https://github.com/viramoon/finance/blob/6a1dc1f911d2dbf8e5a738a466be3ec00a998da6/docs/distributed-research.md#本地资源与周报)，不新建替代盘。遇到尖峰先停接单，持续压力在安全点让出。计算中断后读取检查点并复核授权、租约及预算。
- `qualify` 和非演练 `worker` 保留宿主授予的设备可见范围，包括空掩码。授权与隔离仍由运行环境实施。`qualify` 只对本地可用的加速实现进行合成一致性核对。资格证明在本机保管，通过 `--proof` 使用。不能用匿名能力标签代替资格。无法满足仅 GPU 的请求时让其他兼容任务继续。
- `inspect --brief` 先读摘要修订和最后成功时间，缺失或过旧时通过 `inspect` 重建。收件箱需要本地刷新可用 `sync --observe-only`，该操作不发布远端变更。按计划摘要过滤时使用 `--request`。只有获准的发布者才执行写入同步。

## 在隔离副本核对 Paper

只在研究身份下使用来源端单独批准的导出。将同版可信构建与只含 `private-strategies` 子目录的独立私有镜像明确传给启动器，保留已验证版本、验证回执和适用的 v2 绑定。镜像中的策略仍需独立获准。不得指向整个服务数据根或复制原始决策库。计划、当时可见的事件前缀、追踪摘要和本地授权文件分别传入，均在 Git 工作区以外。

```bash
python3 -I -B scripts/research.py --release "$CANDIDATE" --mirror "$RESEARCH_MIRROR" paper compare \
  --plan "$PINNED" --feed "$PREFIX" --triage "$TRIAGE" --grant "$REPLAY_GRANT"
```

如授权中列有补充执行证据或事后修订，还要传入对应的 `--details` 或 `--revisions`。按[归档格式](https://github.com/viramoon/finance/blob/6a1dc1f911d2dbf8e5a738a466be3ec00a998da6/docs/paper-replay.md#核对已批准的本地副本)检查。先看结构化状态，再查看首次分歧与缺测字段。命令正常结束也可能只有不足以判断的证据。受阻、分歧和缺少可信授权应分别处理。[两版归档验收](../tests/research_archive.py)使用同一编译器和合成输入，拒绝包含账本的根与授权后改动的证据，重新核准后定位最早的因子分歧。

## 接续、诊断和回退

| 观测 | 优先动作 | 恢复或验收条件 |
| --- | --- | --- |
| 预览成功但登记不可用 | 核对挂载、实际研究根、收件箱属主与目录权限 | 保持根只读，确认私有子目录具备所需权限后回读原版本，再决定是否重试 |
| 页面已登记但无进度 | 核对摘要、发布权限、同步修订和最后成功时间 | 必须读回同修订的投影，不能把列表回执当成执行成功 |
| 控制超时或应答丢失 | 查摘要与原修订的下一条动作 | 匹配才确认，未确认不盲重发。取消不可逆 |
| 断网、重启或全部离线 | 保存本地账本、待传、检查点与原件。停止新跨节点领取 | 恢复传输后读回并对账。旧尝试不能覆盖新结果，冲突隔离 |
| 重复计算或额度不足 | 按实验身份去重统计，逐次记录实际资源与失败 | 降低上限不退还已消耗额度。普通文件同步无法证明严格排他，有此要求就阻塞 |
| Paper 分歧 | 按追踪号对照审批版本、角色、首次可见数据、决策、执行回执与持仓 | 分开核对事后修订。缺序、无记录或未确认均保留不确定性，最早可证分歧形成回归用例 |
| 输入权限或覆盖不足 | 按数据版本、分区、实际可见时间与用途核查 | 记录缺口。代理合约不能替代直接证据，重连不能证明补齐 |
| 需要回退 | 先暂停并确认传播，核对活跃租约、揭示账本、待传队列和报告原件 | 卷布局变化须经整栈维护。收件箱不进[通用备份](../ops/backup.md#数据与位置)，使用独立目标恢复。保留原件、旧审批和历史 |

[Paper 诊断](https://github.com/viramoon/finance/blob/6a1dc1f911d2dbf8e5a738a466be3ec00a998da6/docs/paper-replay.md)只比对已批准副本。[覆盖与绑定核验](https://github.com/viramoon/finance/blob/6a1dc1f911d2dbf8e5a738a466be3ec00a998da6/docs/research-coverage.md)分开处理历史分区、席位和执行证据。研究计划和回放结果都不会生成交易授权。实际运维变更另行批准。

## Agent 交接与周报

先给决策摘要，列出新增证据、反证、数据覆盖、已否定假设、最小复现、进度、剩余额度和下一项可执行检查。研究卡记录假设、可能推翻它的观测、数据与代码版本、已揭示窗口、证据强度、适用范围及复核日期。只在私有环境回查原件。相同问题按新增证据更新，区分数据不足、运行失败、证据不足和假设被否定。重大结论分别复核机制与反例、数学统计、数据时点和执行隔离。

`weekly` 在本地按观测区间计算私有报告，允许传入经核对的覆盖和 Paper 摘要。资源、成本、缓存、失败和重复计算的原始记录不进入公开材料。只用匿名趋势、异常和建议，不根据假设填补缺测或推断购置结论。发布前另行核实授予的范围。

## 开发清单与实测边界

原有日线模板采用闭合日线和有限候选，受限事件模板见[研究流程](research-workflow.md)。每个研究目录独立配置权限，机器无需永久指定角色。只运行计算时见[最小研究路径](research-operations.md#只运行研究计算)。排队等待、已完成合成对照、基于真实资料的验证和批准使用是四种独立状态。下表列出尚未接入的工作或仍缺的外部证据。现有旧版研究工具仍按各自文档使用。

| 方向 | 下一项验证 | 需要保留的反例或限制 |
| --- | --- | --- |
| 搜索与分支 | 多参数条件空间先加入简单基线，再比较拉丁超立方、期望改进、TPE、CMA-ES、NSGA-II、Successive Halving 与 Hyperband | 统一评价成本与早停规则，复核被提前淘汰的候选，保留不收敛和排名反转 |
| 统计与组合 | 验证 PCA、聚类、状态与变点、平稳性、协整、GARCH、蒙特卡洛、风险平价、HRP 及 CVaR 的适用条件 | 留下样本不足、结构改变、相关性失效及尾部压力结果。缺少独立试验数时不推算修正 Sharpe |
| 交易与数据 | 验证多资产模板、多市场保护日历、实际数据许可、全量名录和席位占用。分开比较成交、容量和延迟 | 无当时可见报价或执行回执时标为未知。仅有归档许可不开展跨节点实验 |
| 计算与恢复 | 用获准的临时节点对照真实 Drive 的文件身份、同名冲突、离线恢复和权限撤销。核对不同加速后端与精确 CPU 复算 | 核验按版本隔离，记录误差和误淘汰。没有可靠原子所有权时严格共享额度继续阻塞 |
| 长期复核 | 用授权观测建立利用率及成本基线，按研究卡复核日期重新检验独立窗口 | 不以重复试验冒充新证据，不用假设负载补周报。角色调度须逐机明确启用，不控制远程电源或交易服务 |
