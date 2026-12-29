# IBKR Paper 首月试跑与验收

配套版本的 Paper 与 Live 均从[双通道与停单](host-setup.md#双通道与执行账本的许可核对)按账户绑定选择实际策略和标的，各自授权。下文仅保留旧版独立 Paper 试跑的核对方法。三源版已停用旧 IB 股票分钟采集。已有子账户绑定的通道不得并行启动旧委托，旧账本保留用于对账。

[巡检](monitoring.md) · [市场雷达](../docs/configuration.md#市场雷达) · [受管 Gateway](ibgateway.md) · [决策输入](https://github.com/viramoon/finance/blob/main/docs/decision-process.md) · [委托与对账](https://github.com/viramoon/finance/blob/main/docs/target-execution.md)

建议先有人值守跑完一个开盘和收盘，确认一次真实的 Paper 订单回报，再开始计算 30 天。交易日计数用纽约时区，日志和报告窗口用 UTC。系统可以无信号正常运行，报告会把稳定性和触发验证分开给出结论。

## 跑之前确定边界

当前 IB 静态参考模式仅按实际批准且在有效期内的参考合约检查行情。入场前先核对雷达预算，全部可用席位标为核心，其他分组与滞留额度为零，扫描榜、持仓保护、本地历史均停用。巡检把扫描和普通股票指标标记为跳过，月报明确注明盘后复盘等能力未验证。断流、超容量、缺日、行情时效和委托对账要求保持有效。报告中的通过仅表示对已启用能力的验收结果。

`paper_scanners: auto` 在静态模式不要求榜单，在旧版试跑要求十榜。若计划要求榜单，不能使用当前静态实例验收，显式设置正数会报告配置不兼容。跨不同采集模式的证据应按日期分段，旧记录保留历史验收规则。下表中扫描、股票指标及复盘仅适用于旧版试跑。

| 路径 | 范围 | 验收方法 |
| --- | --- | --- |
| 只读采集 | 核心 IB 标的分钟线，雷达的实时池、日线、扫描榜、ThetaData 逐笔及到期目录 | 按来源核对新鲜度、活跃分钟及有效覆盖 |
| 信号 | RSI、突破、VWAP、快速涨跌、扫描榜、0DTE 和异常期权流 | 区分计算机会、实际触发、盘后可复现事件和缺口 |
| Paper 决策 | 固定版本的多因子分钟策略、单标的分钟 SMA，或单独配置的收盘会话策略 | 检查输入按时到达、热身、变仓、重复目标、交易时间和受理结果 |
| Paper 订单 | 单账户、白名单、USD 股票和 ETF 整股、只做多、SMART 限价 IOC | 核对提交、未决、取消、拒绝及买卖双方完整成交 |
| 通知 | 本地失败与恢复，按需启用 HTTPS webhook | 看日志、接收端及 HTTP 回执，独立验证人能收到 |

只有审批过的目标可以进入执行器。雷达发现、期权大单、0DTE、VIX 与期货均不直接下单。成交贴近买卖盘用于估算主动方向，不能确认做市商库存。系统不自动购买数据或在试跑后切换到 Live。

使用已集成此版本的独立测试实例和同一运行用户。以下命令按 supervisord 实例编写，依赖本地 PostgreSQL、`scripts/fertile status --json`、已运行的 healthwatch、当前发布及本机控制 Python。单独 systemd 的五项服务不能提供这套巡检证据。请先完成[部署与控制端准备](../deploy/linux-server.md)，不要并行启动两套管理器。

在首次采集或开启巡检前，先在已安装版本的独立实例执行下面的只读检查。它只读取环境、`config/backup.conf` 和 `config/runtime.env` 中的备份目标设置，不会主动修改或关闭任何备份。

```sh
"$FERTILE_ROOT/current/fertile/scripts/paper-report" --check-storage
```

要追踪信号与成交，可单独启用[只读账户、观察模式与加密诊断](accounts-diagnostics.md)。在三个独立进程的终端统一导出 `FERTILE_RUN_MODE=observation`，保证实例和根目录一致。仅固定字段的事件允许进入已配置的 `FERTILE_LOG_REMOTE`。一般输出、账户与行情文件不在该归档内。

本试跑要求 `FERTILE_BACKUP_REMOTE` 为空。即使输入许可禁止私人网盘备份，独立的整机备份仍可能收录目录中的历史行情与决策库。另查 systemd timer、同步盘和其他外部任务。不要在已有远程备份的生产实例上临时关闭保护来试跑。改用隔离且符合授权的实例。巡检会以 `paper:storage` 告警，不能替代上线前检查。

1. 在该实例的 `config/runtime.env` 明确使用 `FERTILE_MARKET_SOURCE=ib`、`FERTILE_ENABLE_MARKET_RADAR=1`。按[市场雷达配置](../docs/configuration.md#市场雷达)准备 0600 的 `secrets/market-radar.yaml` 和已获授权的数据源。实例采集目标需包括策略标的，如 `SPY.ARCA`。只取雷达榜单不会自动将标的加入核心采集器。
2. **受管 Gateway 始终只读**。Paper 常用回环 4002，Live 为 4001。独立执行用另一个仅监听 `127.0.0.1:4003` 的 IB Gateway，人工确认登录的是专用 Paper，检查其 API 写权限。禁止改动采集端的 `ReadOnlyApi`。确认不同用户名的并发登录、行情共享、授权和独立 client ID，避免互踢。行情线预算要给核心采集、手工终端和临时报价留余量。延迟行情不能验收。
3. 只使用一个 Paper 账户和一个执行器。整个窗口保持同一版本、计划、数据根、行情来源、策略授权及巡检设置。禁用同账户并行交易。先核对空仓或现有整股仓位、未结订单和撤单条件。切勿删库或改账户来绕过未决。准备空间容纳日志、行情和 SQLite 文件。独立保留本机原始账本，不将授权行情或账号上传。
4. 按 [Gateway 运维](ibgateway.md)预留每日重启和定期重新认证的值守时间。为巡检器本身配置独立的失联提醒，例如由另一台机器检查最近一次样本时间。同一台机器整机掉电时，本机进程无法自行推送通知。已经停采的时间段会在报告中标为缺口。

## 初始化与不下单检查

以下示例仅用于首次在独立工作目录建立一份计划。加载该实例的 `env.sh`，从每个私有进程会话设置相同的只读路径。数据根、试跑目录、策略文件均用无符号链接的绝对路径。试跑目录放在数据根和备份树之外。

```sh
umask 077
root=${FERTILE_ROOT:?请先加载实例环境}
release=$(readlink -f "$root/current")
control="$release/fertile/scripts"
finance="$release/finance/scripts"
export FERTILE_MARKET_SOURCE=ib
FERTILE_DATA_ROOT=$("$control/fertile" data-root)
export FERTILE_DATA_ROOT
export FINANCE_PYTHON="$release/runtime/venv/bin/python"
export FINANCE_STRATEGY_BIN="$release/bin/finance-strategy"
SESSION="$HOME/paper-observation"
install -d -m 700 "$SESSION"
```

确认 `SESSION` 在数据根与备份树之外。仅首次创建 SDK 环境和计划。已有文件先核对内容及摘要，勿在试跑中覆盖。预检须使用此处的独立计划副本，不能直接指定缓存里的文件。

```sh
uv venv --python "$FINANCE_PYTHON" "$SESSION/sdk"
uv pip install --python "$SESSION/sdk/bin/python" -r "$finance/requirements-paper.txt"
```

### 固定计划

以下三种方式只选一种。每个试跑窗口使用同一份计划、数据根、授权和原账户账本。已有未决、余仓或当日额度消耗时，先逐项核对，不得通过另建数据根重置预算。

**可复用分钟策略 v2** 先在发布端通过管理员页面或同版 CLI 登记，等待专用私库同步并读回。模板的 `spec.inputs` 只声明一个交易目标和至多三个只读角色。开发清单独立记录。每次回测在 `evidence.backtests` 保存全部角色的实际分配、规则与数据摘要、样本分区、日期、分钟数、成交、初始资金、费用、成交额、净收益和回撤。输入版本、复权、滑点和成交假设须能回查，详细研究材料放在另一获准的私有目录。未获得备份权的原始行情只留在获准环境。[格式说明](https://github.com/viramoon/finance/blob/main/docs/paper-strategies.md)随 finance 版本核对。

在 Web 核对已同步版本与完整摘要，优先显式选取一条与本次**所有角色**完全匹配的历史回测。核查它的日期、分区、数据来源、交易成本和合约身份。校验和回读提供的 `supported_index_roots` 仅说明部署软件可识别的指数类型，不能证明当前订阅或合约权限。旧服务不提供此字段时，仍可查看模板，须先升级再从浏览器生成草稿。下载私有绑定草稿，在本机审核，以 0600 保存为 `$SESSION/request.json`。也可使用外部提供的同格式草稿。不得将授权、账户、路径和订单信息写入策略或请求。以下命令只固定本地计划，不发单。

```sh
"$finance/finance-strategies" bind --input "$SESSION/request.json" \
  --output "$SESSION/plan.json"
sha256sum "$SESSION/plan.json"
```

缺少匹配记录时，选择另一条完整映射，或将 `backtest_id` 设为 JSON null 作为新实验。合成记录和未匹配组合在明确批准的实验中才可给上述命令增加 `--allow-untested`。不可保留一个已错配的回测 ID。审批执行的是返回的 `plan_sha256`，要和输出文件字节一致，区别于摘要 `strategy_sha256` 所指的完整模板。只允许一个目标进入执行白名单。参考标的永不获交易权限。远端同步只恢复模板，恢复实例须重新确认并固定绑定。已有未决、仓位、当日额度或不相符的回放前缀时停止切换，先对账。不能混用两个绑定的输入、账本或检查点。

**固定分钟策略 v1** 在[独立的同步服务](../docs/configuration.md#私有分钟策略同步)只拉取或发布并回读后，从管理员版本页或本机列表核对 ID、版本与已审批的完整摘要。`ID`、`VERSION`、`APPROVED_SHA256` 由本次审批提供。固定操作只接受经核验的记录，输出路径必须是新文件。

```sh
"$FINANCE_STRATEGY_BIN" paper-list
"$finance/finance-strategies" pin --id "$ID" --version "$VERSION" \
  --sha256 "$APPROVED_SHA256" --output "$SESSION/plan.json"
sha256sum "$SESSION/plan.json"
```

固定后的文件保留原始规范字节。上传、登记、自动同步或相同 ID 的新版本不会改变此文件。每份文档可选 1 至 24 个因子窗口和 1 至 8 个子策略。组合先处理退出，再按声明顺序分配额度。检查预热、交叉、同时满足的进出条件、分配不足、冷却、成交量异常、跳空、回撤锁定、提前收盘和恢复。按观察到的运行分支验收。策略回撤以本交易日已观察的标的收盘峰值计算。实际持仓和账户盈亏另行核对。

**旧版 SMA 试跑**。仅在没有固定多因子计划且文件不存在时运行以下示例。

```sh
(set -C; "$FINANCE_STRATEGY_BIN" compile-paper-sma SPY.ARCA 10 30 1 > "$SESSION/plan.json")
```

使用私有编辑器准备两个权限 0600 的普通文件。示例的标的和参数用于演示运行流程。实际委托限额及策略需自行审核。

- `$SESSION/grant.json` 使用雷达 `ib.access` 对应的 JSON 对象，七个字段为 `source`、`product`、`license`、`display_live`、`record_local`、`derive_non_display`、`backup_personal_drive`。只有真正获准用 IB 底层行情进行展示、本机留存与非展示计算，且未启用网盘备份时才运行。
- `$SESSION/policy.json` 使用下列结构。示例哈希和合约号为无效占位值，不能直接运行。将其替换为已批准的计划摘要（v2 为绑定的 `plan_sha256`，固定计划为 `content_sha256`）和独立查询核准的真实 IBKR conId，核对标的代码、主上市地、价格偏差、单笔金额和最大整股数。分钟策略有效期最多 180 秒。

```json
{
  "plan_sha256": "REPLACE_WITH_APPROVED_SHA256",
  "contracts": {"SPY.ARCA": 0},
  "max_shares": 1,
  "max_order_usd": "1000.00",
  "max_deviation_bps": 50,
  "max_signal_age_seconds": 120
}
```

多因子分钟策略的策略文件与授权文件彼此独立。`plan_sha256` 使用上面核验过的完整文件摘要。`policy.json` 须在上例基础上另加 `max_session_buys`（正整数，最多 10000）及 `max_session_buy_usd`（正金额字符串）。把示例中的标的、合约、股数和额度替换为实际获批值，不能照抄。执行器按纽约日历日汇总该账户的持久账本。已发送的部分成交及撤单仍按全额预留并占用一次，卖出不返还。策略的日内入场次数计算模型子策略入场，与实际提交次数分开。

仅在独立执行会话中以私有渠道注入 `IB_ALLOWED_ACCOUNT`，格式为 DU 后接数字。不要将账户和执行环境写到通用 `runtime.env`、仓库、命令行参数或日志中。登录密码留在 Gateway。下列检查不会调用提交接口。先离线检查，再于交易时段探测。以下两条命令用于固定版和角色版分钟策略，事先将 `TRADE_TARGET` 设为已审批计划的唯一交易标的。旧版 SMA 单独检查，省略两条命令中的 `--minute-plan` 及其路径。

```sh
export FINANCE_EXECUTION_PYTHON="$SESSION/sdk/bin/python"
export IB_ACCOUNT_MODE=paper IB_PAPER_GATEWAY_ADDRESS=127.0.0.1:4003
export IB_TRADER_CLIENT_ID=93 IB_QUOTE_CLIENT_ID=94
unset IB_GATEWAY_ADDRESS
"$finance/finance-execute" --mode paper --policy "$SESSION/policy.json" --minute-plan "$SESSION/plan.json" --check
"$finance/finance-execute" --mode paper --policy "$SESSION/policy.json" --minute-plan "$SESSION/plan.json" --probe "${TRADE_TARGET:?需核准的单一交易目标}"
```

核对两次回执中的 `minute_plan`。只有 `verified` 表示已经核验本次所选分钟文件。遇到 `cache_only`、`not_checked` 或缺少此字段时，先检查运行版本、参数和本地缓存。`approved` 仅统计授权表内的合约数，不能单独证明分钟计划有效。该参数仅适用于检查与探测，不能带入跟随或仅对账命令。

`--check` 检查本机配置、SDK 与未决。若已有未决，先按下文对账。`--probe` 在专用会话读取唯一账户、未结、持仓、合约、时段、最小价格变动和实时双边报价。返回 `order_permission=unverified` 是预期行为。只有明确启用执行后在券商端看到对应 Paper 回报才能验证写权限。

`position_value_limit`、`session_buy_count`、`session_buy_budget` 分别表示按可成交限价估算的持仓金额、买入次数、买入预算阻断。试跑报告单独计数，均为零成交、保留原仓位。阻断不会替代真实的成交验收，同一信号不会重复提交，后续仍允许减仓。收盘前零目标不能保证实际清仓。核对方法见[分钟策略排障](accounts-diagnostics.md#分钟策略排障)。

## 开始运行

在专用进程管理环境分别保持以下三个前台进程。前两项不读取执行账户配置，不发送委托。保留各自退出码和受限日志，避免进程随 SSH 会话一起退出。可用运行账户持有的独立终端复用会话。主机重启后先对账，再恢复跟随。按顺序启动，勿将三个长驻命令顺序粘贴在同一终端。监控器会检查进程心跳和数据。当前版本不会替你创建可写网关或自动重启下单进程。

启动前，按已批准的绑定在发布目录外准备私有采集配置。可复制当前发布的 `finance/config/collector/ib-cloudbox.yaml` 作为格式起点，将 `instruments` 完整替换为目标和所有股票、ETF 参考的合约标识，保留主交易所后缀。采集器会把后缀直接传给 IB。准备计划与回测记录时优先采用已核对的 IB 主市场名称，避免将其他市场编码直接当作 IB 名称。若需更换后缀，重新核对全部角色与计划摘要。核对 `source: ib`、`bar_spec: 1-MINUTE-LAST` 和实时权限。指数走雷达，不填入采集列表。在 `config/runtime.env` 将 `FINANCE_COLLECTOR_CONFIG` 设为私有配置的绝对路径。按运维流程加载后逐一核对实际订阅及最新分钟。更改绑定、雷达常驻名单或行情席位文件均不会自动更改采集订阅。

第一步，先启动本机分钟转换。仅读取实时采集器确认持久化的已收盘柱，检查交易日历、心跳、采集目录、授权、序号及水位。只从最新一根开始，缺口会停止。等待创建流文件。

```sh
"$finance/finance-paper-feed" --plan "$SESSION/plan.json" --asset etf \
  --grant "$SESSION/grant.json" --replay "$SESSION/stream.ndjson" --follow
```

上述命令演示 ETF 目标。股票目标改用 `--asset stock`。v2 中目标与股票、ETF 参考合计最多三条，需在同一个已授权的实时采集目录。需先核对[席位与预留](../docs/configuration.md#从私有快照准备席位)。指数参考还须由当前获准的雷达明确列入 `core` 或 `locked`，核实已有实时席位、历史分钟权限与相同的许可标签。在第一步命令追加 `--radar-file "$root/secrets/market-radar.yaml"`。采集器状态需包含当次订阅开始时间 `subscription_ns`。目标与参考必须来自同一闭合分钟，最长等待 90 秒。补录、撤权、修订、缺口或过时的参考均不能拿前值顶替。停发信号不会自动平仓，出现异常应立即人工复核已有订单与持仓。

第二步，启动决策。确认已有分钟进入同一数据根下的 `finance-state/decisions/decisions.sqlite3`。多因子时核对预热和断点，必须使用与固定计划相同的标的及 `--asset`。10/30 分钟示例需要足够的历史柱才能形成目标。让执行器在预热期内开始跟随，避免启动时读到一个已经过期的旧目标。

```sh
"$finance/finance-decision" --plan "$SESSION/plan.json" \
  --replay "$SESSION/stream.ndjson" --follow
```

第三步，仅在账户和限制已人工确认且决定发出模拟委托时执行。**下列命令会提交 Paper 订单**。未核对账户、存在未决、仍在调试或仅做信号验收时，停在上一步。

```sh
"$finance/finance-execute" --mode paper --policy "$SESSION/policy.json" \
  --follow --intraday --verify-every 300
```

- 必须是跟随中的决策。每次提交前复核决策心跳、信号、合约、会话、仓位、价格和账本。没有新目标时约每 300 秒只读核验。仅空闲时遇到临时连接故障才限速重连，断线期间不推进执行。
- 最后一根收盘柱仍参与计算。休市时未提交的目标记作 `closed_skip`，同一目标不会次日重发。已有持仓不会自动平仓。不要把它当成隔夜风险保护。
- 日线方案单独运行，改用已审核的收盘策略及会话输入，把下面的 `paper_input` 改成 `session`，将执行参数 `--intraday` 换为 `--wait-for-open`。常规休市且尚未写入账本时约每 60 秒复核。核对下一次开盘前的有效期，上限 96 小时。分钟桥不会生成日线会话。两种方案不共享数据根或同一窗口。

## 开启巡检与告警

若使用[期权历史补录](option-history.md)，在观察首日之前确定采集档位和许可。下例 `paper_theta: true` 要求完整实时流。只有历史权限时将该项设为 `false`，同时配置 `theta.history_only: true`。这类月报无法证明实时逐笔或大单检测已通过。运行中变更模式应重开观察窗口。

先确认三个进程正常、计划摘要匹配、账本只有一个，再以此时作为正式观察起点。修改该实例专用的巡检覆盖文件。以下为默认门槛，只有 `paper_trial` 默认是关闭的。扫描数量与预期权限应在试跑前确定，验收过程中不要为通过检查临时降低门槛。

```yaml
paper_trial: true
interval_seconds: 30
paper_input: minute
paper_theta: true
paper_scanners: auto
paper_min_live_pct: 80
paper_min_ready_pct: 50
paper_min_daily_pct: 50
paper_probe_max_age_seconds: 420
```

在 `config/runtime.env` 写入 `FERTILE_HEALTH_CONFIG`，其值为该 YAML 的实际绝对路径。首次设置环境或调整启动计划按[部署手册](ruler-runbook.md)应用。在已启用的实例上更改 YAML 内容后重启 healthwatch，检查新样本。运行环境变量优先于文件。采样间隔不超过 60 秒。没有订阅 ThetaData 或没有扫描器时，可以提前按实际范围改为 `false` 和 `0`，同时从雷达配置移除未使用的数据源。报告不能替未启用的产品背书。

```sh
"$control/fertile" status --json
tail -1 "$root/logs/healthwatch/samples.jsonl" | python3 -m json.tool
tail -f "$root/logs/alerts/alerts.jsonl"
```

- 巡检只读本机服务与两个 SQLite 账本，不需要 DU 号、登录口令或订单权限。`paper:decision`、`paper:executor`、`paper:account`、`paper:binding` 和 `paper:pending` 必须持续正常。心跳超过 75 秒、积压超过 90 秒、确认未知或未决超过 30 秒需要立即核对。一个月每 30 秒约 86,400 条样本，预留磁盘并保持完整日志。
- `paper:radar` 先核对纽约交易日与时钟，开盘 5 分钟后检查实时行情池、扫描榜、期权流和分钟输入，20 分钟后检查指标。日线模式在收盘 15 分钟后检查当日收盘输入。期权大单页面短暂占用读锁时，在原超时内重试只读请求。
- 休市或开盘头两分钟，只有 API 仍有新鲜心跳、采集器连接和持久化检查均正常，且只有旧柱过期时才跳过新鲜度。日常重启按 `IB_GATEWAY_AUTO_RESTART_TIME` 的 UTC 时刻识别，默认 23:45。仅限盘外、进程和存活探针正常、确有 `recovering` 的头 180 秒。周末或长时间休市时，若已在该窗口观察到恢复、采样持续、连接已恢复、目录可写且仍在逐小时补录，1 至 3 个核心采集标的可按已过期至少 3 小时的水位每小时增加 20 秒，含重启最长 90 分钟。真正的断线仍只给 180 秒，盘中无宽限。报告还要求看到成功恢复。Paper 账户在盘外空闲、无未决也无积压时，可容忍 180 秒以内的只读探测断线，仍须有成功复核。
- 启用账户或诊断后，月报增加“账户与诊断覆盖”。按开关及窗口内实际出现的探针核对进程、账户时效、对账、日志写入和归档。Observation 和 Debug 还要看到真实的业务记录。盘中分钟输入最近 5 分钟要有同一追踪号的行情、指标、决策和执行检查，收盘策略核对当日收盘后的记录。休市期间不会要求生成盘中信号。已启用账户时，核验只读采样与对账状态。服务首次启动给日志生产者 2 分钟预热。
- 单个新增检查连续异常达到 300 秒或失败采样超过应检数的 1% 即判失败，短暂问题单列恢复次数与持续时间。缺失或未恢复的检查列为证据不足。盘外已确认计划重启时，账户时效和对账沿用重启宽限。账户开启后期末已核验和应核验数量不一致，或没有核验通过的非零委托，或已开启云盘却没有窗口内密文回读凭证，都不能获得完整通过。此条件之外的原有交易安全检查保持原标准。
- [HTTPS 通知](monitoring.md#可选-webhook)默认关闭。启用后用隔离环境验证故障和恢复通知。HTTP 成功仅表示端点接收，不能证明人员阅读。备份时效、外部可达性、通知接收和账户报表均应额外检查。

## 每日看异常，每周查覆盖，第 30 天验收

启用期权补录时，月报同时统计 `service:finance-options:process` 和 `options:collection` 的正常、异常、缺失、恢复次数与最长异常秒数。连续异常达 300 秒或失败率超过 1% 会失败，缺失或到期未恢复会标为证据不足，事后关掉开关仍按窗口内出现过的探针核对。另做[按根双向逐笔对账](option-history.md#按根验收)，避免把进程健康误当成盘口覆盖。

在完整交易日结束、盘后补录完成后查看，建议纽约时间 20:05 之后。默认从当前时刻回看 30 × 24 小时，`--days` 支持 1 至 60。只读，不连接 broker，不发消息。HTML 是自包含的本机文件，适合保存每周对比。返回 1 或 2 仍会输出报告。

```sh
"$control/paper-report" --days 1
"$control/paper-report" --days 7 --format text
"$control/paper-report" --days 30 --format html > "$SESSION/month.html"
"$control/paper-report" --days 30 --format json > "$SESSION/month.json"
```

| 结果 | 解释 | 下一步 |
| --- | --- | --- |
| 0 通过 | 本期观察与启用的触发验收条件满足 | 核对券商对账单、风险限制、漏捕、真实费用与人工告警 |
| 1 失败 | 确认有故障、执行异常中止、数据冲突、部分成交、未决或必检项失败 | 逐项排查，交易异常先停执行 |
| 2 证据不足 | 缺少完整时段、输入、真实触发或双向完整成交样本 | 补齐观察，不把合成回放混进实测 |
| 3 环境缺失 | 找不到控制 Python、对应运行环境或配置无效 | 核对当前发布、控制环境、覆盖文件与数据路径 |

三类正常买入阻断有完整的零成交记录和核验回执时，不单独判失败。它们不计入有效成交。新信号目标仍高于实有持仓时，需要再次核验。空闲探测的成功或故障都保留在诊断里，不能代替该信号的执行检查。

遇到阻断记录异常，先在本机核对原信号、决策、记录时间与首次核验回执的先后顺序，再检查零成交、整股数量和用于核验的正限价。报告会查看窗口前同标的最后一条记录。若属同一计划，完整成交或无需调仓时取目标仓位，买入受阻时取阻断前仓位，用来核对窗口内第一笔的持仓与合约。原始价格、账户与合约号留在本机。

用于核对的阻断要能追溯到同一计划的原始决策和首次核验。窗口前的回执参与校验，只统计窗口内的次数。重复核验不能覆盖时间或目标数量异常，报告截止之后的回执不能补证。仅用于核对期初持仓的历史回执可以来自上期执行配置，例如两次试跑之间调整了空闲核验频率。本期内仍须保持同一配置。

分钟阻断只能来自跟随中的分钟决策。重建回放文件后，原位置可能对应另一分钟。多因子策略按同一时刻和结果关联执行回执与追踪号，再按计划和信号时间核对决策。旧账本没有配对记录时按原位置核对。原信号已经收盘跳过时，不能再作为有效阻断。多因子分钟策略受阻时，决策和回执的目标数都应为 1，提交数为 0。持仓金额限制只适用于多因子分钟策略，买入次数和预算限制也适用于已设置相应授权的旧版策略。

1. 看运行稳定性。检查采样首尾和间隔，超过 1.5 个采样周期的空窗无法证明连续。版本、来源、账本或策略发生变化需分段。只统计完整落入窗口的纽约交易时段，节假日排除，提前收盘按实际分钟计。逐日检查日内输入、可用行情线、指标、扫描器、期权流和回补。
2. 看触发证据。区分可计算、实际命中、盘后计算、可追溯命中、漏捕、修订和未复盘。正常但安静的规则可以通过运行稳定性，综合验证仍显示证据不足。候选池外或盘后才补到的信号也会计入漏捕。评估发现能力时同时查看完整、部分与未知覆盖的标的日数。没有已授权的历史源时不能推断全市场召回率。日线 RSI 按候选标的分钟统计覆盖，便于判断停止追加数据后的衰减。
3. 看 Paper。按唯一引用核对实时目标、受理、提交数量、目标和全部终态。报告会按行情权限、信号过期、风控、拒单、回报不明等归类。相邻目标之间如果合约或实际仓位与上次确认不一致，核对外部交易、公司行动、券商更新延迟及恢复记录。盘中异常跳过、断线后未决、部分成交或拒单均须排查。跨窗口成交单列，不计入当期实时双向验证。统计按本地预留时间归窗，限价不等于成交价。请在 IBKR 核对真实模拟成交明细及期末仓位。
4. 看通知。核对本地故障与恢复、已收到的 HTTP 回执及端点的实际送达。无人接收、自然触发次数为零、回放成功或仅有心跳，都无法独立验证整条路径。

同一窗口是否通过只用于部署验收。它不评价收益，也不保证订单在实盘能成交。请在 62 天内导出摘要。雷达原始分钟与逐笔告警只保留约 14 天，异常发生时及时核对原始证据。

## 发生异常与恢复

先停止执行器，再处理其他进程。若有 `pending`、断线或不明确终态，在原数据根按对应 Paper 账号执行下列命令。仅核对，可能更新本地账本，绝不提交新单。

```sh
"$finance/finance-execute" --mode paper --policy "$SESSION/policy.json" --reconcile-only
```

查不到唯一券商记录时保持停机，手工核对模拟账户成交、撤单和持仓。检查完成订单的券商返回时限。若遇 `minute_gap`、`inactive_decision`、`collector_changed` 或计划不匹配，先查交易日历、授权、水位和进程状态。保留原始文件，按[执行手册](https://github.com/viramoon/finance/blob/main/docs/target-execution.md)处理断点与恢复。禁止无条件循环重启发单程序。停止试跑后先停执行、核对仓位，再停决策和输入，关闭额外巡检。

## 低频规则与迁移

没有极端波动时，在同一提交的独立开发检出中回归合成价格、期权打印和拒单等分支。以下命令不需要连接券商。Python 环境需按前文安装锁定 SDK 和控制依赖。源码检出用构建所需的 Rust 工具链。任何测试都不写入部署试跑账本。

```sh
cargo test --locked --manifest-path finance/Cargo.toml -p finance-collector radar::tests
cargo test --locked --manifest-path finance/Cargo.toml -p finance-api radar::tests::trial_cases
PYTHONPATH=finance/python "$SESSION/sdk/bin/python" -B -m unittest discover -s finance/tests -p test_target_execution.py
"$root/tools/supervisor/bin/python" -B tests/paper_trial_test.py
```

用与本次检出提交和三个子模块指针完全相符的构建产物运行以下离线演练。脚本先检查发布清单，禁用网络，使用临时目录和模拟券商回报。先验证原均线策略的 210 个收盘分钟和月报，再用合成分钟策略验证登记、挂载目录同步、只读端拉取、固定摘要、买卖成交、执行进程重启去重、买入次数拦截及追踪号回查。对 v2 另用恒定的目标价格、变化的比较证券和只读指数，核对交易只发生在目标、合成记录须显式批准、模拟断网和损坏时原回执不变、重启不重复发单、参考延迟与脱敏结果。策略计算使用发布包的交易日历，执行端使用独立 SDK 环境。

```sh
"$SESSION/sdk/bin/python" -B tests/paper_trial_bridge.py --release "$release"
```

IBKR 的 [Paper 账户说明](https://www.interactivebrokers.com/campus/glossary-terms/paper-trading-account/)和 [TWS 下单文档](https://www.interactivebrokers.com/docs/tws-api/doc/orders/place-order)表明两种账户可复用 API 和大部分委托流程。Paper 基于顶档模拟，排队、深度、滑点、复杂单、止损和部分成交可能不同，部分订单类型不可用。它不进入交易所清算。该版本把 Live 保持在只读路径。实盘需独立设计权限、限额、撤单、紧急停止与成交对账，再做小规模验证。
