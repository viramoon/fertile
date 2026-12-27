# 主机宏观与公告调度

该功能默认关闭，已有单个 `macro_source` 的 Drive 收件和四小时 Web 日历仍分别运行。主机只启动本机任务，不向 Finance、研究节点或回测提供 OpenAI 凭据。实现决定见 [ADR-0154](../docs/adr/ADR-0154-macro-schedule.md)。

各来源任务和周报只继承主机根目录、用户目录及系统工具路径，按任务加载各自获准的配置。调度配置损坏会让宏观状态提示需处理，原有 Drive 研究任务和增量快照继续按各自授权运行。

## 启用前

先确认运行版本已经集成 [Finance 版本采集](https://github.com/viramoon/finance/issues/256)、[官方来源](https://github.com/viramoon/finance/issues/257)及所需的 [Web 证据命令](https://github.com/viramoon/web/issues/178)。开发分支本身不切换子模块。按目标版本核对迁移、权限、主机时钟、归档容量与双副本读回。每个数据源单独核对注册有效期、频率、存储、备份、衍生及展示用途。禁止把同一份来源配置成两个独立写入者。

在持久根 `$FERTILE_ROOT/secrets` 中使用运行账户所有的 0700 目录与 0600 单链接文件。先放置每个来源的私有文件，再原子写入 `macro-schedule.json`。移除该文件即可停用新增调度。示例保持关闭，时间和标识均为合成数据。

~~~json
{
  "schema": "macro-schedule.v1",
  "web": false,
  "sources": {
    "labor": {
      "enabled": false,
      "license": "approved-labor",
      "until": "2027-01-01",
      "interval": 86400,
      "retry": 300,
      "max_daily": 8,
      "mode": "official",
      "events": ["example-01"]
    }
  },
  "events": [{
    "event_id": "example-01",
    "series": "consumer_prices",
    "period": "2026-10",
    "unit": "index",
    "source_ref": "https://www.bls.gov/schedule/news_release/bls.ics",
    "calendar": "dates",
    "uid": "synthetic-uid",
    "allowed_domains": ["publisher.invalid"],
    "evidence": {"enabled": false, "license": "reviewed-domains", "until": "2027-01-01"},
    "windows": ["pre_release", "pre_market", "after_close", "follow_up", "weekly"]
  }]
}
~~~

- 来源名须小写字母开头，之后至多 40 个小写字母、数字、下划线或连字符。`web` 与 `report` 保留。每个名称对应 `macro-名称.json` 中同名的 Finance 归档别名，以及 `feed-名称.json` 的单个采集配置。两处须匹配有效许可。`mode=fred` 运行 collect-fred，`mode=official` 运行 finance-official。两者各有独立的 enabled 开关。逐源设置独立缓存、容量和检查点。新来源总数上限 32，日程上限 256，配置总长上限 64 KiB。
- `until` 按美东自然日含当日，Finance 仍按精确失效时间复核。`interval` 为 60 至 604800 秒，`retry` 为 60 至 86400 秒，`max_daily` 为 1 至 1440，每 UTC 日合计常规和公告唤醒尝试。一次任务可能发生多次 HTTP 请求，供应商请求上限还须按分页、重试和跨任务合计核对。FRED 采集器另限每分钟请求。普通任务独立设限，单次命令最多 240 秒。工作进程约每 30 秒检查一次，没有配置时不运行。
- 示例中的 dates 须另行登记为发布日历，先完成其双副本核验。按 `recorded` 查询时点已收录的 UID，同一事件按最新改期执行，撤回、待定和无精确时刻时停止。每个事件须有官方 HTTPS 参考。没有日历映射时，须人工核准后直接提供带时区的 `scheduled_at` 并省略 calendar 和 uid。FOMC 会议日期不能充当声明公布时间。得知提前披露后录入 `released_at`，复核时剔除迟到预期。
- 重要公告前 15 至 30 分钟优先调度 pre_release，不受周末限制。其余按 XNYS 交易日，前一周至公告前的美东 08:30 至 09:30、16:00 至 17:00 分别检查盘前与收盘后资料。次交易日复核，周五 17:00 后可安排低优先级整理。公告时刻起两小时内独立唤醒获准来源，不被日常成功回执抑制。未命中窗口保留缺失。时钟统一换成 UTC。
- 各来源以独立文件锁管理。启动前记尝试和冷却期。官方接口先写收件，再由下一轮 resume 发布。FRED 由自身的持久游标协调收件和双副本核验。异常时先复核回执和待发布批次，不要清除状态重跑。

## 官方采集进程中断后如何恢复

守护器用隔离解释器运行 `scripts/production_jobs.py macro-feed`，由 `production_macro.py` 调度，一次只传一个来源名、`web` 或 `report`。原有 `production_jobs.py macro` 仍处理单来源 Drive 收件。未登记新调度不会启动新进程。Web 任务和 FRED 的持久游标仍走各自的路径。

1. 常规或公告唤醒先扣一次当天的来源尝试。在调用 `finance-official --stage-only` 前把恢复意图原子写到该来源的 `pending`。它只含来源名、模式与归档配置原始字节的组合摘要、当次常规或公告目录名和最早恢复秒数。写入失败时不会启动采集，已登记的尝试仍然保留。
2. 收到 `staged` 或 `pending` 后，下一轮优先执行 `finance-macro resume`。若进程中途退出或回执丢失，先等原重试冷却结束。常规采集间隔和已用完的来源额度都不会阻止核对暂存批次。发布操作使用独立的 `publish/status.json`、相同的每日次数上限和重试间隔，不重复扣来源尝试。未确认时不借机重采。
3. 每次启动命令前重读来源开关和归档配置。停用、过期、来源模式变化、归档配置变化时保留待核记录。配置只改空白也会触发重新核对。先确认原授权、存储位置、来源和双副本的一致性，再在仍有权使用的原配置下恢复。旧版仅含 `1` 的标记只能按原官方来源恢复，不得复用旧别名指向另一归档。旧版若在落标记前退出，先由运维人员在原环境查验 Finance 的暂存和检查点。
4. 命令尚未确认暂存时，核验结果为空可解除本次意图，下一次采集仍须通过原有频率和额度检查。已有暂存回执却返回空时保留标记并报失败。命令中断后看到 `current` 先核对 Finance 的活动检查点和双副本，主机回执不证明已取得该期新数据。重启不更改首次实收时间，停止调度也不撤回已发出的请求。

主机的宏观状态会保留失败或待恢复来源的 `retrying`，过期或触及日限额显示 `attention`。采集在写入健康记录前中断时，即使上一份记录显示成功，只要仍有待核标记，主机也会提示重试。另一来源正常或轮询进程正常退出都不会消除这项提示。

## Web 专用交接

每个事件的 evidence 单独登记允许收集和保存证据的域名组许可及美东到期日期。日历许可只用于确认时间。缺少有效证据许可时跳过该事件的 Web 请求，官方来源仍可独立采集。

先完成[日历费率设置](../docs/configuration.md#外部日历)。仅在审批后开启 web。单独的 `secrets/web-macro.env` 每行一个 KEY=VALUE，不展开 shell。仅 Web 读取。写入与常驻服务相同的 DATABASE_URL、WEB_OPENAI_CALENDAR_KEY_FILE、WEB_OPENAI_CALENDAR_MODEL、WEB_OPENAI_CALENDAR_RESERVE_MICROUSD、WEB_OPENAI_RATE_CARD 和可选的 WEB_OPENAI_OTHER_RESERVED_MICROUSD，另设 WEB_MACRO_EVIDENCE_ENABLED=1。费率为单行 JSON，包含 model、valid_until、max_input_tokens、input_per_million_microusd、output_per_million_microusd 和 search_microusd。配置必须与批准的费率与限制匹配。

常规日历和事件检索共用 PostgreSQL 的 `app.market_calendar_budget`，UTC 月上限100000000 微美元（100 美元）。达到 80% 时暂停低优先级工作。外部用途需提前扣除预留并设置项目侧监控。缺费率、密钥、账本或超额时不调用付费服务。失败与超时保留已预留额，重试再次核算。候选按事件、计划时刻和窗口分目录，单窗口最多尝试 3 次，最短间隔 90 秒。改期保留旧证据。预算不足、缺失、冲突或太迟均不产生虚构数值。

`$FERTILE_ROOT/macro-jobs/web/<摘要>/candidates.json` 仅为待核材料。审核人员必须核实发布方、原件摘要、单位、统计口径、目标期、许可和捕获时点，逐条生成受控 `macro-evidence.v1`。由 Finance 执行 `finance-macro --config CFG --series ALIAS import-evidence --archive PRIVATE_JSON`，再核验发布。搜索摘要、模型推断和不同来源的实际值与预期不能直接生成意外值。候选证据不随日常全栈备份分发。

## 健康、复核及回退

在 `$FERTILE_ROOT/macro-jobs` 按来源检查 health.json、quota.json、daily/status.json、公告回执、pending 和 publish/status.json。以 Finance 的抓取游标和已核验检查点判断实际进度。每小时检查是否需生成上个完整美东周六至周五的本地周报，见 `report/<周六日期>.json`。记录逾期或不可用来源、耗时、许可临期、待发布批次与事前快照缺口。按 slot 对照同期配置和私有回执查阅。格式漂移与网络失败均会拒收，须在原获权环境复核。周报本身不消耗模型额度。

停用时先移除调度配置，关闭 Web 付费入口，保留当月账本、收件和检查点。按授权另行保护受限证据。回退前移除旧版不识别的设置，执行[回退预检](../deploy/installation.md)。恢复后核对累计预留、错过的窗口和证据保留权，再逐源启用。禁止把补查当成事前捕获。

离线复验运行 `python -I -B tests/macro_schedule_test.py`、`python -I -B tests/production_test.py` 和 `python -B tests/supervision_plan.py`。均使用合成配置与隔离目录。
