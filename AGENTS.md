# 编码 agent 工作规范

开始工作先读本文件、关联 issue 的最新方案和评论，再按[四仓模块地图](docs/agent-map.md)、[研究流程](docs/research-workflow.md)和[数据字典与排错](docs/research-operations.md)定位调用者、权限及验证命令。

跨仓改动按当前 gitlink 核对 [Finance](https://github.com/viramoon/finance/blob/main/docs/agent-map.md)、[Web](https://github.com/viramoon/web/blob/main/docs/agent-map.md) 和[前端](https://github.com/viramoon/frontend/blob/main/docs/agent-map.md)的模块说明。数学工具先查 [Finance 数学索引](https://github.com/viramoon/finance/blob/main/docs/math-index.md)。

## 先核对用户怎样操作

涉及换源、权限、研究或安装时，先写清谁在哪台机器通过哪个页面或命令做什么，改动保存在哪里，哪个进程读取，用户怎样确认生效。核对未授权、缺数据和等待时的表现。

- 按用户确认的目标和对应 issue 最新审定方案判断**要改成什么**。若与既有约定冲突，给出一个会产生不同结果的例子，先对齐影响操作的分歧。
- 按目标版本核实**当前能做什么**。用 `git ls-tree HEAD finance web frontend` 查总仓锁定的实现，复现已部署行为时把 `HEAD` 换成该机实际版本，再查主机配置、授权与回执。子仓已合入、总仓已集成、主机已启用分别说明。
- 本文件集中维护跨仓操作约定。行为变化时，同一 PR 更新本仓对应手册和验证用例。子仓 PR 说明对用户的影响和总仓待办，总仓集成 PR 同步本节并清理已解决的过渡说明。避免在多仓复制供应商清单或操作步骤。

### 一个 Web 入口，两种身份

**开发目标。** 生产机启动后，访问同一 HTTPS 网址，默认进入游客看板。点击“管理”，输入生产机本地生成的 Token，验证成功后以短期管理会话查看详情和配置。退出或会话到期后回到游客看板。本人没登录时和其他访客看到的内容完全相同。只区分游客和 Token 持有者，不设计注册、协作角色或多人账户体系。券商的 Paper、Live 和子账户属于交易配置。

**游客只能读取下表内容。** 公开范围之外默认拒绝。游客不能发起研究、提交回测、修改配置，也不能改变调度和交易状态。游客看不到系统运维详情、私人订阅配置、持仓、真实账户身份、因子、策略细节、信号、内部研究资料或研究计划。

**游客不看行情。** 指数、个股等全部行情、选股和自选仅供 Token 持有者使用。游客看板不设市场温度卡片、行情入口或占位符。即使另有公开展示许可，也不向游客提供实时、延迟或历史行情。收益图只展示账户或策略自身表现，不叠加基准指数。

| 游客入口 | 允许展示的内容与边界 |
| --- | --- |
| 账户卡片 | 由持有者逐个选择公开的账户，未选账户不展示。使用匿名标签，按原币种展示账户净值（含持仓市值）和最近几日每天的盈亏金额。注明估值时点，区分出入金和投资收益。隐藏真实账号、持仓和流水，不混算不同币种。 |
| 收益概览和日历热力图 | 总体收益率走势和按日盈亏百分比。缺数据的日期标为缺失，不能当作零收益。不展示期权行情或期权热力图。 |
| 当前运行策略的收益图 | 匿名展示收益曲线。每笔交易完全平仓后才成对公布开仓日、平仓日和该笔收益率。未平仓或仅部分平仓时不提前显示该笔的交易标记。隐藏标的、精确时间、逐笔金额、数量、成交价、账户关联、订单号、策略名称及内部标识。 |
| KOL 研究 | 只读可公开的 KOL 研究内容和战绩。与内部研究库分开，不附私有原表、研究卡、因子或策略详情链接。不能创建、运行或修改研究。 |
| 未来事件日历 | 展示可公开的未来事件及时间，不按持仓、自选或研究计划筛选或标注。 |
| 博客 | 允许跳转至已公开发布的文章或列表。 |

**脱敏在服务端完成。** 按允许字段单独生成公开响应，不将完整账户、策略或研究记录交给浏览器再隐藏。公开与管理数据分开缓存。页面、接口、图表提示、事件流、下载和错误信息都要遵守同一边界。用合成数据验证未选账户、取消公开、部分平仓、完全平仓和游客直达详情。验证游客无法读取行情接口或接收行情推送，公开响应和缓存中不含行情。取消公开后立即清除相应公开缓存。退出、切换身份或会话过期时撤下私有内容，清空相关客户端缓存并断开私有订阅。新增页面或接口时先声明是否公开，未明确列入上表的内容只供持有者使用。

### Token 持有者怎样管理生产机

**生产配置仅对持有者开放。** 生产机在本地生成和轮换 Token。轮换后旧 Token 和旧会话失效。通过已配置的 HTTPS 入口登录，令牌不进 URL、日志或浏览器持久存储。涉及凭据变更、配置恢复或实盘授权时重新验证。保存的供应商密钥不回显，管理页只显示连接状态和可执行的管理动作。

所有需要人工填写、选择、导入、更新、停用或撤销的配置都应提供 Web 操作和生效反馈，包括文件和环境变量承载的选项。新增配置要说明入口、校验、存储、应用方式和失败恢复。由主机服务按用途校验并写入受保护的配置，禁止任意文件编辑。期权来源等与逻辑耦合的规则随代码版本维护，页面只解释其要求。

| 持有者操作 | 生效边界与核验 |
| --- | --- |
| 初始化或轮换连接 | 提供 rclone / Drive 授权、受限导入和目录绑定，IBKR、Databento、ThetaData 凭据录入与连接检查。在同站「连接与凭据」保存 [SMTP 草稿](ops/host-setup.md#smtp-邮件)，显式发送测试邮件后才可设为通知主账号。恢复只带回草稿，测试不启用业务通知。各用途的凭据和权限分开。自动初始化依赖并提示待完成的第三方授权。 |
| 选择产品、许可、范围和服务开关 | 仅在生产配置中改订阅，三个行情源任一获准后都应能独立采集。配套版本的[后台历史调度](ops/market-sources.md#历史调度与等待原因)独立于研究开关，持有者在「采集与存储」核对分源等待原因与进度。管理存储、备份与恢复、研究快照和 v4 调度启停。对照[主机策略](scripts/production_policy.py)与[实际启动条件](scripts/production_service.py)核实保存、应用、运行和最近收数状态。 |
| 看详情和做日常操作 | 深入查看账户、行情、因子、策略和已接入的研究计划。管理选股看板、私人自选、告警与 Web 集成，登记策略和 Paper 版本，提交回测。研究计算记录只读。调整选股条件、私人自选、页面焦点或 Web 集成均不得改变生产采集范围。 |
| 按账户分配交易计划并选择是否交易 | 分别保存 IBKR Paper 和 Live 凭据并核对实际账户。按通道、实体账户和适用的虚拟子账户分别绑定精确策略版本与摘要、额度和风控，独立设定是否允许交易并回读实际状态。Paper 和 Live 沿用相同策略目录和监听规则，授权严格分开。启用前复核当前绑定修订，换绑后重新确认。行情登录、计划分配和委托授权分别核实。 |

**实盘权限独立核验。** 登录管理页、保存凭据、开通行情、绑定计划、启用 Paper 或恢复备份均不能开启 Live。Live 还须有效的本机临时授权和账户风控许可。授权过期或账户不符时阻止对应新单，不能换账户或通道执行。停发新单不撤单、不平仓。分别验证 Paper 开、Live 关，两个账户使用不同计划，以及只停其中一个账户。

### 现有 Web 行为与迁移边界

先查目标安装的 gitlink、生产标记与实际入口。下面的操作需要配套版本，不能从子仓合入推断生产机已启用。

- 配套 Web 和前端在受管生产机按上表提供游客看板，持有者在同一站点设置展示范围。验证匿名直达旧系统状态、回测和行情接口均被拒绝。升级检查由服务账户在本机读取受限状态。未受管的旧版演练仍可能允许匿名查询，不能作为游客入口公开。
- 生产机默认仅本机，持有者可在安装时或通过 `sudo fertile access` [配置域名或复用网关](deploy/installation.md#选择生产机访问方式)。持有者按[主机配置](ops/host-setup.md)在已配置的 HTTPS 入口登录，进入「接口设置 → 管理生产机」。Web 通过受限的本机套接字转交请求。8091 仅用于本机维护，保留独立会话，不能整体转发到公网。总仓 `403bee3` 的 Web `ca3c148` 和前端 `d489fa8` 缺少同站能力，只能通过本机或受控转发维护。
- [配置表单](deploy/setup/index.html)可导入专用 rclone 配置、填写 Databento 和 ThetaData 密钥，并在[双通道面板](scripts/host_subaccounts.py)分别保存 Paper 和 Live。配套版本按[已审批的子账户绑定](ops/host-setup.md#双通道与执行账本的许可核对)监听目标和参考输入，保留各自的持有期、仓位和止损规则。核对账户开关、报价许可、交易合约、临时授权和实际成交。换绑、重启或恢复不会继承执行许可。旧版 IB 美股分钟跟随在三源版停用，原账本保留供对账。

### 行情换源与复现

**新开发遵循[三源分工](https://github.com/viramoon/finance/blob/8874ae49488b55cd4a85b77ba4891b8fcd45c24a/docs/adr/ADR-0298-three-source-l1.md)。** 采集、历史补数和研究回放都按资产和用途选源。核对授权与首次可见时间。缺数据就报告缺口，禁止自动换源、跨产品拼接或补零。保留旧账本的原始来源，仅按原口径复现。下单前报价和交易授权另行核对。

| 资产 | 唯一新增采集来源 | 粒度与使用边界 |
| --- | --- | --- |
| 美股、ETF | Databento | `EQUS.SUMMARY` 提供 T+1 综合量 1 分钟和日线。`EQUS.MINI` 提供盘中和同源日内回测 1 分钟数据，逐笔与一档按需。1 秒数据限获准的本地短期缓存。不能混用两个产品的量。 |
| 美股及指数期权 | ThetaData Options Pro | 实收逐笔成交与配对报价、1 分钟行情、日链、按公布日可见的持仓量、分钟与日终 Greeks。不能据此推断有逐次独立报价。禁用 IBKR 期权轮询和 Theta 股票源。 |
| 指定到期月期货、参考指数 | IBKR | 期货实时一档、指数实时点位。历史按合约和许可单独核对 1 分钟数据，期货含扩展时段。只用批准的静态清单，按实际到期日记录，不自动换月。 |
| 市场宽度 | IBKR | NYSE 与 Nasdaq 的实时统计分量。不可当成证券报价、逐笔成交流或有保证的分钟历史。 |

从研究计划、快照和[来源能力矩阵](https://github.com/viramoon/finance/blob/82940ee6b6c1b5f25eed2ed62f9ea6a084bec4cf/docs/integrations/minute-source-plan.md#L11-L29)核对产品、频率、可见时间和留存范围。真实覆盖取决于部署版本、账户许可与回执。

#### IBKR 订阅边界

本项目只按以下三项规划 IBKR 行情，不依赖其他付费包。表内是本项目使用的范围。首次启用前按账户、API、交易所和具体合约核验。不得从可解析的代码、持仓、自选或历史配置推断授权。

| 订阅 | 项目使用范围 | 非专业用户月费参考 |
| --- | --- | --- |
| US Securities Snapshot and Futures Value Bundle | [CME、CBOT、NYMEX、COMEX 一档](https://www.interactivebrokers.com/en/pricing/research-news-marketdata.php#d-two)，[SPX、VIX](https://www.interactivebrokers.com/support/faq/content/market-data-package-need-see-66010691)、[RUT](https://www.interactivebrokers.com/support/faq/content/market-data-package-need-see-52477286)、[INDU](https://www.interactivebrokers.com/support/faq/content/market-data-package-need-see-52477291) 实时点位及 [NYSE 市场宽度](https://www.interactivebrokers.com/support/faq/content/market-data-package-need-see-25475672)。即使含美股快照，也不将其用于股票采集或补数。 | 10 美元，符合佣金减免条件时免基础费 |
| CFE Enhanced (L1) | [VX、VXM 定月期货](https://www.interactivebrokers.com/support/faq/content/market-data-package-need-see-49271643)实时一档。VIX 指数使用组合包。项目不订阅 L2。 | 4.50 美元 |
| NASDAQ Global Index Data Service (GIDS) | [NDX 实时点位](https://www.interactivebrokers.com/support/faq/content/market-data-package-need-see-52477300)及 [Nasdaq 市场宽度](https://www.interactivebrokers.com/support/faq/content/market-data-package-need-see-25475672)。 | 3.50 美元 |

- [IBKR 统计接口](https://www.interactivebrokers.com/support/faq/content/see-market-statistics-via-api-52490332)中，NYSE 用 `-NYSE`，Nasdaq 用 `-NASD`。两组均取 `TICK`、`TRIN`、`AD`、`VOL`。前两者读 Last，后两者的 BidPrice、AskPrice、BidSize 分别表示上涨、下跌、持平的家数或量。
- 按[合约映射](https://github.com/viramoon/finance/blob/82940ee6b6c1b5f25eed2ed62f9ea6a084bec4cf/crates/finance-ib/src/market/reference.rs)核对交易所、到期日和乘数。美国期货行情还要求相应交易权限。XSP、VVIX 等即使代码支持，也不预设已开通。清单外、权限未核实、延迟或无数据时说明原因，不自动扩订。
- 依 [IBKR 非专业费表及脚注](https://www.interactivebrokers.com/en/pricing/research-news-marketdata.php#d-one)，三项基础费合计约 18 美元/月。每订阅用户月佣金达到 30 美元、符合组合包减免条件时约 8 美元/月。股票快照等额外费用另计，实际以账户费表为准。
- [IBKR API 使用说明](https://www.interactivebrokers.com/docs/market-data/faq)第 5–8 条对实时和历史行情均有限制。仅凭这三项订阅不得将 API 行情展示给游客，也不得上传到共享盘或第三方可访问的系统。归档、跨机和托管计算按实际协议逐项核验，未获许可不发布。

#### 行情缺口与版本核验

**零来源也能查缺口。** 持有者登录后，管理页按标的、数据类型、用途和时间范围向行情抽象层查可用性。先列出该标的适用的数据类型，再逐项比对来源、产品许可、采集范围、覆盖和新鲜度。不能只枚举已连接的供应商，前端也不另写一套选源表。没有任何连接时仍要显示缺什么、为何缺、需要哪种凭据或许可，以及在生产配置中如何处理。只显示凭据类型和状态。游客看板不展示这些内部诊断。

例如查 AAPL 时，盘中分钟线缺连接就提示配置 Databento API Key 和 `EQUS.MINI`，关联期权链缺连接就提示配置 ThetaData API Key 和 Options Pro。只有 IBKR 交易账户也不能补这两项。有凭据但产品未授权、超出范围、源离线、数据尚未发布、历史区间缺失、版本未接入或类型不支持时，分别说明原因和可行操作。无法判断时显示未知，不一律要求重填密钥。

**版本核验。** 主机配置支持按源启用、[查询缺口和分钟快照](ops/market-sources.md)。总仓 `0908523` 锁定的 Finance `45b776a` 不启动 EQUS 或新版 IBKR 清单。三源版按实际安装的采集模块、许可、进程和最近回执判定。历史记录按原来源复现，旧页面的补数说明不能作为 IBKR 股票采集授权。

集成验收时以持有者身份依次只配置一个源，验证该源能独立启动。用合成数据核对管理页的来源、缺口与进度。增删自选、切换深度焦点、启停 Web 集成前后对比实际订阅，确认采集范围不变。

### 研究从哪里开始、以什么结题

**Agent 主导课题，一份 `research.v4` 计划只代表一次计算任务。** 一个课题可以不申请计算，也可以先算基线，读回结果后再发多次对照或反例计算。一次计算可拆成多个分片，分片可以重试。课题、计算、分片和执行尝试分别计数，单次完成不会自动结题。

**先用内部工具验证想法。** 从 [Agent 的研究入口](https://github.com/viramoon/agent/blob/main/workflows/research-ideas.md)读问题、数据和判据，按[开发研究和交接](docs/research-workflow.md#开发研究和交接)核对安装版本。只在获准、已清洗验收的开发数据上计算。外部浏览只用于找思路。小规模计算、简单对照、冻结模型复核在本机完成。优先组合现成函数和训练工具，缺少的中间步骤才写纯函数。每轮分别记录实际遇到的框架和数据问题、反例和下一步。阻断未消除时不得保留为候选。

**先区分资料、目录和输入。** 原件保留来源、修订和摘要。Agent 目录只索引获准的定义、关系和活动版本，开发区另用 Finance 清单和清洗凭据核验。见[目录与开发试验](docs/research-workflow.md#目录与开发试验)。开发机可在已安装能力内自定多源因子、预测期限、持有期与训练搜索。迟到样本只作事后观察。试验完整路径与附表保存在私有工作区，超出显示预算时查本机分页。每轮复盘后由操作者单独审核跨机交接。

**持有者在同站复核。** 从策略实验室看获批轮次和反馈，按计划摘要到研究工作台对照调度、计算与独立审核。只读查询不能投递、调度或修改研究计划。未知、撤权或缺失证据保持缺省。跨源声明在目标机独立复算后，还要按实际可见时钟、验证成交、授权和生产适配条件另行审批。查看、复盘和重放均不授予执行权限。入口和所需版本见[主机接线](docs/configuration.md#持有者研究视图)。

**大规模托管计算只走 v4 的 Drive → Colab。** 总仓[研究快照与并行派单](docs/research-workflow.md#增量研究快照统一-agent-cli-与并行算力闭环)可用于定位入口，须按任务版本核实。旧文档将 `colab-task.v1` 称为“新任务”的段落已过时。该协议正在清理，不再为 ZIP、v1 清单或 `research-data` 数据池新增依赖。按具体协议名识别，v4 的授权和结果文件仍可有各自的 v1 版本号。

1. **立项时**，外部 Agent 为新课题[锁定 agent 已合入的提交](https://github.com/viramoon/agent/blob/main/deploy/task-loading.md)，续做沿用原锁。按该提交的 `workflows/research-ideas.md`、`workflows/research-workflow.md` 和 `workflows/research-journal.md` 查重、预注册、清洗和复核。生产机不读取研究笔记。
2. **准备数据时**，从 `research/development/` 对应的专用开发端点选择获准的版本化对象，核对首次可见时间、版本、摘要及派生、跨机和托管许可。隔离留出集。
3. **需要托管时**，获准发布者把[规范化 v4 计划](https://github.com/viramoon/finance/blob/45b776a05f850c0abcea62c21ee3244b9173617a/python/fertile_finance/core/study_v4.py)投到 `research-in/plans/<计划摘要>.json`，指定 `execution_venue=hosted_colab`。本地 SDK 返回 `published` 只证明本地登记，另查 Drive 投递。
4. **派单前**核对[生产机隔离调度器](scripts/production_research_dispatcher.py)的开关、计划期限、授权、预算、主机健康和分片租约。条件不满足时报告阻断或等待。旧代码返回 `route_to_local_node_only` 时也不能改派研究机。
5. **回读时**按计划摘要查 `research-out` 下的分片回执和 `results/<计划摘要>/research-v4-result.v1.json`，另查会话释放。8090 只允许持有者读取已接入的研究记录，不能假设所有 Drive 结果都会显示。Agent 决定追加计算或结题，结论以私有课题档案对应修订的 `record.json` 为准，研究结果不授予交易权限。

**关联多次计算**时按完整计划摘要定位具体任务，不能按课题号取首条，也不能把分片回执的 `task_id` 当计算次数。按[私有索引](docs/research-index.md)逐次核对本地登记、投递回读与执行回执。不从该索引向生产端同步研究笔记。

**分别回答计算是否结束、产物是否可信、Agent 是否采信、课题是否结题。** 采信要能追溯到具体计划、输入、结果版本和适用范围。反例也可作为有效证据。保留原始回执，不把机器状态直接映射成 Agent 意见、课题结论或交易授权。

**下游计算何时可继续。** 若 B 使用 A 的结果，先核实 A 的实际计算产物通过机器校验，且 B 的许可、算力和费用授权有效。预先批准的固定步骤可继续，不必逐步等 Agent。临时追加或改动的 B 要先由 Agent 审核 A，确认该结果适用于 B。写结论前，Agent 仍须逐项采信要引用的证据，包括固定步骤的结果。任何一路缺少所需证据都应说明阻断原因。该规则是开发目标，旧回执本身不足以放行。

**计算证据要按版本判读。** 在总仓 `403bee3` 锁定的 Finance `45b776a` 中， [调度器](https://github.com/viramoon/finance/blob/45b776a05f850c0abcea62c21ee3244b9173617a/python/fertile_finance/runtime/research/colab_dispatcher.py#L2050-L2078)合并分片并回读结果后可返回 `verified_complete`。[默认路径](https://github.com/viramoon/finance/blob/45b776a05f850c0abcea62c21ee3244b9173617a/python/fertile_finance/runtime/research/colab_dispatcher.py#L1675-L1708)在 Colab 生成分片元数据，主机计算指标，缺少有效观测时还可能[生成合成观测](https://github.com/viramoon/finance/blob/45b776a05f850c0abcea62c21ee3244b9173617a/python/fertile_finance/runtime/research/colab_dispatcher.py#L1183-L1203)。不能据此声称已使用真实样本、远端计算或 GPU。[Finance #290](https://github.com/viramoon/finance/pull/290) 已修复 [#275](https://github.com/viramoon/finance/issues/275)。在[新版本](https://github.com/viramoon/finance/blob/82940ee6b6c1b5f25eed2ed62f9ea6a084bec4cf/docs/colab-research.md#L252-L264)中，未绑定程序返回 `program_required`，`computation_verified` 只证明获准的列计算，不证明策略有效或课题已结题。

**正式计算准入。** 总仓按[主机准入验收](docs/research-acceptance.md)绑定本机获准列程序，只有兼容 Finance 版本才可用。缺少计算程序、身份或有效授权时保持阻断。仅从 Drive 接受 v4 计划，常驻节点不作为备选目的地。

**v4 调度的 Web 目标。** 持有者在管理页独立设置调度器启停、专用 Drive 目录与授权、Colab 身份、计算许可和预算，提供不占用算力的预检、实际运行状态和阻断原因。保持调度器只读 `research-dev`、`research-in`，受限写 `research-out`，隔离留出集和交易凭据。开启调度不代替付费授权。停止派单后仍需核实在途任务、回执和会话释放。快照发布、调度服务和单次任务分开显示。

**纯数据请求。** 研究 Agent 声明课题、标的、粒度和日期后，配套 Finance 先核对开发区，缺数才经独立的 `market-in` 提交 `data_only`。持有者在「采集与存储」单独授权，原采集器按名录、时钟、许可和负载补采，原快照任务核验并发布到开发区，在 `market-out` 回复。无须 Colab 或托管计算权限。等待时继续独立研究，按原编号复验再恢复。阻断立即说明，结题分别反馈框架与数据。见[按需补采](docs/research-workflow.md#按需补采与恢复)和[主机设置](docs/configuration.md#独立行情请求与反馈)。

**调度入口。** 持有者在[研究调度](docs/managed-research.md)可独立保存并预检 v4 配置，启用或停止新派单。采集页的开发与留出快照、旧版 `drive_colab_enabled` 各自独立。运维显式设置 `FERTILE_ENABLE_RESEARCH_DISPATCHER=0` 时禁止页面启动隔离服务。

**常驻研究机在设计层冻结**。新方案、依赖、操作指南和验收不接入旧研究机，不安排它接单或兜底。由部署人员保证旧服务、授权和同名 Drive 目录与新流程隔离。此约定不代表代码已禁用旧入口，也不要求 agent 改旧代码、停服务或迁移任务。保留生产机备数、会话回收、开发机离线测试和独立回测。

## 任务与交付

- 一个任务对应一个 issue；一个 agent 会话只做一个 issue，越界改动另开 issue。
- 分支命名为 `issue-<号>-<简述>`。禁止直接推送 `main`，所有变更必须走 PR，CI 必须通过后才能合并。
- 开发中测出的问题在本分支修复到测试通过，不另开 issue；issue 只记录需求和现网问题。
- PR 描述必须含 `Closes #<号>`、改动说明、测试结果以及开发中问题的解决过程。逐条核对 issue 的验收标准。
- 代码变更必须在同一个 PR 同步更新文档；仓库文档是当前事实（current truth），仓库之外不维护第二份文档。
- 方案改版以 issue 评论追加，写明改了什么、为什么，保留原文作为历史；重大决策使用 [ADR 模板](docs/adr/TEMPLATE.md)。

## 硬规则

- 不许为了让测试通过而削弱、删除、绕过或改写测试；修复导致失败的问题。
- 生成的文件（OpenAPI 快照、生成的客户端等）只能通过生成器或导出流程修改，禁止手改。
- 不做与本 issue 无关的顺手重构。
- finance、web 的价格、数量、金额等交易相关数值必须用精确类型（定点 / Decimal / 项目领域类型），不用浮点；跨接口传输也必须保留精度。
- 本仓库专属 Codex skill 放在 `.agents/skills/<名字>/SKILL.md`，元数据必含 `name` 和 `description`；通用 skill 在 [agent](https://github.com/viramoon/agent/tree/main/skills) 维护，不在各仓库复制。

## 日常校验

提交前检查必需文件、非空内容、相对链接、YAML 格式、文档一致性和 `git diff --check`；PR 上的文档检查必须通过。详细知识放置规则见 [docs/README.md](docs/README.md)。

## 开发与部署

| 主机 | 总仓入口 | 安装后如何核验 |
| --- | --- | --- |
| [开发机](docs/dev-environment.md) | `./scripts/dev.sh setup`，按输出加载环境 | `./scripts/dev.sh doctor` 后按需 `build` 或 `test`。setup 只准备开发环境。可选 `setup-finance` 准备本地研究依赖，`setup-colab` 只装控制端工具，不登录或申请算力。 |
| 生产机 | `sudo ./install.sh production` | 受管版本验证同一 HTTPS 网址的游客看板和持有者管理流程，8091 保留本机维护。默认回放可用不能证明真实行情已接通。 |

系统安装默认需要[正式签名包](https://github.com/viramoon/fertile/releases)。先查[安装器](scripts/fertile_admin.py)所需的稳定 Release 与资产。只有 tag 或本地 `--dry-run` 通过时，不能声称可以一键装机。安装后用 `sudo fertile doctor` 和 `sudo fertile status --json` 核验。升级保留许可、账本和任务，遵循[安装说明](deploy/installation.md)。

**旧入口仅作识别**。`./install.sh research` 仍有[安装和启动常驻服务的逻辑](scripts/admin_research.py)，已有实例可能在升级或恢复后再次启动。`./scripts/dev.sh setup-research-node` 只装[旧节点](deploy/research-service.md)的开发依赖。两者均不属于新研究流程。禁止将生产密钥、Web、采集或委托入口带入旧节点。

开发检查也可单独执行 `check-frontend`、`check-web`、`check-finance`、`check-scripts`、`check-contracts`。验证当前工作树，不自动切换子模块。

## 总仓库专属规则

- 普通 PR 按总仓已锁定的 Finance、Web 和 Frontend 验证。禁止顺带更新子模块指针、总仓 OpenAPI 快照、双模式 Wheel 锁、`VERSION` 或 `RELEASES.md`。不能为了通过 CI 把子模块切到最新主线。
- 需要新版子仓时，另用临时检出联测，在 PR 写明候选提交、依赖、验证结果和启用条件。保留原组合的检查。依赖未满足的功能保持关闭，无法兼容时等发版集成。
- 只有明确获准准备版本的 `issue-<号>-bumpversion` → `main` PR 可以更新正式锁。先合入子仓，固定已验收且位于对应主线历史的提交。指针、配套制品记录和版本变更在同一个 PR 送审，禁止夹带业务代码。见[决策与验证](docs/adr/ADR-0182-bumpversion.md)。
- 不许手改 RELEASES.md 的发版条目或 contracts/ 下的 OpenAPI 快照；只能通过发版脚本或代码导出流程更新。不得伪造条目或快照。
- 只有 fertile 对外带版本号。版本 PR 先按需更新指针、核对双模式 Wheel 和集成结果，再递增并提交 `VERSION`，最后提交脚本生成的 `RELEASES.md`。默认按旧流程分别核准准备版本、打标签、发布和生产部署。发布 PR 的 CI 通过并合入后，旧流程只对获准的合入提交打 vX.Y.Z。仅在 [ADR-0225](docs/adr/ADR-0225-release-candidates.md) 获准且完成启用后，按[候选手册](docs/candidate-delivery.md)核验受保护分支上的最新候选。[候选压测](docs/observation.md)分别核对真实四小时的服务状态和以 60 倍速回放的十天合成行情。只有引擎事件时间加速，禁止把模拟时长计入真实运行时间。由所有者一次明确核准打标签和发布，生产部署仍单独核准。子仓由 gitlink 锁定。Maas · Ruler 按 fertile tag 部署和回滚。详见[发版规则](docs/release.md)。
- 服务部署以本仓库 deploy/ 为唯一准绳；不创建 deploy/versions.yaml。子模块检查、契约比对和发版脚本的用法见 [脚本说明](scripts/README.md)。
