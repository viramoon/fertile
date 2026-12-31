# 生产运行摘要与故障定位

[设计决策](../docs/adr/ADR-010-observation-summaries.md) · [本机诊断与加密归档](accounts-diagnostics.md) · [CLI](../scripts/observations.py)

该入口默认关闭。生产机仅提供运行证据。日常运维可读脱敏统计，逐任务回执另按研究授权交付。研究假设、清洗判断、档案、复盘和报告用 [Agent 仓库](https://github.com/viramoon/agent) 的已合入版本。不得把研究档案或留出集挂到本进程。

## 接入前

沿用部署根 `FERTILE_ROOT` 及 [运行时配置](../docs/configuration.md)。下文 D 表示解析得到的 `FERTILE_DATA_ROOT`。使用主机服务账户、Python 3.12、私有持久卷，先设置 `umask 077`。正式采集和 replay 使用不同的 D、身份和远端根。保留现有 diagnostics、healthwatch 和 age 授权，建议在已有环境启用 observation 模式，以取得成功与失败事件。只记录失败时，长时间沉默不能证明恢复。

| 输入或输出 | 来源与边界 |
| --- | --- |
| 主机 | 仅读取 Linux 计数器、最近一条 healthwatch 样本、已知服务的进程计数、可选 systemd 退出状态、生产状态和回测队列只读统计。临时文件 fsync 测量所在卷。不能推断远端落盘耗时 |
| 事件 | 增量读取 `D/private-diagnostics/{system,finance}-<UTC小时号>.jsonl`。原有本地与加密归档逻辑不变 |
| 分源扩展 | 使用含 [Finance #266](https://github.com/viramoon/finance/issues/266) 的同版构建。明确授权后预建 `D/private-diagnostics` 和空的 `sources` 子目录，两者 0700。生产进程下次启动时向其子进程传递 `FINANCE_SOURCE_OBSERVATIONS`。其他独立采集进程需按各自授权指定同类私有根，未接线的来源保留未知。不要把本机凭据带到计算节点 |
| 计算扩展 | 使用含 [Finance #267](https://github.com/viramoon/finance/issues/267) 的同版构建。仅当本用户已获准只读访问本机账本时传 `--ledger` 及其真实 `--kind`。同一账本必须按用途隔离。按更新时间窗口统计尝试状态与实测量，跨期快照不可直接相加。retry_attempts 的 sum 是本窗重试序号大于零的尝试数，n 为序号已知的尝试数。耗时按 worker、attempt、discovery、submission 或 unknown 分组，不跨起点相加。远端节点的计算回执通过独立研究目录按尝试标识核对 |
| 状态 | `D/private-diagnostics/observations/observations.sqlite` 和排他锁。目录 0700、文件 0600、禁止符号链接。不得编辑、跨主机复用或放到同步目录。保留待发队列与本地可信回执 |
| Drive | 每个发送者使用专门 OAuth 授权及独立空文件夹。使用该应用创建、可由 drive.file 访问的目录。只向运维 Agent 授予该目录读取权，无写权限。禁止与配置、加密日志、备份、历史、策略、收件箱、结果、开发或留出目录重叠。管理员核查共享继承、快捷方式、父子目录与真实授权范围，代码只能核对本机已知的目录和令牌冲突 |

仅在用户决定上传时，使用独立私有 rclone 配置 `$FERTILE_ROOT/secrets/observations-rclone.conf`（父目录 0700、文件 0600）。仅一节 `[observations]`，使用 `type = drive`、`scope = drive.file`、独立 `root_folder_id`、对应 OAuth token。可含配对的 client_id/client_secret。不得复制现有生产密钥或更改文本冒充较小的授权范围。运行时只向固定的 `/usr/bin/rclone` 传递重建的单节配置，拒绝读写目的地漂移。

## 执行与核对

在已审核的同版总仓目录执行。以下命令无远端写入。

~~~sh
python3 -I -B scripts/observations.py check
python3 -I -B scripts/observations.py once
python3 -I -B scripts/observations.py status
python3 -I -B scripts/observations.py list --hours 24
python3 -I -B scripts/observations.py show --hours 24
~~~

`check` 只检查本机，不能证明远端可用。以下示例仅供正式授权后操作。按需省略 `--sources`、成对的账本选项或 `--drive`。提供 `--drive` 会授权补传所有本机尚未确认的留存摘要，须先用 show 审核并确认历史范围。

~~~sh
python3 -I -B scripts/observations.py check --sources --drive
python3 -I -B scripts/observations.py follow --sources --drive --max-mib 256
~~~

需要核对双副本和开发快照时，给 `--sources` 追加 `--history-cache-root "$FERTILE_ROOT/cache/history"`，外置缓存换成已授权的实际缓存根。只取缓存回执和其 `research-snapshot` 状态库中 dev 的水位。可用 `--macro-index-path "$AUTHORIZED_INDEX"` 指定受权的宏观投影 SQLite，禁止传入原始消息、留出集或未经许可的存储路径。未提供时不查询附加水位库。

要计入同机计算，在 follow 命令后追加 `--ledger "$AUTHORIZED_LEDGER" --kind research`。调试、合成和验收分别指定 debug、synthetic、acceptance。流程使用个人授权的单一运行身份，前台循环每分钟采样，独立线程限速发送，不注册定时任务或修改服务。生产账户授权不依赖此进程。不能将主机角色配置复制到节点。

- UTC 毫秒，窗口左闭右开。每小时结束后预留两分钟再封存，午夜另产生日汇总。首次从上一小时开始，停机后每轮最多追三小时。超出保留窗的小时数 `unobserved_hours` 与恢复起点 `cursor_hour` 同时写入本机库，首份摘要生成失败后重试不会重复计数。缺失和无权限不能当作正常零值。版本为封存或发现时当前构建标识，追补历史需另核部署时间。
- 主机采样中断时，仍能读到的分区、积压或执行账本保留为 partial。仅有当前账本快照时另标 snapshot_only，供核查积压，不计入已观测小时数。能证明窗内有完成量、时间水位更新或实际计算尝试才计入该时段。每个流按最多 4096 条一批处理，批内按事件时间稳定排序。比同一服务、模块、阶段已处理记录更早的迟到证据计入 invalid_records，保留原始本机证据供核查，避免重开或解除已经发布的故障。超长行只跳过该行，未写完的尾行等到封存再判缺损。
- `fertile.observations.v1` 包含采样数、预期分钟数、探测状态、进程、队列及资源统计、故障、分源信息和同步情况。complete 要求分钟和健康样本齐备、分源窗口没有缺口、无发现的损坏或事件截断，且指定的计算账本导出未失败。其余标 partial 或 missing。该标记不证明每个上游或每个分区都完整。取采样末值或按 n 算均值，只有区间增量才可求和。对照采集、计算、诊断和同步 CPU、内存、队列与新鲜度的同期变化，不能由相关性直接推断因果。PID 或系统服务采样可能遗漏短时进程。
- `sources` 按来源独立统计。无测量则字段为空或缺省。分区当前状态与时间窗新增完成数分别解释，不能用当前账本重建历史真值。休市、无交易、未采集、失败、权限、部分、未核验、已核验均独立保留，统计有效性由外部研究核验。缺少同版导出器时 source_error 或 compute_error 为 unavailable。
- `fertile.incident.v1` 按服务、模块、阶段与错误码聚合。首发、恢复独立成文，持续故障按小时更新累计次数。同一事件取最新状态，禁止累加版本。一次故障以同组首次有效成功的时间为恢复时间。同批次后续成功只推进该组的时间水位，出现新故障后重新判断恢复。是否自动恢复没有依据时为 null。单窗口最多列出 256 项，超出时按独立事件清单核对。使用 `python3 -I -B scripts/observations.py context --event-id "$EVENT_ID"` 在本机查首发和最近发生或恢复前后各五分钟、上下文缺口、部署版本与可用的 trace。已有追踪号用 `scripts/diagnostics trace "$TRACE"` 核对，更早记录遵循原受保护恢复流程。
- Drive 路径为 `system-observations/{hourly,daily,incidents,manifests}/YYYYMMDD/`，日期取发布对象的窗口结束或事件时间 UTC。按时间和发送者先查清单，核对键、长度与 SHA-256。正文和清单均需读回一致才记 verified_ms。每个对象不超过 512 KiB，断点在对象之间，响应丢失先查后传，冲突保留待查。回执不替代外部信任根。禁止从 Drive 执行任意命令。
- status 查看 fresh、cursor_hour、cleanup_failed、占用、是否绑定、等待数、最早时间、错误和最近确认。无绑定时 pending 表示仅在本机留存。故障后自动退避，单轮最多八份。停止循环后可用 `python3 -I -B scripts/observations.py sync --drive` 单轮补传。发件失败不阻塞主业务。检查目录授权与剩余空间，不要删除待发库来清除告警。
- 沿用 `FERTILE_LOG_RETENTION_DAYS`，本机摘要和样本额外保留一天便于日结，启用 sources 后仅清理专属合规小时文件并多留一小时。已绑定或已明确请求同步后待发对象不自动淘汰。数据库默认 256 MiB，上限可设 8 至 4096 MiB，另给 SQLite 事务、原诊断、分源事件和临时文件预留空间。达到上限采样会失败，需先恢复同步或扩容。远端保留由授权所有者管理，不自动删除。停用时终止独立进程，保留本机库，撤销独立授权，停写后移开专属 sources 目录，按常规维护窗口让子进程退出旧环境。无需回滚交易库。

## 隔离验收

仅运行标准库、现有测试和替身。三个路径参数分别为独立的来源、回执、Agent 检出。两项 Finance 变更正式合入后可指向同一检出。无须更改 gitlink。

~~~sh
python3 -I -B tests/observation_test.py -v
python3 -I -B tests/observation_feedback.py --sources "$SOURCES_TREE" --receipts "$RECEIPTS_TREE" --agent "$AGENT_TREE"
~~~

完整合成报告输出到标准输出。测试模拟超时后重启恢复，实际运行本地合成 CPU 任务、追加和恢复两份独立研究档案、生成日报和周报。示例摘要如下。

> **合成日报**　24 小时内只有 1 小时有样本，证据不足。IBKR 历史接口替身两次超时后出现成功记录，限频和权限事件仍需核查。3 个预期分区中 1 个已核验、1 个部分覆盖、1 个权限不足，尚未做统计评价。P1 优先核对采样与同步中断，按来源检查补数积压。
>
> **合成周报**　发起 2 个课题，1 个被证伪，另 1 个无需计算、仍在进行。计算尝试 2 次。两段各两小时的等待重叠一小时，合计等待 3 小时。历史未确认，环比未知。

真实 Drive OAuth、共享权限、rclone 网络故障、供应商服务、Colab、生产负载及完整运行周期均需由用户另行安排验收。
