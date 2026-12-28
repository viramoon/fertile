# 分钟历史、重点标的与缺口定位

## 三源版本的 IBKR 参考清单

持有者在「采集与存储」勾选参考项，填写真实到期日及行情线额度。保存到主机私有生产配置，受管进程生成雷达清单；原授权不自动扩订。请在管理页核对预检、用量、最近七日周报，再在雷达核对实际订阅。周报按纽约日期查询本地分钟账本，仅列已选择的标的。未授权、确认无成交、待处理、缺口和完整分别列出。缺少账本记录显示暂无证据；不推断实时许可，不用零填充。可取消勾选并重新保存，已有历史仍按原授权保留。

| 非专业 L1 订阅计划 | 参考清单 |
| --- | --- |
| US Securities Snapshot and Futures Value Bundle | SPX、VIX、RUT、INDU，以及 TICK-NYSE、TRIN-NYSE、AD-NYSE、VOL-NYSE。XSP、VVIX 逐项核实。CME 的 ES、NQ、RTY、SOFR、6E，CBOT 的 YM、ZN、ZB，COMEX 的 GC，NYMEX 的 CL |
| CFE Enhanced | VX、VXM |
| Nasdaq Global Index Data Service | NDX、TICK-NASD、TRIN-NASD、AD-NASD、VOL-NASD |

仅在获准后按实际合约选择，不申请股票快照、深度或 OPRA。宽度指标保留原始统计含义。期货按 `ROOT-YYYYMMDD` 填写，手工批准下一份合约，不自动换月。历史起点为到期日前 275 天与 2007-01-03 的较晚者。可选的自动 VX 合约与手工清单去重，纽约到期日及以后只进历史参考；历史表最多 100 项。实时预算为总额（最多 100）扣除预留（默认 5）。生成 VX 后再次校验，额度不足停止 IBKR 参考订阅，减少清单后重存。生产版本必须含 [Finance 三源支持](https://github.com/viramoon/finance/pull/299)，旧锁定版不启用扩展清单。详见[合约定义](https://github.com/viramoon/finance/blob/c27266e/crates/finance-ib/src/market/reference.rs)。

在配套的 Web 和前端中，从[生产状态的缺口样例](market-sources.md)进入分钟覆盖，按合约与交易日核对。扩展时段按纽约时间从前一日 18:00 起算，常规交易日到当日 17:00，共 1380 分钟，提前收市时按实际窗口查看。例如周日晚间的成交归入周一交易日。旧 VX 回执仍按原先 09:30 起的窗口显示。不把旧窗口外的分钟算作缺口，也不把休市或尚未到达的分钟填零。未授权时先核对产品权限，改查另一个日期不会申请订阅。

## 旧版本的独立账本操作

以下 IBKR 股票路径仅供早期版本复核。三源版本新增股票采集只走 Databento。

可以从空账本启动，无需购买或导入 Databento。底层从 IBKR 读取常规时段的 1 分钟数据，期权从 ThetaData 请求独立的 1 分钟成交柱。先验证少量高流动性标的和连续数日，再看按日完成量决定扩展范围。服务默认关闭。以下示例只用于已获得行情、名录、展示、本地记录与非展示计算权限的私有环境。

## 历史能到哪一天

| 来源 | 边界 | 如何核实 |
| --- | --- | --- |
| IBKR 股票和 ETF | 首次交接日最早 2007-01-01。次日临时休市，系统最早可排 2007-01-03。供应商未承诺所有标的从这天起都有每分钟数据 | 用确切合约、TRADES 和常规时段核对 [IBKR 首个数据点](https://www.interactivebrokers.com/docs/tws-api/doc/md/earliest-data-point)。本服务不会自动逐个探测。首条记录不担保中间连续 |
| IBKR 指数及指定 VX 期货 | 独立配置起始日。VX 不连续换月，仅核对美股常规时段，排除到期日 | [IBKR 历史限制](https://www.interactivebrokers.com/docs/tws-api/doc/md/market-data-limitations)列有到期超过两年的期货、已过期期权、停止交易标的和部分转板前记录。六个月限制针对 30 秒及更短周期 |
| ThetaData 期权 | [订阅表](https://thetadata.net/docs/Articles/Getting-Started/Subscriptions.html)列出的 Value、Standard、Pro 起点分别是 2020-01-01、2016-01-01、2012-06-01 | [期权 OHLC](https://thetadata.net/docs/operations/option_history_ohlc.html) 支持上述三个档位。具体起点还受产品、合约挂牌和当前授权约束。Trade Quote 需要 Standard 或以上，分钟二阶 Greeks 需要 Pro。股票与指数另行授权，本路径不使用这两项 Theta 产品 |

只靠今天的股票名单无法补回已退市公司和历史代码。停牌、无成交、未挂牌、拒权、归档释放和供应商缺报都可能留下空白。查询覆盖页不会向券商发出请求。

## 底层从空库开始

名录 CSV 和所有导入文件须由运行用户持有，使用权限 `0600` 的单一普通文件，父目录设为 `0700`。不要使用软链接或硬链接。默认 `umask 0022` 创建的 `0644` 文件会被拒绝。在受控私有目录里创建名录前，先设置 `umask 0077`。对已有文件，先确认来源与所有权，再调整权限。

1. 按[市场雷达部署说明](../docs/configuration.md#市场雷达)确认 Paper 配置、运行用户和数据根。准备私有的历史名录，第一行用 `symbol,venue,asset`，可加 `con_id`。时间范围内有名录变动时应按生效日顺序装入各版名录。交接日是已结束的日期，股票从之后第一个交易日开始排程。首次选定后不能在旧库原地往前倒改。保留现有账本。如需改起点，在独立数据根初始化。
2. 停止同库写者后，从已选发布的总仓运行。下例交接日后遇感恩节休市，首日为 2025-11-28。命令中的名录路径、日期和两个配置中的授权标识需按部署实际填写。

```sh
cd "$FERTILE_ROOT/current/fertile"
data_root=$(scripts/fertile data-root)
export FINANCE_PYTHON="$FERTILE_ROOT/current/runtime/venv/bin/python"
minute_ingest() {
  "$FERTILE_ROOT/current/finance/scripts/finance-ingest" --data-root "$data_root" "$@"
}
minute_ingest init --universe /private/ref/approved.csv --approved --no-seed \
  --through 2025-11-26 --ib-license private-underlying
```

如使用私有目录中的两份 Nasdaq Trader 官方名录，将上面的 `--universe` 换成 `--listed "$NASDAQ_LISTED_FILE" --other-listed "$OTHER_LISTED_FILE"`，同样需要 `--approved`、`--no-seed`、已核准的起点和许可。两份原文件的生成日必须相同，逐次校验审批摘要。合并后的研究总表可包含权证、优先股、单位、未分类和未确认的合约。只有导入器认定的股票及 ETF 候选才进入后续核对。不能用今天的名单代替历史成分或把期权名称当成交易目标。初始日期与当期名录匹配，先核对导入统计、被排除的类别与券商匹配结果。

如有历史变动，在 `init` 后、**首次启用雷达前**，按生效日从早到晚导入各版完整名录。例如下一版于 2025-12-01 生效，可执行 `minute_ingest roster --universe /private/ref/next.csv --approved --as-of 2025-12-01`。新版本生效日须晚于既有名录和已排程的最新日期。服务启动会优先排今天，即便仍在补早年的数据，旧日期的名录也不能再插入。

3. 也可从[已审核的席位快照](../docs/configuration.md#从私有快照准备席位)生成候选配置。以下为手动示例，使用快照时保留其 `core` 和 `budget`，不要再用示例覆盖。在私有 `market-radar.yaml` 合并以下片段，保留原有的授权与候选策略。按实际额度、其他客户端占用和专属客户端编号调整。未获指数权限时省略指数对应的 `references`，同时从 `core`、锁定列表和其他订阅入口移除未授权代码。除示例外支持 XSP、RUT、VVIX、NDX 和按到期日指定的 `VX-YYYYMMDD`。参考代码配置的是含当日在内的起点，不能替代股票名录和交接。

```yaml
core: [SPY, QQQ, SPX, VIX]
budget: {lines: 100, reserve: 5}
ib:
  client_id: 96
  full_market:
    interval_ms: 1500
    max_in_flight: 3
    references:
      SPX: "2025-11-28"
      VIX: "2025-11-28"
  access:
    source: ibkr
    product: underlying
    license: private-underlying
    display_live: true
    record_local: true
    derive_non_display: true
    backup_personal_drive: false
```

4. 从管理员雷达确认实际已订阅的代码。重点池可在盘中刷新已闭合分钟。每标的 60 秒为冷却下限，限流、排队或断线会使间隔更长。只有当天在范围内且合约匹配的记录才能落入长期分钟账本。后台优先建立今天的任务，轮转补近期和最早积压，盘中单个非重点代码通常隔约 15 分钟才有补查机会。夜间与周末继续推进，不占用整个历史名录对应数量的实时行情线。
5. 每合约每天按一次请求、间隔 1.5 秒估算，100 个标的 × 252 日仅调度就约 10.5 小时，1 万个标的约 44 天。实际还有新交易日、重试、限速和共享请求。先比较每日新增与完成任务数，积压持续上升时缩小名单或历史跨度。检查 `minute_ingest status --symbol SPY --start 2025-11-26 --end 2025-12-01` 与页面缺口。更多名录和重试参数见同版本 finance 源码中的 [采集操作说明](https://github.com/viramoon/finance/blob/main/docs/integrations/market-ingest.md)。使用历史发布时请将链接中的 `main` 换为该发布锁定的 finance 提交。

## 期权分钟与盘中优先级

按[期权补录手册](option-history.md)设置本机 Terminal、两份私有配置和 `option_study` 命令。仅做分钟线和每日 OI 时，在 `market-radar.yaml` 配置 `theta.history_only: true`，关闭 `capture_trades`。在已有 `option-history.json` 中合并以下字段。需要保留逐笔和 Greeks 时按现有授权开启相应字段。

```json
{
  "focus": ["SPY", "QQQ", "SPXW", "VIX", "VIXW"],
  "ohlc": "focus",
  "intraday_ohlc": ["SPY", "QQQ", "SPXW"],
  "trade_quotes": false,
  "daily_greeks": false,
  "minutes": false
}
```

- `ohlc` 默认 `off`。`focus` 按所列实际期权根读取全部到期日、行权价、Call 和 Put。需要扩展到每日成交与报价目录并集时，两个开关用 `all_roots: true` 和 `ohlc: "all"`，预先核对磁盘、请求预算与订阅。仅有 `minutes: true` 控制分钟二阶 Greeks，不会生成成交柱。
- `intraday_ohlc` 是重点根的子集，闭合约 3 秒后可排队，盘后约 5 分钟按全日复核。首次建库前按各根实际交易时段核对 `extra_minutes`，不要把所有合约一律延长。盘后复核前的柱标为临时。过载时不能保证每分钟均准时到达。
- 已有库须保留原授权及 `start_minute`、`extra_minutes`、`slice_minutes`、`multipliers`、`premium` 的取值，改变这些参数会导致预检拒绝复用。确需改变时停写，保存一致性备份并在独立数据根按新口径建库。新增的 OHLC 范围和重点根开关可以在现有库切换，需按目标时段重排。
- 先停止同库跟随写者并显式排历史，示例见下方。仅用 `--daily-only` 不会安排新分钟任务。首次 `sync --follow` 默认只排近两个交易日。早期历史须显式规划，按月或周检查。

```sh
option_study plan --start 2025-11-26 --end 2025-12-01
option_study sync --limit 50
option_study status --root SPY --start 2025-11-26 --end 2025-12-01
```

在运行配置启用 `FERTILE_MARKET_SOURCE=ib` 与 `FERTILE_ENABLE_MARKET_RADAR=1`。需要受管期权跟随时再设 `FERTILE_ENABLE_OPTION_HISTORY=1`。按所选管理器生成新计划、执行预检并启动。只允许同数据根一个期权写者。变更前保存原配置和一致性备份，回退时先停相关写者，旧版本不识别新增参数时恢复配套配置与账本，勿让旧程序写入新库。

## 如何读空洞图

从仪表盘所选美股、市场雷达或期权热力图的合约详情进入 `/market/coverage`，快捷搜索输入 `gaps SPY`。正式数据需要管理员会话和行情展示权限。`/market/coverage?market=replay` 是合成演示。

按纽约日期查看，默认 14 天，每次至多 93 个自然日，前后翻页可追溯更久。点色块、滑块或连续缺口清单定位分钟。底层和期权均以分钟开始时间标记，右端点不计入该段。节假日、半日市收盘后、超过最后交易日和未收完的分钟不计缺口。

| 所见 | 建议动作 |
| --- | --- |
| 已收或临时柱 | 核对当分钟价格、数量和临时标记。盘后再查一次 |
| 明确零量 | 保留零量证据，不补出虚拟成交价 |
| 已查未给柱 | 先核对合约挂牌、成交和供应商返回。需要重核时，停写后对该日期执行 `option_study retry --start 2025-11-28 --end 2025-11-28 --recheck-ohlc SPY`，再同步 |
| 未排程、待补、阻断 | 检查名录、范围、队列、授权、限速和连接。持续拒权须修复后重排 |
| 已归档或种子 | 本页不解压归档，也不借用 IBKR 权限展示另一来源的行情。另查对应分区及授权 |

不要把有柱率直接当成漏采率。少成交期权可能长时间没有柱。交易日 OI、逐笔成交配对与分钟 Greeks 的覆盖另看期权热力图和采集核验。
