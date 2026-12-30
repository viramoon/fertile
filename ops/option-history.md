# 期权热力图、补录与核验

新版本按[实际合约与时点条款](market-contracts.md)计价。优先级由持有者维护的底层展开。仅观察到交易无法确认全部挂牌。SPX 与 SPXW 即使同到期、同行权价也分别记账。QQQ1 等调整系列不得自行去尾。未知条款保留原始张数、金额缺口及计价覆盖度。期权指数参考取已授权的 IBKR 点位，股票和 ETF 取 EQUS.MINI。无可见参考价时显示缺失，不能用隐含价格替代。

管理员从仪表盘、市场雷达、持仓量页或 Ctrl/Cmd + K 输入 `heatmap SPXW` 进入 `/options/heatmap`。先用 `/options/heatmap?market=replay` 验证合成回放。正式页要求 `restricted_market_data`，查询只读已发布的本机数据。没有采集记录时保留空白。浏览不会触发补录、下单或云盘同步。

## 先确定可得数据

如需直接采集 1 分钟成交柱、核对历史缺口或从空库开始，参见[分钟历史与空洞图](minute-coverage.md)。本页的 `minutes` 字段只控制二阶 Greeks。

| 观察目的 | 所需能力 | 证据边界 |
| --- | --- | --- |
| 单一根、行权价与到期矩阵 | ThetaData 日级 OI、日终 Greeks、成交量和历史 Trade Quote。可从 Options Standard 起步 | OI 为上个交易日清算数。两次相邻公布值都存在才计算变化。成交权利金是成交价 × 张数 × 乘数，无法推断持仓保证金 |
| 上线前的单合约记录 | 对重点根规划已获许可的历史范围。收集所有到期日与行权价，可按当时是否已有记录查缺口 | 历史严格早于与允许同毫秒两种时间配对会有差异。无法恢复当时每条消息的交付顺序、客户身份和开平仓 |
| 盘中逐笔、大单与一分钟流量 GEX | 全市场实时成交流和分钟 Second Order 通常需要 Options Pro，另核对交易所与当地许可 | 原始逐笔复用雷达连接，分钟 Greeks 仅按重点根请求。可读附带标的参考价，不能由此还原正股 OHLCV |
| Paper 稳定性 | 两套管理器均支持 `finance-options`。按实际采集模式验收 | 月报检查进程和业务探针。逐笔质量另按根、日期和配对方法验收。券商账户与交易单据仍按原有 Paper 流程核对 |

以供应商当前权限、历史年限和当地许可为准。标的选择使用实际期权根，SPX 与 SPXW、VIX 与 VIXW 分开。VX 属于 CFE 期货，要单独配置到期与行情。Databento 初始化后此服务不再向它发请求，也不额外占用 IBKR 实时行情线。

## 开通与初始化

1. 先按[雷达配置](../docs/configuration.md#市场雷达)核对已部署版本、行情源和数据根。主管理进程需要 `FERTILE_MARKET_SOURCE=ib` 与 `FERTILE_ENABLE_MARKET_RADAR=1`。在独立的 Paper 环境使用已登录的本机 Theta Terminal v3。历史写者不读取 IBKR 下单凭据。
2. 由运行用户在工作树外的 `$FERTILE_ROOT/secrets` 准备 0600 独占普通文件。在 `market-radar.yaml` 内只调整相应的 `theta` 节点，保留已有 IBKR、预算与其他配置。另建 `option-history.json`。两份配置必须使用同一有效许可和 HTTP 端口。以下只示意已获准的 Standard 私人使用场景，许可标识须换成实际核准值。

```yaml
theta:
  history_only: true
  http_port: 25503
  access:
    source: thetadata
    product: options
    license: private-options
    display_live: true
    record_local: true
    derive_non_display: true
    backup_personal_drive: false
```

```json
{
  "license": "private-options",
  "record_local": true,
  "derive_non_display": true,
  "display_live": true,
  "focus": ["SPY", "QQQ", "SPXW", "VIX", "VIXW"],
  "http_port": 25503,
  "interval_ms": 500,
  "all_roots": false,
  "daily_greeks": true,
  "minutes": false,
  "slice_minutes": 10,
  "min_free_mb": 2048,
  "premium": "100000"
}
```

3. 先小规模验证响应大小、磁盘和每小时处理量。全市场日级任务按日目录启用 `all_roots`。目录保证范围限于能取得的报价与成交合约。重点根不限制到期日个数。Pro 实收须改为 `history_only: false`、`capture_trades: true`，按许可打开 `minutes`。每台主机只运行一个该账户的雷达连接。特殊乘数、提前收盘和延长时段按[Finance 采集口径](https://github.com/viramoon/finance/blob/main/docs/integrations/option-history.md)配置。
4. 确认生产跟随进程尚未运行。以下命令从当前发布的总仓目录执行，使用已获许可的真实日期范围代替示例。用生成的用户环境核对 `FERTILE_ROOT` 和数据根，避免把私有数据写进 Git 工作树。首次可只选择日级任务。

```sh
cd "$FERTILE_ROOT/current/fertile"
option_data_root=$(scripts/fertile data-root)
option_study() {
  FINANCE_PYTHON="$FERTILE_ROOT/current/runtime/venv/bin/python" \
    "$FERTILE_ROOT/current/finance/scripts/finance-options" \
    --config "$FERTILE_ROOT/secrets/option-history.json" \
    --data-root "$option_data_root" "$@"
}
option_study plan --start 2025-10-31 --end 2025-11-28 --daily-only
option_study plan --start 2025-11-03 --end 2025-11-28
option_study sync --limit 50
option_study status --root SPY --start 2025-11-03 --end 2025-11-28
```

`plan` 只排队。包含窗口前一个交易日可核对首日 OI 变化。可选 `option_study listings` 从未过期的重点到期日反查历史成交日期，已过期合约或只有报价的日期须显式规划。一次性 `sync` 失败或中断返回 2，应查看失败类别，未完成分片可续跑。任务会写入 `market-radar/options-v1.sqlite`，勿在线单独复制主文件。

## 持续采集与故障恢复

在 `$FERTILE_ROOT/config/runtime.env` 写入 `FERTILE_ENABLE_OPTION_HISTORY=1`。默认 0，单独开启雷达不会启动历史写者。supervisord 用 `scripts/fertile ensure` 更新计划。systemd 在维护窗口按[主机流程](../deploy/linux-server.md)重装单元。启动前会核对选择的 API 与采集版本、两份授权、已有实收库与研究库。变更私有文件后应重新生成计划。回退到不支持期权服务的旧发布前先停用并移除新增开关。独立验收和隔离恢复环境须关闭两项开关。

- 用 `scripts/fertile status --json` 确认 `finance-options` 在运行。[业务探针](monitoring.md#期权采集)同时核对写者进程、心跳、阻塞、重试与低盘。积压持续增加时缩小重点根范围。间歇中断的分片自动重试，已错过的当日交付顺序不能用事后重建冒充。
- 默认按纽约交易日从最近两个交易日开始，重启续排。常规窗口 09:30 到实际收盘，早上约 06:45 请求公布 OI，盘中读取已结束片段，17:20 后取日终 Greeks，次日 01:30 后取两组历史配对。当前月末验收要留出最后一个交易日的回补时间。
- 仅 `status` 与 `audit` 可与跟随任务并行。修好授权后先停同数据根的跟随写者，用 `option_study retry --root SPY --start 2025-11-03 --end 2025-11-28` 重排。只有恢复全部许可后才用 `--all-denied` 替换 `--root SPY`。需要从当前实收库重建时用同样参数运行 `project`。调整乘数、阈值或切片口径时使用新数据根。
- 研究库与实收库不进入普通云盘备份。既有加密诊断同步只记录受控运行状态。若已单独获准并建立原生逐笔历史归档，可离线按根、逐日运行 `option_study restore --archive-config /private/history.json --series prints --root SPY --start 2025-11-28 --end 2025-11-28`。许可、回执或原生记录冲突时中止。跨机缺少连接记录时中断状态为未知。

## 按根验收

在热力图的「采集核验」按根检查双向覆盖、报价和方向一致率、权利金加权方向、冲突及缺口。进入单合约后可按日及分钟核对已记录的数量、成交价、当时 bid/ask、报价年龄、条件、场所与来源。逐笔的成交方向为推断值，无法识别真实对手方。分钟时间轴不会插值 OI。0DTE 以最后可交易日为准。绝对 GEX、Call 正 Put 负的情景 GEX 和当日对侧流量 GEX 分开显示。Gamma Flip 是冻结 IV 后的采样反号区间，不能据此认定真实库存或精确翻转点。

```sh
option_study audit --root SPY --start 2025-11-03 --end 2025-11-28 \
  --pair live_ordered --min-signed 100 --coverage 0.95 --agreement 0.90 --weighted 0.90
```

示例按活跃根每日至少 100 笔双侧可判向样本、双向覆盖各至少 95%、方向与权利金加权一致率各至少 90%。根据流动性在试跑前固定阈值。Pro 可再比较 `live_strict` 和 `live_inclusive`。Standard 仅历史可使用 `strict_inclusive` 核对配对敏感性。只选完整结束且已到补录时间的交易日。返回 0 表示选定口径通过，1 表示运行错误，2 表示缺证或未过阈值。各根均独立核验，还需完成 [Paper 首月验收](paper-trial.md)。
