# 研究任务认领、回退与四仓验收

总仓 #160。与 [研究流程](research-workflow.md)、[数据字典](research-operations.md)、[配置](configuration.md#研究快照和生产机调度器)、[决策记录](adr/ADR-0160-research-admission.md)配套。范围是一套 Linux 安装、一个本机所有者、各自隔离的收发目录。下例全用合成数据，禁止提交账本、原件、密钥或账户信息。

## 谁可以做什么

| 对象 | 发布与运行 | 查询、暂停、取消和恢复 |
| --- | --- | --- |
| `colab-task.v1` 存量 | 已停止接收和新认领。原账本负责释放和回执 | 核对收尾和有效需求的迁移记录 |
| `research.v4` | 受管计划无权自授预算、上传任意程序或切换为代码包。控制器以规范计划摘要核对，受管运行器和节点在同一所有者处竞争同一个代次。当前 gitlink 没有独立获准的生产计算程序。托管入口只核对、报告阻断并回收，不分配新会话 | 本地工作区使用已有 `research.py --workspace … --role controller track/pause/resume/cancel --plan …`。登记后的主机准入另行控制。工作区状态不等于 Drive 状态。离线替身的 `validation_only` 仅验证协议 |
| `research.v2`、`research.v3` 历史计划 | 历史收件箱保留，不建立新任务，也不转成 V1。旧 POST 入口已移除，旧客户端遇到拒绝后停止重试 | 在原注册库按摘要查询。所有者只可追加暂停和取消。用原发布侧 `sync --stops-only` 传播并复核，未确认时仍按未知处理 |
| 外部研究端 | 只读获准的固定版本快照。清洗、统计推断、策略评价和晋级保持独立授权 | 只读角色不需要委托、券商或生产令牌。计算端不能修改准入库、自证计量或重开已撤权的任务 |

同一任务必须复用同一逻辑 ID。不同协议使用同一 ID 会冲突，同一摘要换名也会拒绝。不能自动识别改名且改写内容的语义重复任务。分布式节点不直接打开 SQLite。多个独立安装之间没有全局互斥。

```mermaid
flowchart TD
    A[获准发布者] --> B[Drive 代码包 V1]
    A --> C[受管计划 V4]
    B --> D[总仓主机准入与预算]
    C --> D
    D -->|V1 核准账号、目录和来源| E[Finance 输入核验与本机日志]
    D -->|V4 缺少可信程序| F[阻断并保留回收]
    E --> G[远端认领与隔离执行]
    G --> H[核对会话释放]
    H --> I[外部计量通过后结算]
    I --> D
    E --> J[Finance 只读进度]
    J --> K[Web 授权只读网关]
    K --> L[前端研究区]
    E --> M[获准研究端的独立验收]
```

## 一次登记与恢复

只在已授权主机操作。先停两套控制器和写者，核对远端活动机器、在途费用和旧账本。初始上限取**对账后的剩余额度**，不能重复授予旧预算。使用私有本机持久盘。未登记的既有安装仍按原单协议 V1 配置运行，V4 生产分配保持关闭。任一登记标记存在时，另一份丢失、被替换或不可读都会阻止新的 V1 认领。禁止删除标记来恢复服务。

从总仓源码目录执行下列本机命令。部署时改用核验过的同一发布目录内的脚本和解释器。控制记录从标准输入传入，长度不超过 4096 字节，必须由本机管理员独立构造。示例上限仅供隔离演练，没有连接任何供应商。

```bash
printf '%s\n' '{"action":"initialize","limit":"3"}' |
  python3 -I -B scripts/research_control.py --root "$FERTILE_ROOT"
printf '%s\n' '{"action":"balance"}' |
  python3 -I -B scripts/research_control.py --root "$FERTILE_ROOT"
python3 -I -B scripts/research_control.py --root "$FERTILE_ROOT" < "$PRIVATE_CONTROL"
```

| 输入或存储 | 含义 |
| --- | --- |
| `action=publish` | 必填 `protocol`、`id`、`sha256`、`limit`、`expires`。V1 另填 `hosted_use`，取 task_id 与清单摘要。V4 取 request_id 与计划 key，禁止传入 V1 托管证明。上限是十进制文本，最多六位小数。截止为 UTC 秒整数。不得从任务体复制自授的上限。重复发布必须完全相同 |
| `status / pause / resume / cancel / revoke` | 当前两协议必填同一组 `protocol`、`id`、`sha256`。返回授权、代次、到期和运行状态。取消、撤权不可逆。已发布的报告需另行核对当前授权 |
| 历史 `status / pause / cancel` | 只填 `protocol` 和原请求 `sha256`，写操作另传 `expected_revision`。只在 `data/research/research-v2/requests.sqlite` 已有请求上追加受限控制。相同重试幂等，过期版本拒绝。即使投影损坏也能减权。返回 `remote_confirmation=unknown`，必须由原发布者同步并核实 |
| `released` | 另传 `generation`、`receipt_sha`。V1 由本机在 Finance 确认释放并落终态后记录。崩溃间隙仅由管理者查清远端和原始日志后补证，不接受任务自己断言的成功 |
| `settle` | 提交同一代次和释放凭证，另传唯一 `meter_sha` 与实际 `charged` 十进制 CU。计量摘要指经独立核对的单次明细。账本校验绑定与唯一性，不能验证供应商账单真伪。超支照记，余额允许为负，证据不足继续冻结 |
| `data/research-dispatcher/admission-v1/research-admission-v1.sqlite3` | 目录 0700、文件 0600。原子认领并预留，`leased` 到期或撤回可重新认领。只有当前 worker 和代次能切换到 `started`。已经启动或仅有释放回执时保留全额，`settled` 后只计实际消耗。读数单位为百万分之一 CU。上限约束准入，不是云端硬停计费保证 |
| `data/research/drive-colab/admission-v1.id` | 与数据库中的安装标记必须一致。升级维护锁同时保护两处。任何新认领、释放、计量或日志变化都会阻止自动回退覆盖状态 |

V1 执行前仍要求本机独占及原研究账户空闲。V4 清道夫保留全部服务端计数，只允许停止本机同账户、可定位且未预先存在的活跃记录。两个协议都可能使用 `research-` 前缀。身份不明时保留机器并告警处理。建议分开研究身份。断电后先回收，再核对终态、费用和待发回执。启动后失去确认时禁止靠超时重发。回退时先停写者、核对旧版能理解的状态和两处私有冷备，存在差异先人工对账，保持付费入口关闭。通用备份不能作为准入库的恢复源。普通本地和异地研究快照都不携带安装标记。覆盖恢复还须独立检查整个目标目录，拒绝替换准入库或安装标记的上级目录。

### 核对 V1 托管用途

登记后的 V1 需要本机管理者在批准前核对每个来源的权利、精确数据范围、留存期限、研究账号实际可读的整个数据池和收发目录。检查账户所有者、用途、托管执行、跨设备、明文存放与结果交付。不要把一个任务获准使用的分区同未经许可的数据放在该账号可读的同一个空间。原有的历史归档许可、`approved_research_data` 和运行预算仍单独核对。旧单协议安装没有此附加检查，未核定许可时应保持外发关闭。

在控制命令的 `hosted_use` 对象中填写下列字段。只在主机私有目录内保留获批准据和对应关系。外部清单与任务代码不能写入这些字段。

| 字段 | 依据 |
| --- | --- |
| `route_sha256` | 按顺序取 `colab_account_sha256`、`research_in`、`research_data` 和 `research_out` 的已核对值。后三项取真实根目录 ID。用 [hosted_route](../scripts/research_admission.py) 计算这四个字符串组成的紧凑 JSON 数组的 SHA-256。更换任一项都要重新核准 |
| `ibkr` | 仅当任务要求当前 V1 的标的行情时填写。值是覆盖该用途、任务、账号、全部可访问资料与有效期的独立获准记录的 SHA-256。普通个人 API 权限不能作为共享盘批准 |
| `thetadata` | 仅当任务要求当前 V1 的期权行情时填写。按同样规则独立核对，不从期权权限推定股票、指数或外发权限。混合任务两项都必填 |

管理者核对原件并保证 `expires` 不晚于任一相关许可的截止时间。摘要只能绑定已经核对的证据，程序不能据此判断合同真伪。不能把任务清单自身的摘要当授权。撤权后立即执行 `revoke`，核对远端会话和已写对象，按条款另行处置已传数据。进入任务、读写每个数据池文件和认领时都复核授权。远端认领写回后，执行端在申请、上传和执行前继续核对本机授权。若写回期间已撤权，则取消本次尝试，不申请机器。若申请期间撤权，停止后续上传和执行，仍回收会话。已启动的代次保留预留，待确认释放和独立计量后结算。已启动的网络请求可能完成，撤权无法追溯撤回。发布者即便允许部分标的，也不能在缺少另一来源授权时跳过核验。路线或来源不符会留下 `BLOCKED / permission`，不会创建新的托管尝试。未登记任务仍可取消，原运行证据可查，已启动任务的回收与计量不能因权限到期而丢失。

## 数据语义与来源边界

研究节点安装包可带依赖自检、离线切片和清洗回执读取代码。生产机准入库、管理命令、协调器路由与按需访问供应商的采集器不随节点分发。旧版和新版 `collector_store` 读取依赖不同。保留拆出的本地 `watermark_io` 文件操作和已验证宏观归档的 `macro_dataset` 只读转换。路由测试在全新隔离解释器中从精简包调用 `extract_macro_archive_records`，核验空集、非空修订、隔离记录和双副本归档的三个时钟。仅导入快照模块无法检查延迟加载的转换器。投影服务、FRED 采集器、官方来源网络访问、Databento 付费补数和行情终端均保持排除。安装包允许的模块仍以已锁定提交中真实存在的文件为准。

旧节点从归档回读历史期权时，`ingest_continuity` 通过 `ingest_snapshots` 读取表结构。后者在导入时就依赖 `data_layer/backfill.py`，因此[精简安装包](../scripts/node_runtime.py)保留这个本地准入模块。离线回读不启动补采，生产机采样器和供应商采集入口仍被排除。[隔离演练](../tests/node_acceptance.py)用空缓存验证已安装子集可以恢复合成的宏观和期权记录。

回读归档时，`ingest_archive` 通过 `source_plan` 引用 `equity_products.py` 中的 EQUS 产品定义。[隔离导入测试](../tests/research_candidate.py)核对这两个模块均来自精简包，同时检查包内没有 Databento 客户端、实时接入或历史采集模块。产品定义中的起始日期不代表数据授权。

单来源即可核对无前视。从原始输入到因子、选择、训练、缓存与重放，固定会话日历、决策时间和时钟。公开可见性与实际接收时间分开。改变迟到的输入，不得改变其可见前的因子值或选中项。不能从事后历史下载推断当时的网络延迟。

| 资料 | 可用证据和约束 |
| --- | --- |
| 期权 [ThetaData Options Pro](https://www.thetadata.net/pricing) | [订阅表](https://thetadata.net/docs/Articles/Getting-Started/Subscriptions.html)的 Options Pro 最早访问日为 2012-06-01，并发请求数 8，实时报价最多同时订阅 15,000 个合约。全市场成交流不包含所有独立报价。实际可用区间还取决于挂牌、数据覆盖和授权。[独立历史报价](https://thetadata.net/docs/operations/option_history_quote.html)按单日、精确合约、tick 请求 OPRA NBBO。行权价在 REST 请求用美元，流式原始定点字段按其协议解析。保留美东夏令时、买卖量、条件、交易所和可证明的顺序。价位显示量只能限制假设下的模拟成交。[成交配对报价](https://thetadata.net/docs/operations/option_history_trade_quote.html)没有无成交期间的变化，不能用来还原完整订单队列、实际成交或同毫秒内未提供的顺序 |
| 当前 ETF [IBKR 历史柱](https://www.interactivebrokers.com/docs/tws-api/doc/md/historical-bars) | `TRADES` 按拆分调整，`ADJUSTED_LAST` 还调整分红。还原当时行权价距离需另有可审计的原始价或时点调整因子。历史成交量会过滤部分组合腿、大宗和衍生交易。逐次核对股与手、交易时段和提取日期。[历史限制](https://www.interactivebrokers.com/docs/tws-api/doc/md/market-data-limitations)列出 30 秒及以下历史柱通常不能回溯超过六个月，也不提供已到期期权的历史数据。分钟柱内的路径、排队和到达时可成交量不可由 OHLC 推出 |
| 候选 ETF [ThetaData 股票历史](https://thetadata.net/docs/operations/stock_history_ohlc.html) | 独立核对 Stocks 订阅、标的、历史、条件与许可。[Stocks Pro 覆盖](https://thetadata.net/docs/Articles/Getting-Started/Subscriptions.html)中 UTP 可追溯至 2012-06-01，仅 CTA 的标的如 SPY 从 2020-01-01 起。历史接口须固定 `nqb`（默认 Nasdaq Basic）或 `utp_cta`（合并市场），股票流式数据来自 Nasdaq Basic。两者成交量不能直接拼接。区间起始标签须转换成收盘可用时间。期权订阅本身不证明股票权限，不能默认替换 IBKR |
| 候选期货 [Databento CME Globex](https://databento.com/docs/datasets/glbx-mdp3) | 区分逐笔委托 MBO、聚合最优档 MBP-1、按成交配对的 TBBO 和采样 BBO。CME [历史回补](https://databento.com/blog/CME-history-extended-to-2010)在 2017-05-21 前最高为 MBP-10，带接收时间质量限制。VX 属于 [CFE XCBF.PITCH](https://databento.com/blog/introducing-cboe-futures-exchange-cfe)。[CME 方案](https://databento.com/blog/introducing-new-cme-pricing-plans)仍允许按用量购买历史。Standard 的具体交易所、模式和包含历史需逐项按订阅复核。缺口先区分本地副本、已包含历史与另行计费区间。数据集最早日期不能代替授权范围。回测用到期合约及当时乘数、最小变动和交易时段，连续合约仅在换月规则已冻结的分析中使用 |

[期权 OI](https://thetadata.net/docs/operations/option_history_open_interest.html) 通常在次日约 06:30 ET 公布，表示上一交易日收盘情况。无消息不能补成零，研究使用每条记录实际可见时间。[历史二叉树 Greeks](https://thetadata.net/docs/operations/option_history_binomial_greeks_first_order.html) 可提供合约自身中价、另一方向、插值或外推等不同来源的 IV。按[定价说明](https://thetadata.net/docs/Articles/Data-And-Requests/Option-Greeks.html)固定求解器版本、行权方式、利率与分红口径及底层时间。有缺口时不自动换模型或替代条目。IV 和 OI 都不能充当成交报价。

先匹配交易日及交易时段、精确合约、复权版本、数量单位、采样、时钟定义和 UTC 纳秒。`crosscheck` 只对齐后精确比较，保留 `match`、`disagree`、`incomparable`、`no_cross_source`、`primary_missing` 和 `reference_missing`。第二来源只用于核对，不能改写主来源或补成零值。供应商提供查询能力不等同于允许明文归档、跨机、转交 Colab 或再分发。

### 将订阅能力和本次用途分别核准

- [IBKR 的 API 常见问题](https://www.interactivebrokers.com/docs/market-data/faq)第 1 至 9 项说明，历史柱与实时数据适用同一使用限制。按有效协议为本人 IBKR 经纪账户交易相关分析在本地保存。禁止把数据放入共享盘或第三方可访问的系统，对创建或分发衍生作品、模型和输出也有限制。受支持的 AI 连接有指定条件，不能推及任意外部 Agent。核对实际签署的 GFIS 协议和 API 补充条款。未取得覆盖托管用途的额外权利时，真实 ETF 数据保留在获准本地环境，外部只用合成数。[平台内行情权限](https://www.interactivebrokers.com/docs/market-data/tws-data-vs-api-data)也不能替代 API 权限。
- [ThetaData 个人条款](https://www.thetadata.net/terms-and-conditions)第 1、2 节限制用途、归档、复制、自动提取和衍生使用。[官方 FAQ](https://www.thetadata.net/faq)介绍 Pro 的平面文件下载。逐产品、交易所和具体用途核验合同，特别是跨机、授权研究端、云环境和退订后留存。[Terminal 的单 IP／连接限制](https://thetadata.net/docs/Articles/Getting-Started/Terminology.html)与请求并发数也要分开核对。
- [平面文件说明](https://thetadata.net/docs/Flat-Files/Getting-Started.html)和[期权报价字段](https://thetadata.net/docs/operations/option_flat_file_quote.html)说明当前单独报价文件按分钟去重，`interval_ms_of_day` 是采样边界，`quote_ms_of_day` 是报价自身时刻。没有更新的分钟可能无行。配对文件只跟随成交。两者都不能在价格不动、买量变化时还原 250 毫秒的送达状态。需要有权读取的独立逐笔报价和连续性证明。无法证明时保留缺口。
- [Databento 实时许可表](https://databento.com/docs/portal/live-data)按场所、个人、商业、显示、非显示及分发区分。CME 的个人 Standard 条目有两台设备限制，CFE 另列。方案名称不能证明特定历史区间已包含或允许远端计算。[历史估价](https://databento.com/docs/api-historical/metadata/metadata-get-cost)会考虑套餐优惠，仍需按账户、合约、schema、时段和总额核准。

## 验收顺序

在固定提交的干净工作树中执行。只读与矩阵检查用 Finance 锁定的解释器和依赖。策略模式另在已批准的安装中运行，`EXPECTED_RELEASE_ID` 由外部可信发布记录提供。自检读取已安装解释器、数据依赖和适用的发布证据，不获取凭据、不安装包、不触发交易。代码签名核验沿用安装与发布流程。

```bash
python -I -B scripts/research_validation.py --task read
python -I -B scripts/research_validation.py --task matrix
python -I -B tests/research_admission_test.py -v
python -I -B tests/research_validation_test.py -v
python -I -B tests/research_routing_test.py -v
python -I -B tests/e2e_closed_loop_acceptance.py
"$B/runtime/venv/bin/python" -I -B "$B/fertile/scripts/research_validation.py" \
  --task strategy --release-id "$EXPECTED_RELEASE_ID"
```

精简研究节点没有部署目录和策略二进制，命令改用 `"$B/runtime/venv/bin/python" -I -B "$B/scripts/research_validation.py" --task read --release-id "$EXPECTED_RELEASE_ID"`，也可选 `matrix`。离线制品取独立批准的发布 ID。源码安装在验收时另行保存并批准节点清单的 `release_identity.fingerprint`，不得从待查主机反向取值作为批准。自检重算清单摘要、解释器与已安装依赖树，核对构建目标、Python ABI 和原生包证据。缺批准或证据不符返回 `unverified`。精简节点的策略入口始终关闭。

[候选验收](../tests/research_candidate.py)只接受审阅过的本地 Finance 源码和该版本的合成夹具。运行 `python -I -B tests/research_candidate.py --finance "$CANDIDATE"`。若未传路径则使用 gitlink 检出的 Finance。缺少任何依赖时逐项报告 `unavailable` 并退出 2，不自行下载或切换分支。旧版 Finance `45b776a0` 早于下列修复。独立检出联测后记录候选完整 SHA、依赖和启用条件，仅在获准的 [bumpversion PR](release.md#普通集成与版本准备) 中更新正式指针。脚本同时在临时目录按实际研究节点清单筛选源码，用全新隔离解释器复核策略、组合、离线覆盖及报价等读取路径。缺少任何必需模块或夹带采集、协调入口均验收失败。该步骤需要获准的本地依赖，也不代表批准运行策略。

1. Finance #270 更改同一批迟到价格，比较同一决策点的全部因子面板。#271、#272 从采集器表结构读合约身份、时钟、双边量及报价来源。成交配对行保持不可执行。
2. Finance #273、#245、#274 演练独立报价、质量回执、复读、撤权和隔离发布。24 张卖出订单按到达时可见 18 张买量模拟，剩余 6 张继续占用风险。按实收时钟没有合格报价时成交为零。
3. Finance #267、#275 在固定快照上核对本机列合计、行数、尝试和结果摘要。空分片、模拟校验、无观测、未确认释放、没有合格报价及未决退出分别阻断。合成产物始终保留 `ranking=false`。即使阻断列表为空也不构成策略审批。
4. Finance #276、#277、#278 分别独立验证标签、缓存、实际设备与回退。#281、#282、#283 另核对共享交易日和资金路径、首次分歧及离线重建级别。运行反馈按总仓 #158、Finance #266 和 #267 的可用证据核对，不臆算缺失的请求或成本。
5. 只有子仓主线提交可进入正式 gitlink。依次核对 Finance → Web → 前端的生产者提交、各自生成客户端与总仓快照。在临时工作树运行 `bash scripts/contract-diff.sh --write`、`bash scripts/contract-diff.sh --check-integration-pins` 与 `bash scripts/contract-diff.sh --check-pins`。锁定的 Wheel 必须按[发布规则](release.md)复核双模式制品和报告。任何一处不一致都不发布。保留上一个获准版本和停止写入后的冷备，通过 [回退演练](../tests/research_validation_test.py)验证新费用与认领不会被覆盖。

## v4 列计算准入与复核

新计算由研究 Agent 通过专用 Drive 投递 v4 规范计划。旧研究机的离线包不携带生产调度、控制端行情补缺入口或私有课题索引。先核实投递回读和计划摘要。生产控制器只从 `research-in/plans` 发现任务。常驻节点和旧任务包只处理按原授权恢复的历史工作。Web 只读研究结果。快照发布、主机认领、计算结果和课题采信分别验收。

旧版 Finance `45b776a0` 缺少独立列程序和输出校验。此版本继续阻断新会话并回收旧会话。以下入口还要求包含 [Finance 计算证明](https://github.com/viramoon/finance/pull/290) 的受审安装，不会自动升级组件。

1. 管理者在停止新增派单期间按上文登记本机准入账本，按计划的 request_id、规范摘要、上限和失效时间发布 v4 准入。另备有效的手动授权或政策、匹配原目录和账号的许可、开发快照、隔离的调度器和锁定 Wheel。主机准入与付款许可都必须有效。重新生成隔离的 systemd 单元，额外只读挂载安装标记文件。标记缺失或所指安装不一致时停止派单。
2. 本机所有者在私有目录 `secrets/research-dispatcher-grants` 下按完整计划摘要放置后缀 `.program` 的受审 JSON，0600、至多 64 KiB。它不能由收件箱写入，不含私有研究笔记。字段仅允许下表所列各项。计划、程序文件或账号改变均须重新审核。
3. [主机控制器](../scripts/research_managed.py) 按真实版本构造固定列程序，拒绝模拟、保留集、不合时点或未获托管许可的输入。首次申请会话前持久认领及预留，每次申请、上传和执行前再查有效期、健康和撤权。停派后仍保留下载及回收能力。若中途失联，停止进一步执行，保留原代次与预留，先按主机恢复步骤独立对账。
4. 逐分片核实程序、输入、尝试、输出、停止状态和本地证明。对照专用输出目录中 computations 下按程序和完整计划区分的报告，核验列计算实际观测及回读内容。服务器与本地会话状态都证明释放后才记 released。执行过程中停派或撤权，仍核对已完成的结果和服务端释放状态，保留预算等候结算，撤权后不采纳结果。按原 status 操作读取 release_sha，配合独立计量用 settle 记账，不以计划估价结账。仅有列计算回执不能用于策略排名，也不会关闭研究课题。

| 字段 | 本机审核依据 |
| --- | --- |
| schema、plan | approved-column.v1 和完整规范计划摘要 |
| input、column | 计划内固定输入的 canonical_uri 和 Finance ColumnProgram 白名单内的列 |
| worker_sha256 | 独立核准的锁定 shard_worker 程序字节摘要 |
| route_sha256 | 同上 hosted_route，四项依次为调度账号摘要、research-in、research-dev 和 research-out 的根 ID |
| metadata | 计划引用中未走开发快照的全部 Envelope 对象数组，例如标的集合。按受信目录原样核对，不能替代开发快照或自行扩大许可 |

神经训练和矩阵程序使用各自的审批字段，分别见[神经训练](hosted-neural.md)和[矩阵程序](hosted-matrix.md)。

在仓库中运行 `python3 -I -B tests/research_managed_test.py -v`。本机替身验证识别旧版、授权中断、回读不符、失联和重复计量，不连接真实账户。对兼容版本另按候选验收复验快照读回、列程序和分片。回退前停止派单，先核对所有授权、在途、结果和释放，保留私有配置、安装标记和账本。
