# 健康巡检、告警与观察报告

[healthwatch](../scripts/healthwatch) 由 supervisord 管理的实例启动，默认每 30 秒采样一次。所有时间使用 UTC。使用本实例的 `FERTILE_ROOT` 读取运行目录、日志和备份。普通服务器的 systemd 核心五项由 systemctl 及 HTTP 端点验证。部署额外巡检时由运维安排其运行方式。[普通服务器部署指南](../deploy/linux-server.md)

| 文件 | 内容 |
| --- | --- |
| `logs/healthwatch/samples.jsonl` | 每轮探针的 ok、failed 或 skipped、原因及指标，含 profile、行情源、部署提交与采样间隔 |
| `logs/alerts/alerts.jsonl` | 各探针首次故障与恢复事件，含固定事件 ID |
| `logs/healthwatch/stdout.log` | supervisord 捕获的启动、配置和写盘错误 |
| `logs/healthwatch/backup.log` | 定时备份命令的输出 |
| `run/healthwatch-webhook.cursor` | 已投递或默认关闭通道期间略过的通知位置 |

## 探针与状态变化

healthwatch 的 HTTP 探针和 webhook 投递均发送 `fertile-healthwatch/<VERSION>` User-Agent。

`timeout_seconds` 默认 3 秒。公网就绪探针和本机行情探针各自计时，域名解析、连接、TLS 握手、发送请求、接收响应头和成功响应正文共用该次请求的期限。分段到达不会延长等待。成功响应正文上限为 256 KiB。超时、截断、超限或证书校验失败会记录失败。需要解析域名或使用 TLS 时，控制器启动短期 Python 子进程，超时后终止并回收。清单中的 `127.0.0.1` HTTP 探针直接访问本机端口。各次请求的时限不代表整轮采样时限。

网络探测结束后重新读取 UTC 时间，检查恢复点年龄并调度到期备份。即使公网或行情探针超时，巡检仍会检查磁盘和备份。排查时核对 `backup:schedule`、`backup:remote_full` 和 `backup:remote_hourly`。可在隔离的监管 Python 环境运行 `python -B tests/http_deadline_test.py` 验证超时与恢复。

- finance-api、finance-collector、web 的本地 live 和 ready 各有单独探针。服务清单来自 `scripts/fertile status --json`，启用项另查 supervisor 进程状态；postgres、worker、IB Gateway 等没有 HTTP 端点的服务使用进程探针。手动禁用与 replay 隐含禁用写 skipped；已启用服务缺程序或缺登录凭据记录 failed。
- `public:ready` 默认记录 `skipped`，本机压力测试期间保持此设置。此时没有公网探测请求或公网探针告警。未来生产服务器显式配置 HTTPS origin 后，巡检从该服务器独立请求对应的 `/healthz/ready`，要求 HTTP 200 和有效的 web 就绪 JSON。必需依赖均健康时，web 对可选依赖的降级状态仍视为入口可达。跳转、非预期 HTML、TLS 错误及 Tunnel 502/530 使该探针失败。不同运营商与地域的可达性需从相应地点测量。
- `market:fresh` 从 finance `/api/v1/market/status` 读取业务状态、每个标的的年龄和陈旧标志。统计标的数、陈旧数、观测到的最大年龄及数据源；缺少行情或数据心跳过期标记失败。未启用采集或旧版接口返回 404 会记录 skipped。
- 磁盘检查默认为部署根的父目录，对应 `/home/box`。可用空间低于 2 GiB 时告警。只统计当前实例有数据库的常规备份，要求合法 UTC 时间戳目录、`snapshot.json` 和 `SHA256SUMS`。恢复前快照、其他数据根或数据库、缺失实例标识的旧快照以及未来时间戳均不抵扣当日任务。最近有效快照超过 36 小时或没有有效快照时告警。外部 web 库的自动备份另需[专用连接配置](backup.md#配置)，目标不符时检查 `backup:schedule`。清单内容完整性由备份及恢复流程校验。
- `backup:remote_age` 报告依赖本机发布记录的最近已知远端恢复点。变更配置后另看 `backup:remote_coverage` 确认当前数据库、数据目录、WAL 产品选择和历史归档授权的覆盖，查看 `backup:remote_publication` 检查收件人、账户、存储配置和工具是否可用。旧缓存缺少证据时运行 `python3 scripts/backup_remote.py status`，若无匹配全量先执行 `full`。未启用远端时跳过相关检查。
- `backup:disaster_age` 报告独立可信副本已覆盖的整盘恢复点。点龄超过 3600 秒或没有可验证的恢复点时告警，远端观测降级也会触发本机记录水位告警。`backup:remote_full` 和 `backup:remote_hourly` 分别报告调度状态。小时任务确认最近全量丢失且无可用全量时会清除该时间，日全量可按原计划补跑，即使小时任务最终失败。复制发布记录后运行 `python3 scripts/backup_remote.py status` 实时验证，或加 `--cached` 查询最近观测。 [异地备份状态](backup.md#调度状态与轮转) · [发布记录副本](backup.md#发布记录副本和整盘恢复水位)
- 未就绪、已断开的服务与行情陈旧分别计时。业务健康不等同于 PID 存在；交易的订单核对、未决写请求和真实券商认证应结合 [健康检查](health-checks.md) 与 [Ruler 手册](ruler-runbook.md) 验证。采样不能发现两次轮询之间始末皆已结束的短暂故障，系统与守护日志可补充事件级时间线。

持续故障只写一条 failure，恢复写一条 recovery。短时抖动对同一探针、同一方向设 15 分钟冷却；冷却期内的样本仍完整保留，仍未恢复的第二次故障会在冷却结束后通知。重启从告警日志恢复去重状态。一个部署根同时只允许一个采样进程。巡检自己的异常保留在运行或服务日志；采样停止或写盘失败可在报告中识别为缺口。

### 期权采集

[开启补录](option-history.md)后核对 `service:finance-options:process` 和 `options:collection`。后者只读研究库的一行计数。进程号不符、心跳超前或超过 300 秒、盘位不足、任务阻塞或异常重试会报告失败。尚未发布的正常等待不算异常重试。到期积压和待投影数量单独显示，计数 10000 表示至少 10000。汇总状态按既有故障与恢复流程通知。加密诊断归档仅记录许可列表内的探针名与状态。

### 巡检中断后的恢复

同一轮的状态变化按检查顺序一次追加，落盘成功后再更新内存中的去重状态。重启时持有独占巡检锁，逐行回读告警。采样和告警日志都要求使用单链接常规文件。最后一个 JSON 缺少换行时会补换行。最后一条被截断且无法解析时，先将原始片段保存为同目录的 `<日志名>.partial-*`（权限 0600），同步文件和目录后再截去该片段。请保留片段并核对磁盘、重启时间及观察缺口。若保存失败，原始字节仍在原日志内。已换行的损坏告警不会被跳过，先停巡检并备份原件，再从可信副本核对和恢复。

探针遇到异常 HTTP 响应时独立记录失败。守护器状态格式异常时仍检查公网、磁盘和备份。系统时钟回拨后，未来的告警和备份尝试时间不再阻止新的状态变化或到期重试。核对时间同步和各恢复点的实际完成时间。

## 运行与配置

supervisord 模式下，在部署环境中安装控制端 Python 依赖，经 [Ruler 重启检查](ruler-runbook.md#重启与外部入口)启动服务。默认设置见 [deploy/healthwatch.yaml](../deploy/healthwatch.yaml)。如需覆盖，在 `config/runtime.env` 的 `FERTILE_HEALTH_CONFIG` 中填入 `$FERTILE_ROOT/config/healthwatch.yaml` 对应的绝对路径。覆盖文件接受同名配置、`disk_path` 和 `public_origin`。本地压测保持 `FERTILE_PUBLIC_ORIGIN` 未设置，覆盖文件中的 `public_origin` 省略或设为 `null`。普通服务器可在覆盖文件中填 `public_origin: "https://<your-origin>"`，或在运行环境中设置 `FERTILE_PUBLIC_ORIGIN=https://<your-origin>`。非空环境变量优先。配置更改后重启 healthwatch 并核对采样结果。

```sh
root=${FERTILE_ROOT:?先加载实例的 env.sh}
scripts/fertile status --json
tail -f "$root/logs/alerts/alerts.jsonl"
tail -1 "$root/logs/healthwatch/samples.jsonl" | python3 -m json.tool

# 仅在此实例没有运行常驻 healthwatch 时进行单次采样。
scripts/healthwatch --once
```

`--once` 写入一次测量日志，以 JSON 输出检查结果，跳过定时备份调度。通过 stdout 中每个探针的 state 判断依赖健康。常驻模式默认每天 03:00 UTC 异步调用 [backup.sh](../scripts/backup.sh)，错过计划时刻会在当天首轮补跑，失败在 15 分钟后重试。可设置 `backup_at_utc` 为 `"HH:MM"` 调整日备份时刻，或设为 `null` 停用备份调度。异地远端启用后另外调度远端日全量和小时增量，配置放 `config/backup.conf`。 [备份操作](backup.md)

### 定时备份的运行期限

在 `FERTILE_HEALTH_CONFIG` 中按任务设置正整数秒数。先在隔离环境测量高峰期的锁等待、采集、导出、加密、传输、核验和轮转总时间，留出余量。超过小时窗口时还须评估恢复点时效，调大上限不会放宽点龄告警。

| 巡检项 | 设置 | 默认值 |
| --- | --- | --- |
| `backup:schedule` | `backup_timeout_seconds` | 21600 秒，6 小时 |
| `backup:remote_full` | `backup_remote_full_timeout_seconds` | 64800 秒，18 小时 |
| `backup:remote_hourly` | `backup_remote_hourly_timeout_seconds` | 2700 秒，45 分钟 |

回退到不支持这三个设置的版本前，先暂停调度并等到任务退出，保留新版覆盖文件的私有副本。旧版加载器拒绝未知键。请改用不含这三个键的兼容覆盖文件，并设置 `backup_at_utc: null`，避免旧工具误判异地备份目标。升级回来后核对[当前备份覆盖](backup.md#调度状态与轮转)，恢复新版设置并重启巡检。

这些期限只作用于 healthwatch 在 Linux 上启动的定时任务。手工备份、恢复、显式轮转和独立 systemd timer 沿用各自的运行策略。每项任务单独从启动时以单调时钟计时。时钟校正、跨过 UTC 整点、巡检网络等待都不会重置该期限。全量与小时任务可独立上传，同类任务同一时间只允许一组写入进程。

巡检停机、异常退出或任务超时后，独立守护进程向备份进程组发送 TERM，等待 3 秒，再向仍在运行的进程发送 KILL。通过 Linux 子进程回收器收养并清理单独建会话的辅助进程。若守护进程意外退出，工作进程通过 Linux 父进程退出通知检测失联，停止任务并清理自己的后代进程。工作进程与守护进程共持任务锁，清理完成后释放，排队的手工备份可继续运行。若内核仍在等待存储 I/O，检查挂载、磁盘和工具进程，切勿移除锁文件或强行并发执行同类任务。

超时采样显示 `timed out`，等待清理时保持失败。巡检收到超时或中断结果时重新记录尝试时间，缺少到期恢复点时等待 900 秒后重试。重启巡检仍会读取该时间。若备份已提交而轮转超时，仍会上报本次失败，已完成的点无需重复发布。检查 `logs/healthwatch/backup.log`、采样记录和[备份中断后的核验](backup.md#备份中断后的核验)。守护进程以 124 表示超时，以 125 表示中断或同类任务仍占用锁。

## 可选 webhook

默认只记本地告警。经运维确认后可在根目录的 `secrets/alerts.env` 配置单行 `ALERT_WEBHOOK_URL`；文件必须由运行账号所有、权限为 0600 的常规文件，URL 必须使用 HTTPS。独立测试仅投递至本地 TLS 接收端。不要将地址、token、账户或密码提交到 Git。

推送体为对应的 JSON 告警，事件 ID 同时置于 `Idempotency-Key` 请求头。发送失败保留游标，后续重试，并由 `webhook:delivery` 本地记录投递故障。网络中断或进程在服务端接收后、写入游标前退出时，接收端可据相同事件 ID 去重。关闭通道期间记录的事件不在日后集中重发。归档日志前保留原始样本与告警的匹配时间窗，避免报告丢失故障起点。

每批最多处理 8 条日志记录，共用一次 `timeout_seconds` 预算。接收端应及时返回完整的 2xx 响应，推荐返回 204。响应超时或不完整时，游标停在第一条未经确认的记录前。已确认记录保留原有进度。排障时核对事件 ID，避免把含密钥的 URL 写入日志。

仅在游标已原子替换并同步父目录后才确认本次推进。写入失败时可能再次投递相同事件 ID。负数、非整数或落在记录中间的游标会暂停该通道，巡检继续采样并报告故障。先保存游标和日志，依据接收端的事件 ID 核对最后确认的完整 JSON 行，将其末尾换行之后的字节偏移原子写回游标。下轮会重新读取，禁止通过删除游标跳过积压。轮换日志时停巡检并先确认投递进度，保留原日志和游标的匹配副本。新建空日志时把游标同步设为 0，再启动并核对新事件。

## 可选的 IBKR Paper 首月验收

[完整操作手册](paper-trial.md)说明独立 Gateway、零委托探测和首次执行。巡检覆盖文件增加 `paper_trial: true` 后，healthwatch 检查本机雷达、采集新鲜度、决策输入、心跳、待确认委托及账户核验，无需执行权限。可配置 `paper_input`、`paper_scanners`、`paper_theta`、`paper_min_live_pct`、`paper_min_ready_pct`、`paper_min_daily_pct` 和 `paper_probe_max_age_seconds`。同一窗口内保持门槛固定。

执行 `scripts/paper-report --days 30` 读取截至当前的连续样本。另可加 `--format html` 生成只在本机查看的 HTML，或用 `--format json` 接入受限检查流程。已开通 webhook 时，报告统计观察期间成功收到的去重 HTTP 回执。所有必检项正常仍可能缺少自然触发或完整双向成交，查看综合验证的待核实项。

## 24 小时观察

在完整部署启动后记录观察开始时刻和环境，持续采样实际墙钟 24 小时。用 [soak_report.py](../scripts/soak_report.py) 指定同一窗口及报告路径。下例创建当前部署的本地报告；提交前复核来源、域名和跨版本情况。

```sh
root=${FERTILE_ROOT:?先加载实例的 env.sh}
mkdir -p ops/reports
python3 scripts/soak_report.py \
  --samples "$root/logs/healthwatch/samples.jsonl" \
  --alerts "$root/logs/alerts/alerts.jsonl" \
  --start "$OBSERVATION_START_UTC" --end "$OBSERVATION_END_UTC" \
  --label "$OBSERVATION_ENVIRONMENT" --require-hours 24 \
  --output "ops/reports/$(date -u +%F)-soak.md"
```

报告列出每项探针观测可用率、断线次数、恢复耗时、未恢复事件、行情最大陈旧年龄、跳过原因、采样缺口和实际告警。覆盖不足或存在缺测时仍生成报告，时长门禁以非零状态退出。应写明使用真实 paper 或 replay、是否启用了公网探针，以及是否覆盖美股交易时段。已启用公网探针时记录实际 origin。隔离容器、回放源和测试 TLS 入口均按其实际环境标记。

巡检从同一轮 `scripts/fertile status --json` 的 `deployment` 读取来源。两种进程管理器按本轮服务计划逐项核对 profile、行情源和各服务的部署提交，排除已禁用的服务。某一项缺失、无效或不同，该项记为 `null`。没有可核对的服务、状态不可用或旧控制器不提供来源时，三项均为空。启用服务的进程和探针故障仍由对应检查记录，来源一致不代表服务健康。

逐服务换版可能保持 `current` 不变。混合部署期间应暂停单一版本验收，待服务版本统一后重新选择完整窗口。旧巡检记录仍可读取，但其版本来自 `current`，无法排除独立换版。正式验收应使用更新后的控制器和巡检器共同记录的新窗口。

supervisord 写入候选配置、重载中断或核对失败时，`supervisor:process` 可能记录 `UNCONFIRMED`。状态报告保留实际进程信息，`profile`、`market_source` 和 `release` 均为空。该样本不能用于通过单一来源验收。按[重载中断](ruler-runbook.md#supervisord-重载中断)恢复后重新开始验收。重复核对相同计划时保留已确认的快照。

验收某次部署时，在上述命令中加上 `--require-single-source`。报告会分别显示采样时长和部署来源的结果；任一门禁未达到都会写出报告并返回 1。单独使用该选项时，时长门限为 24 小时。每条窗内样本以及实际用于覆盖窗口边缘的相邻样本都须具有相同且非空的 `profile`、`market_source` 和 `release`。例如窗口止于两轮巡检之间，下一轮已经换版时，该窗口的来源门禁失败。端点恰好落在采样时刻时，只使用该时刻以内的证据。窗口内零样本、采样断档或缺测均不能通过整体验收。

长时间窗可直接读取原始 JSONL。汇总器逐行计算探针计数、行情年龄极值和连续故障，内存开销主要取决于报告列出的故障、缺口、来源分段、告警及不同的跳过原因。

现有网站、Cloudflare 和 DNS 由 Ruler 管理。部署脚本和巡检无需访问 Tunnel 凭据。

本机账户巡检只对 `127.0.0.1` 的 `GET /api/v1/accounts` 采用 12 MiB 响应上限，以容纳 24 个账户总览。其他探针仍限 256 KiB。读取超时、截断和超限均报失败，日志只保留汇总计数。
