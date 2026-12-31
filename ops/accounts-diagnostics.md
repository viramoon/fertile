# 只读账户与诊断归档

面向独立的单用户实例。三个开关彼此独立，安装或升级后不会自行开始读账户、发出委托或上传日志。先按[运行手册](ruler-runbook.md)检查当前版本、持久根、挂载与权限。以下文件相对 `$FERTILE_ROOT`。使用实例运行用户，先设 `umask 077`。凭据不能放进仓库、公开环境配置、命令行或排障材料。

## 第一步，核对权限和来源

| 功能 | 在 config/runtime.env 中设置 | 独立私有输入 |
| --- | --- | --- |
| 生产双通道 | 生产角色自动准备，`FERTILE_ENABLE_ACCOUNTS=0` 显式关闭 | 通过[管理页面](host-setup.md#双通道与执行账本的许可核对)保存后开始核验 |
| 手工来源 | `FERTILE_ENABLE_ACCOUNTS=1` | `secrets/accounts.json`，本用户 0600，目录 0700。填写别名、来源、模式、账户类型、计价币种和账户范围 |
| 观察 | `FERTILE_RUN_MODE=observation`。默认为 `normal`，排障可选 `debug` | 无需券商或云盘凭据 |
| 日志异地副本 | `FERTILE_LOG_REMOTE=private_logs:observation`。默认留空，仅本地 | `secrets/diagnostics.env` 与 `secrets/diagnostics-rclone.conf`，本用户 0600。具体设置见下文 |

配置格式、轮询间隔、历史补录、合约乘数和合成输入示例见同发布 finance 的[账户说明](https://github.com/viramoon/finance/blob/main/docs/accounts.md)。单实例最多 24 个别名，不要重复导入同一个经济账户。密钥轮换保持原账户身份。更换账户另设别名，移除后停止展示，私有账本不会自动擦除。报表、标注和密钥放在私有目录，不能放到普通备份、代码库或静态资源目录。API、Web 不读取此配置。各进程共享实例用户，参数隔离不能替代主机安全措施。

- 受管 Paper 和 Live 分别登录，账户采集共用 Finance 进程。登录、建账不发单。账户清单热更新，普通回放保持隔离。
- 以下仅适用于原有单通道手工部署。配置 `FERTILE_MARKET_SOURCE=ib`，`secrets/ibkr.env` 写明账户模式和唯一允许账号，Paper 模拟账号也需填写。Paper 端口 4002，Live 端口 4001，均限 IPv4 回环。指定 `FINANCE_ACCOUNTS_PYTHON` 为安装了同一发布 `finance/scripts/requirements-paper.txt` 的独立 Python 3.12 解释器绝对路径。专用 client ID 默认 97。旧网关不支持核实只读开关时，只允许受管 Paper，并提示核查。Live 必须核实只读。该进程不使用独立 Paper 下单网关。
- Paper 要核对试跑账本，配置 `options.reconcile_paper`，保证账户、计划与回报可对应。跨客户端的成交可见性和历史天数受 Gateway 限制。用完整本地 Flex XML 补齐可核实的执行与资金变动。确认未知时人工复核，不会重发。不得用试跑授权接实盘执行。
- Binance 国际站现货和 USD-M 分开，限 USDT 计价。只用禁用交易、提币和资金划转的读取密钥，限制来源 IP。按指定交易对查询，记录范围有限。Hyperliquid 按地址分别读传统账户现货与主永续，限 USDC。不要提供签名私钥。未启用统一保证金、多交易所下单或调拨。
- 本机报表 `statement` 可用于离线实测前演练，环境选 `simulation` 或 `backtest`。不要将虚构持仓并入实盘。首次接入前的成本、非本币手续费、未覆盖流水等信息缺失时，部分盈亏或收益率可能为空。

## 第二步，开启持续观察

- Normal 保留原巡检和 Paper 证据。单独启用日志异地副本时还会采集巡检心跳、归档状态和失败检查项。
- Observation 适用于首月。记录已闭合输入、指标预热、筛选和风控原因、目标、执行或拦截、只读轮询与对账状态，以及已知巡检项。策略证据关联到同一计划与信号时钟的追踪号。
- Debug 加入可用的数据年龄与耗时，单位分别为毫秒、微秒。不会开启原始 SDK 报文、请求体或逐笔行情日志。切回 Observation 需重启对应进程。

在[首月试跑](paper-trial.md)的独立行情桥、决策和执行终端中同时显式导出 `FERTILE_RUN_MODE=observation`，确认数据根相同。受管进程由服务计划注入配置。模式开关不会启动交易进程。试跑继续要求 `FERTILE_BACKUP_REMOTE` 为空。

```sh
control="$FERTILE_ROOT/current/fertile/scripts"
"$control/diagnostics" check
"$control/fertile" status --json
```

`check` 离线检查路径、公钥与二进制，未验证网络或远端可写。按[运行手册](ruler-runbook.md)的停启检查执行 `fertile ensure-up`，账户和归档进程启动前分别做离线校验。修改私有主文件或开关后重建计划。受管读取接口与采集器校验同一配置版本，重启切换期间不展示旧版本快照。更新主文件后单独重启旧 worker 会被拒绝。systemd 实例开启账户后，单元会固定主配置与适用 IB 文件的元数据摘要。变更后需停止目标，按[普通服务器说明](../deploy/linux-server.md)重装挂载和单元并让读写进程一起切换。完整 Paper 验收使用 supervisord 与 healthwatch，独立 systemd 服务不能替代巡检样本。单实例只运行一套进程管理器。

## 第三步，验证是否正常

- 管理员进入 `/portfolio`，或直接选 `/portfolio?portfolio=accounts`。检查来源、交易环境、计价币种、最后估值和数据覆盖提示。停更超过三个刷新周期的快照排除于总计。分批成交按 FIFO 匹配。展开一笔平仓检查费用、可归属资金费、滑点和持有期。对照净转入和收益日历，避免把入金计为利润。持仓与组合风险沿用所选账户。多账户合成示例使用 `?portfolio=replay&view=accounts`。
- 检查 `accounts:fresh`、`accounts:reconciliation`、`diagnostics:recording`、`diagnostics:sync` 和对应进程。巡检只留计数与状态。零笔委托的无冲突结果不能证明已跑通成交链路。另核对 `paper-report` 的必检项、窗口和样本覆盖。若发现回报未知、委托或持仓不符，先停止独立执行再核对源账本。
- 云端归档按 UTC 小时分段，刚结束的小时等待两分钟。确认 `encrypted_remote`、`checked_ms`、`last_verified_ms`、`pending`、`errors` 和最近对象回执。同步进程每 5 分钟写入独立心跳并在整点切段，即使没启用巡检，也会产生可验证的加密小时段。首次成功前没有远端可用性证明。已绑定归档的本地源消失后，先按待确认摘要查验云端。未确认的缺件持续告警，不会擦除上一份已核实的回执。心跳或积压超过 15 分钟、存储异常、归档错误均需调查。网络失败独立退避，到 8 分钟封顶。持续积压先看磁盘和凭据，不要清空队列。

```sh
"$control/diagnostics" status
"$control/diagnostics" report --days 30
# 从 latest_by_event 或 Paper 对账展开行复制追踪号
"$control/diagnostics" trace "$TRACE" --days 30
# 仅在已启用并绑定异地副本时列出本机确认回执。纯本地模式跳过此命令。
"$control/diagnostics" list
# 仅在已配置 Paper 试跑的实例上验收
"$control/paper-report" --days 30 --format text
```

`report` 按事件行计数，包含最近的追踪号及失败巡检次数。出现重复轮询时并不等于独立委托数。缺少记录、分段异常或 `truncated` 要单独调查。查询只读本机数据，单追踪号最多显示 1000 条。交易月份是否达标仍以完整试跑报告、券商回报和人工核对为准。

巡检项 `diagnostics:finance` 在观察或调试模式下按活动窗口逐小时核对本机 Finance 日志，每个小时段只检查末尾 512 KiB。窗口从完整行起始时保留该行，落在一行中间时跳过残片。检查范围内的完整行都要通过字段、时间和原因码校验。窗口外的记录可用上面的 `report` 和 `trace` 回查。

Paper 的指标、决策与执行证据须来自同一追踪号，可以跨小时，分钟输入还要求已发布的行情记录。网关积压 `gateway_backlog` 和无效报文 `invalid_gateway_message` 会计入报告，后续记录照常核对。这两种错误都不能证明执行完成。遇到未知原因码时按下节检查读取器版本。

开发者可在总仓根目录运行 `python -I -B tests/benchmark_diagnostic_events.py`。该脚本用 3,600 个不同追踪号的合成记录，在临时目录测量七次扫描的 CPU 时间中位数，另测一次 Python 内存分配峰值。

## 诊断版本切换

新旧分钟策略的事件写入同一数据根的 `private-diagnostics/finance-*.jsonl`，与策略同步目录及本机缓存相互独立。记录版本仍为 1，旧版读取器不认识 `paper_reference_wait` 等新原因码，可能使巡检失败、报表遗漏同小时后续事件或阻断该分段的归档和恢复。

1. 开启新写入前，先确认巡检、报表、归档和隔离恢复工具都能校验新增原因码。检查实际服务固定的发布和控制器版本。在隔离环境演练混合小时的回查和恢复，核对新旧事件数、后续事件、`invalid_segments=0` 及原始字节。
2. 只回退策略时，恢复原策略专用目录和缓存，保留兼容两种事件的诊断读取端。若必须连读取器一起回退，先在维护窗口停止相关写入与同步，确认进程已停，完整保全原私有诊断目录、归档绑定、对象回执和未上传分段。按[加密恢复](#私人-drive-与加密恢复)使用兼容版本在独立实例核验。未能隔离含新事件的分段和对应归档前，不要让旧读取器接管。
3. 不能通过删除或改写记录、跳过未知字段、放宽白名单来完成回退。隔离验证不得使用原实例的活动写端或复用其发布目标，不得新建交易账本来重置当日额度。复原后核对完整追踪和积压，按[试跑步骤](paper-trial.md)先对账再恢复跟随。

## 分钟策略排障

用 `FERTILE_RUN_MODE=observation` 排查阶段和原因。需要时才切到 `debug` 查看耗时。先在原试跑数据根按[初始化说明](paper-trial.md#初始化与不下单检查)加载同版运行环境，然后读取摘要。无需配置执行账户。

```sh
"$finance/finance-strategies" report --last 60
"$finance/finance-strategies" report --trace "$TRACE"
"$control/diagnostics" trace "$TRACE" --days 30
```

先对照预热进度和缺值数，再按子策略顺序看进入、退出投票（`+` 成立、`-` 未成立、`?` 缺值）、持有分钟、冷却和约束。区分无目标、零目标与多头。`attempt` 为最近一次非探测尝试，`probe` 单独保留最近一次空闲核对，`order` 对应同一计划和信号时间的本地委托。没有记录、没有账本、启动时未进入跟随都不能证明未下单。多个 Paper 账本时拒绝猜测。发现 `inconsistent_ledger`、`ledger_clock`、未决、部分成交或持仓不符，先停止执行并按原账户核对。

角色计划先检查 `match`（历史、合成或未匹配）、`reference_count` 和 `reference_lag_ms`（最迟参考观测相对该分钟结束的毫秒数）。没有参考时延迟记为 0。汇总值不能单独定位具体哪条参考延迟，须在本机对照各源的订阅和水位。常见的停止位置如下。

| 看到的原因 | 先做的检查 |
| --- | --- |
| `paper_binding_required`、`binding_not_pinned` | 核对模板、云盘回执、版本和本机固定的计划文件。仅下载请求不产生审批 |
| 预检返回 `strategy_not_verified` | 确认 `--minute-plan` 指向数据根外的 0600 独立文件。核对规范字节、缓存中的版本回执和本机固定记录。旧窗口或另一个实例的缓存不能替代本次文件 |
| 预检返回 `unapproved_target` | 核对执行授权中的计划摘要、当前决策窗口和唯一目标合约。即使只读探测也不能把参考加进授权表 |
| `minute_plan` 缺失、`cache_only` 或 `not_checked` | 保留脱敏预检回执。核对执行器版本，使用显式计划重做离线检查，确认 `verified` 后才进入只读探测 |
| `paper_backtest_mismatch`、`strategy_digest_mismatch` | 逐个核对选定记录的全部角色和文件摘要。停止使用有冲突的版本，保留原文件 |
| `missing_subscription_boundary`、`paper_reference_wait` | 检查采集器版本、本次订阅开始、全部参考连接和同一闭合分钟的进度 |
| `paper_reference_unavailable`、`invalid_paper_reference` | 查同分钟时间戳、许可、配置、指数席位和两类行情权限。历史分钟拒权后当天不能靠重启恢复凭据 |
| `stale_signal` | 按信号原始时间与执行检查时间计算年龄，核对策略外的 `max_signal_age_seconds`。参考数据的 90 秒上限不延长信号寿命。对比最迟参考到达、决策、风险和执行阶段，定位延迟。不要重写时间戳或重发旧信号 |
| `invalid_minute_sequence`、`minute_gap`、`feed_changed` | 比对已处理前缀与原目录，核对修订、切换和断点。不要删除账本或把回填数据改作实时数据 |

可提供经人工检查的摘要、同追踪号的诊断、试跑窗口、时区和发布版本。全量因子值和报价留在本机，不发原始数据库、路径、凭据、策略正文或账户标识。同步异常只记录固定错误码和数量，不要复制授权或 rclone 原始输出。

### 如何定位同一笔信号

从事件中取 `trace`（32 位小写十六进制）。按时间保留故障前后各几分钟，并用单条摘要对照。先读 `order` 再判断能否继续。重复核对可能使 `attempt` 变成 `checked`，它只表示本轮检查完成。

| 观察到的状态 | 在本机核对什么 |
| --- | --- |
| `target=none` | 比较 `warmed` 与 `required`，确认是否还在预热。缺少分钟时查采集器就绪检查中失败的具体项目，单看 503 无法区分行情过期、补录未完成和心跳未发布。 |
| `target=flat` | 查看 `gates` 及各子策略 `reason`，核对提前收盘、跳空、振幅、回撤锁定或退出投票。另查账户余仓。 |
| `order=position_value_limit`、`session_buy_count` 或 `session_buy_budget` | 该次买入被挡，核对限价估值、纽约交易日内已预留次数和金额。保留当日账本，继续检查后续减仓。 |
| `order=pending`、`attempt=order_unconfirmed` 或 `attempt=execution_unavailable` | 暂停发送。在原账户和账本完成只读核对，先排除未知成交。不要通过修改版本、清空数据根或重启来重发。 |
| `gateway_backlog`、`invalid_gateway_message` | 前者表示网关消息积压超限，后者表示上一条消息未完成解码。两者都会中止本次会话。保留同一追踪号的后续记录，先在原账户核对未决委托与成交，不能据此判定委托成功或重发。 |
| `probe=probe_offline` | 查看后续探测是否恢复，保留同一条信号的尝试与订单状态。探测掉线无法说明委托成败。 |

### 同步与固定版本的日志

先在 `scripts/fertile status --json` 查看 [`strategy_mode` 和 `state`](../docs/configuration.md#私有分钟策略同步)。`auto_pull` 下首次无配置时进程为 `disabled`，已有本机绑定后配置丢失则为 `needs_credentials`。授权文件不安全时为 `invalid_credentials_permissions`。检查宿主工具和发行包可执行文件以排查 `missing_binary`。遇到 `missing_unit` 时检查服务安装记录。首次配置后仍在使用旧计划的 supervisord 可能报告 `CONFIG_DRIFT`，用 `scripts/fertile ensure` 重新读取配置。systemd 按已安装版本重启该单元。

同步进程的 `strategy_mode=unconfirmed` 和 `state=invalid_database_configuration` 表示控制器无法确认外部数据库配置，已暂停同步。先核对 Web 配置的权限、更新过程和回退目标。supervisord 检测到 Web 数据库配置文件被替换或改写时会报告 `CONFIG_DRIFT`，先停止原同步服务，核实目标再重建计划。同步进程只接收文件元数据，拿不到连接地址或口令。

巡检报告的 `failed_probes` 会统计 `service:finance-strategy-sync:process` 失败次数。查看本机服务状态可区分启动文件缺失、进程停止和 `CONFIG_DRIFT`。即使启动脚本已删除，仍要核对已安装的 systemd 单元是否在发布。进程正常运行也可能发生传输错误，须同时检查核验时间。

`finance-strategy-sync` 成功时输出本轮 `downloaded`、`uploaded`、`pending`、`verified` 和 `verified_at_ms`。这里的 `pending` 是尚未在远端核验的本机版本数，与委托无关。记录故障前最后一次成功、首次失败及恢复后的第一轮。失败时可能已有部分文件写入，保留现场并按内容核对。

断网、传输被拒或摘要不符时，这一轮会失败。本机上次核验回执和固定计划完整时仍可离线加载。只读端成功列出较少的文件或空目录时会按这次清单更新回执，未列出的本机版本仍保留，但重新加载时可能收到 `strategy_not_verified`。若 `verified` 突降或 `pending` 意外增加，暂停发布，核对 OAuth 可见范围、目录和预期版本，再用只读模式重新核验。不要依据进程存活或时间更新单独判定同步成功。

| 错误码 | 下一步 |
| --- | --- |
| `strategy_sync_busy` | 查是否同时启用了托管服务和手工同步，避免并发发布。 |
| `invalid_strategy_remote`、`strategy_transfer_failed` | 检查本机配置、令牌权限、目录可见性及网络。不要外发原始错误或授权。 |
| `strategy_remote_changed` | 暂停发布，确认绑定目录与本轮起止清单是否一致，检查其他写入端。 |
| `paper_version_conflict`、`strategy_digest_mismatch`、`noncanonical_strategy`、`duplicate_remote_object`、`strategy_readback_failed` | 先停发布，保留冲突副本，在私有环境对照原始规范字节和摘要。同一版本有不同内容时核清来源，修订必须使用新版本。 |
| 固定计划时出现 `strategy_not_verified` | 查该版本的核验回执和已批准摘要，恢复只拉取核对后再固定计划。不要手改回执。 |

## 私人 Drive 与加密恢复

仅在拥有私人 Drive 权限且数据用途允许时开启。使用独立的私人文件夹与独立 rclone 配置，仅一个与远端名相同的 `drive` 配置节。必须有私有 `root_folder_id` 与 OAuth 令牌，不接受共享盘。参考[原备份配置格式](../deploy/backup-rclone.conf.example)，改用独立名称和授权。凭据文件只填 `AGE_RECIPIENT` 和 `DRIVE_ACCOUNT`。使用原生 age X25519 公钥。在受控离线环境生成并妥善保存对应私钥，采集机只需要公钥与自己的云盘授权。恢复机临时使用私钥。私钥丢失无法解密。

默认使用 `/usr/bin/age` 和 `/usr/bin/rclone`，可以用 `FERTILE_LOG_AGE` 和 `FERTILE_LOG_RCLONE` 指定可信二进制绝对路径。CI 在本机测试 rclone 1.76.0。生产中不用本地测试 remote。远端名和前缀使用中性、无身份信息的路径。更换收件人或远端前先验证旧回执、导出可信清单、完成离线恢复演练，另建隔离目录和新归档，不能靠删除绑定文件绕过校验。

1. 本地 `private-diagnostics` 是账户同级独立私有目录，权限 0700，源文件 0600，未做应用层静态加密，建议用加密磁盘。普通 stdout、原始巡检 JSON、账本、持仓、价格、凭据、报表和订单明文均不上传。每小时每类源文件最多 32 MiB。超限需排查丢失记录和磁盘。默认本机保留 45 天，用 `FERTILE_LOG_RETENTION_DAYS` 设 1～365 天。
2. 校验固定字段后 gzip 压缩，age 加密。将待传摘要写入本机回执，再向 `diagnostics-v1/<随机实例标识>/<UTC 小时序号>/<密文 SHA-256>` 上传。云端能看到路径、大小和时间。读回密文字节核验成功后才记成功，删除到期源文件前再次校验。上传失败保留本地记录，远端没有自动删除。未启用远端的纯本地模式只按保留期清理。已有远端绑定时停用同步会保护待核实文件。
3. 服务停止时可手工执行 `diagnostics once`，每批最多处理 8 个待传或待复核分段。返回 1 表示仍有积压或错误，2 表示配置或命令失败。不要与常驻进程抢锁。保存独立可信的 `list` 输出，防止整机丢失后只剩远端文件名。公钥可公开，单靠远端文件名无法证明来源。
4. 在隔离恢复环境配置相同的加密远端。私钥用工作树和实例根外的单链接 0600 临时文件，输出目录为外部独立 0700 目录，输出文件必须尚不存在。从可信回执选 `object`，勿直接信任远端列表。校验密文、解密和重新校验结构后才发布输出。恢复结果只用于排查，不能导入交易或重放委托。事后移除临时的密钥与明文副本。

```sh
"$control/diagnostics" restore "$OBJECT" --identity "$IDENTITY_FILE" --output "$NEW_PRIVATE_FILE"
```

账户库位于 `private-accounts/ledger.sqlite3`，不在该日志归档或通用备份采集目录内。单独规划受控账本备份和恢复。通用备份和恢复保留 `private-accounts`、`private-diagnostics`、`market-radar` 和 `private-strategies` 四个目录名。不能将它们指定为备份来源或恢复目标，也不要把其他实例的数据根嵌入 `finance-state`、`catalog`、`config` 或研究目录。通用备份在采集范围内遇到保留目录会拒绝采集，原本排除的子树仍会跳过。遇到目录冲突时先停止变更并核实各实例的归属。恢复预检和正式恢复会独立扫描要替换的目录，包括备份通常跳过的隐藏或运行时目录。无法读取或发现私有目录时先解决冲突，不能强制覆盖。紧急停用时先关账户读取开关、停用进程并撤销访问权限。已绑定云盘后清空 FERTILE_LOG_REMOTE 会暂停同步，已上传的密文保持原状。继续本地观察时，每分钟检查一次，所有已封口日志（含此前确认的分段）都列为待复核并暂停到期清理，巡检会报告异常。留意可用空间。恢复原目的地后会核对原回执，补传暂停期间的新日志和变更分段。定期回读最近的两类密文，每小时再抽查一个旧对象。复核失败会持续告警，新小时上传成功也不会消除该错误。
