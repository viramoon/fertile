# 盒子备份与恢复

巡检默认每天 UTC 03:00 调用一次 `scripts/backup.sh`。时间和备份过期阈值由 [巡检配置](../deploy/healthwatch.yaml) 决定。手动执行相同命令会输出完成的目录名。每个快照保存在 `$FERTILE_ROOT/backups/<UTC 时间戳>/`，只有在文件落盘、生成 SHA256 清单后才以该名称发布。并发备份与正式恢复由 `run/backup.lock` 串行化。

备份账户无法列出待复制的目录或暂存目录时，命令会退出并报告出错路径。上一次成功的恢复点仍可使用。检查该路径的挂载状态和目录权限，修复后重新运行 `scripts/backup.sh`。

快照按实际复制的目录记录 `snapshot.json` 的 `trees` 字段。如果旧快照将目录标为缺失，却保存了该目录下的内容，恢复预检会点名该目录并终止，避免正式恢复时遗漏文件。

## 数据与位置

识别停用行情时只检查研究数据集。历史收件箱 `research-v2` 和调度账本 `drive-colab` 均保留在原主机，扫描时跳过两者。恢复目标包含任一目录时仍拒绝覆盖。

[期权研究与雷达](option-history.md)的 `market-radar` 私有目录不进入本机或远端普通备份。遇到旧数据根嵌在备份候选树内时，备份和就地恢复会拒绝覆盖私有目录。需按原授权在独立路径恢复或重新获取数据。加密诊断日志只保留受控状态，不包含逐笔库。

`private-strategies`、`private-accounts`、`private-subaccounts` 与 `private-diagnostics` 同属私有运行目录，不能作为常规备份或回填路径。按[双通道说明](host-setup.md#双通道与执行账本的许可核对)单独保护子账本与合约映射。重新上线前先核对持仓与委托回执，恢复不授予交易许可。已核验策略从[独立云盘目录](../docs/configuration.md#私有分钟策略同步)恢复，未上传的版本须先在发布端核对。固定计划、授权、OAuth 配置和执行凭据分别保管。决策库随原有 `finance-state` 规则处理，可能含逐分钟因子值、投票和持仓明细，不应作为可分享日志。

[研究服务专用冷备与对账](../deploy/research-service.md#专用冷备恢复和回退)在角色停机后分别保存收件箱、审计、揭示及见证，独立保管最新检查点。恢复保持禁用直到显式启动。

[研究计划](../docs/distributed-research.md)的 `research-v2` 为私有收件箱保留。本地和异地通用快照跳过研究根下的整个收件箱，继续采集已发布的日线。不会通过恢复日线来恢复请求、控制修订或尚未同步的内容。恢复需要替换或移除含收件箱的目录时，即使选择覆盖也会停止。应另选独立空目标，保留原件，在原授权范围内单独核对未传记录、版本和进度。旧快照没有研究目录项时，原研究根照常保留。不要将通用备份作为研究同步或授权渠道。

[Drive 研究任务](../docs/research-workflow.md#drive-研究任务)的 `drive-colab` 控制目录也按此边界保护。通用快照跳过整个目录，包括暂存的明文分区。恢复拒绝覆盖其中的任务账本和认领记录。另行停机保护本地控制历史，先核对研究账号活动会话和云端回执再恢复调度。

异地快照导出 `--snapshot-to` 也会拒绝私有目录及其子目录。为防止把私有对象的其他文件名收入快照，采集中的普通源文件有多个硬链接时会中止。先查清链接来源和数据归属，避免直接删除原件。已完成的快照之间仍可复用经过核对的 Parquet 分区。

- PostgreSQL 17 使用 `pg_dump --format=custom --create` 导出整个 web 库，包含表、数据、自增序列和数据库级权限。集群角色、服务器扩展或自定义表空间须在目标 PG 实例先准备好。
- 从 `$FERTILE_DATA_ROOT/finance-state/` 保存业务状态。SQLite 数据库使用在线备份接口和 `quick_check`，包含 WAL 中已提交的记录。进行中的作业临时目录、锁文件与 SQLite sidecar 会被排除。
- 本机 F3 行情以产品的原子 `checkpoint.json` 为准，保存本机获准留存的 WAL、访问策略与质量记录。已封段按清单核验，活动段只复制该截点的已提交字节。写入端继续追加或封段时，新记录留给下一次备份。投影、写锁和 `.seek` 索引由运行程序重建。快照发布与恢复预检均核对段清单、连续范围和已提交长度。设置了 `FERTILE_BACKUP_WAL_BIN` 或部署中有 `current/bin/finance-market-wal` 时，还用原生读取器复核 `local_durable`。在独立恢复机上也应提供对应版本的读取器。
- 先保存原子发布的 collector 水位，再枚举 catalog 的正式 Parquet 与来源标记。若采集器同时发布新文件，快照可以包含比记录水位更新的数据。collector 恢复时从磁盘重建水位并去重回放。备份和恢复会检查 `collector/catalog.json` 与 `.finance-collector/source.json` 一致。首次备份复制 Parquet；之后同路径内容与上一快照 SHA256 相同则硬链接至前一次快照。恢复的活动文件是独立副本。
- 本机与异地快照使用各历史序列的共享锁，保存 `catalog/historical/` 下 `current` 所指版本的 Parquet 和 `dataset.json`。持有写锁的历史导入完成后，备份才读取该序列。快照用纳入校验和的普通文件 `current.json` 记录版本名。正式恢复前停止历史导入，由支持该记录的恢复工具在暂存目录重建相对 `current` 链接和序列锁。
- 历史 K 线读取 `.finance-collector/writer.lock` 保护的正式 Parquet 与来源标记，并核对对应 `finance-state/historical/<来源>/<规格>/catalog.json`。Binance 现货逐笔归档使用 `.writer.lock`，仅保存已发布的 `YYYY-MM-DD.parquet`。恢复为两种布局重建锁文件。非空未知布局、缺少写锁或来源冲突会中止备份。若已有这两类数据，覆盖恢复前先核对快照里的标的、日期和行数，旧版快照可能漏掉这些文件。
- 新增两类历史布局只有在明确核准对应来源的全部序列后才能备份到私人 Drive。将获准的来源写入 `FERTILE_BACKUP_HISTORICAL_SOURCES`。任一在用来源未获准时整次异地发布停止。本机备份不需此设置。
- 保存持久目录 `$FERTILE_ROOT/config/` 中的非机密配置。部署代码、锁定依赖和默认配置由 release/gitlink 提供。密钥须放在 `$FERTILE_ROOT/secrets/` 或对应的密钥目录。这些目录、Cloudflare 凭据和 Gateway 登录状态均在备份范围之外。paper 的 `data/ibgateway` 和 live 的 `data/ibgateway-live` 均禁止作为备份源和恢复目标。配置中的私有密钥文件名和额外的 `.env` 被排除，唯一公开环境配置是 `config/runtime.env`。该文件及普通 YAML 不应包含密钥。
- PG 的逻辑快照与 finance 的快照各自一致，对账时应保留原作业 ID 和幂等键。快照没有跨两个存储的共同事务时点。仅保留本机备份时，整机或整块持久盘丢失就无法恢复。

## 私人 Google Drive 加密备份

异地备份默认关闭。启用后，日全量默认于 UTC 03:00 创建，每份全量可独立恢复。小时增量以已验证的恢复点为父点，记录增删与变更。PG 与 SQLite 继续使用本机快照的逻辑导出与在线备份方式。每个存储的快照截点独立，恢复后应按作业、策略版本、事件位置与幂等键对账。

盒子用 age recipient 公钥加密数据对象和恢复清单，再由 rclone 传输密文。远端的目录和对象使用不含快照路径的标识。工具核对密文文件集合、长度和 SHA256，数据对象通过读回校验后最后发布加密清单。数据上传失败时，本次恢复点不会发布。保留策略默认选择最近 7 个 UTC 日点、4 个 ISO 周点及这些恢复点所依赖的备份。外部生命周期规则请勿直接作用于该专用备份目录。

### 首次启用

由 vira 选择私人 Drive 账户，确认共享配额中可供备份使用的容量，并选择离线恢复密钥保管方式。容量估算应包含每日完整集、小时增量、短期失败重试和保留窗口。按实际快照大小和带宽测量首次全量所需时间。仅将获准用于私人加密备份的数据纳入异地备份。启用前核对传统采集 catalog、研究 catalog 和持久业务状态的配置路径及对应许可。

安装 age 和 rclone。从仓库的空值模板在运行根内安装以下两个文件。`$FERTILE_ROOT/secrets` 由运行账户持有，权限为 `0700`，配置文件为同一账户持有的 `0600` 普通文件。

- `$FERTILE_ROOT/secrets/backup.env` 填写 `AGE_RECIPIENT` 和 `DRIVE_ACCOUNT`。`AGE_RECIPIENT` 是 vira 离线生成的原生 age X25519 recipient 公钥，`DRIVE_ACCOUNT` 是授权给 rclone 的私人 Drive 账户邮箱。 [公钥与账户模板](../deploy/backup.env.example)
- `$FERTILE_ROOT/secrets/backup-rclone.conf` 只配置一个命名的 `drive` 后端，必须将 `root_folder_id` 指向私人 Drive 专用目录，OAuth 令牌来自上述账户。`FERTILE_BACKUP_REMOTE` 填写该命名目标，可指定其下的专用子目录。 [传输模板](../deploy/backup-rclone.conf.example)

把 age 私钥与部署盘分开保管。若个人电脑仅保留了私钥文件（即使不含 `# public key:` 注释行），可随时离线执行 `age-keygen -y /path/to/offline-age-key.txt` 导出对应的 `age1...` 公钥，切勿将私钥提交到服务器、日志或聊天。生产机两步迁移（独立于整机灾备）由 [主机配置页](host-setup.md#首次连接或从云盘迁移) 管理：rclone 授权 JSON 单独导出/导入且绝不进入 age 恢复包，敏感凭据、逐产品采集参数与 Colab CU 设置仅用 age 公钥自动增量同步并在强制远端回读校验后发布；升级阶段支持复用未变密文或仅持公钥从同修订完整本机配置转换重加密（区分「密文已校验」与「实际解密恢复已验证」），候选配置未整批提交前不替代最新恢复点。恢复材料包括私钥、公钥、Drive 账户、专用目录定位信息、在新主机重新取得读权限的方法，以及经独立可信渠道保存的发布记录。在隔离空目录验证可用后记录演练日期与结果。每个备份目标在首次上传数据前绑定当前 recipient。更换 recipient 时，为新配置分配独立的 Drive 目录和命名目标，保留旧私钥和对应恢复点，直至在新目标上验证独立全量。开发预览中已有数据但未绑定 recipient 的目标同样需要新的备份目录。T2b 旧格式应留在独立的归档目录。如需恢复旧格式，在隔离环境用对应旧版工具和离线保存的旧解密材料操作。切换到 age 后，盒子的传输配置仅保留 Drive 后端。

### 调度、状态与轮转

首次启用后先手工运行一次 `full`，建立小时增量的起点。一个远端归一个发布实例，使用同一 `FERTILE_ROOT` 协调发布和轮转。supervisord 实例通过 healthwatch 调度。日全量默认在 UTC 03:00，小时增量在整点到期。到期任务可补跑。失败后按 15 分钟间隔重试。全量与小时任务可分别上传，各自的恢复点按截点发布。普通服务器按需为两个命令编排独立的 systemd timer，分别使用 `OnCalendar=*-*-* 03:00:00 UTC` 和 `OnCalendar=*-*-* *:00:00 UTC`，设 `Persistent=true`。对应的 oneshot 服务以实例运行账户执行，显式指定同一 `FERTILE_ROOT` 和发布目录，并为任务提供 PG 客户端路径。每台实例使用一种调度方式。

```bash
python3 scripts/backup_remote.py full
python3 scripts/backup_remote.py hourly
python3 scripts/backup_remote.py status
python3 scripts/backup_remote.py status --cached
```

`status` 使用本机 `run/backup-remote-points/` 中的发布记录验证远端候选链，核对加密清单和对象的长度与 SHA256。发布记录绑定远端配置和 recipient，包含快照清单，由运行账户私下保管。候选链损坏时报告更早的已验证恢复点，若无完整链则返回空水位。每次小时备份也会核验选用的父链，再上传本次新增或变更的对象。日常发布、状态和轮转都可使用公钥配置运行。估算小时窗口时应计入候选链的读取带宽，备份暂存需要容纳本次上传的全部密文和最大单个明文对象，正式恢复另需暂存空间。

`status --cached` 和 healthwatch 从 `run/backup-remote-status.json` 读取最近的本机记录水位，采样不请求备份 Drive。小时任务确认已有点从远端消失或无法通过完整性检查后会更新缓存，即使该次任务未能发布新点。没有有效全量时，缓存中的全量时间为空，日全量按调度规则补跑。远端访问故障导致实时检查无法确认状态时，保留最近已知观测并标记降级，供排障使用。

查看状态时分别核对历史记录、当前覆盖和发布条件。所有时间使用 UTC，缺值为 `null`。

- `last_recoverable_point`、`last_recoverable_at`、`age_seconds` 和 `last_full_at`、`last_hourly_at` 保留该命名远端最近一次已知的恢复点、点龄及分类时间。`last_recoverable_scope` 为 `local_journal`。切换数据库或数据目录后，这些点可能属于其他实例。正式恢复时请核对点 ID 和恢复目标。
- `coverage_status=verified` 表示最近核验的全量与相应小时链匹配当前行情源、数据根、catalog、研究目录、PG 主机、端口、数据库、WAL 产品选择和历史归档授权。`current_recoverable_point`、`current_recoverable_at`、`current_age_seconds` 表示这组点的最新水位。`current_full_at`、`current_hourly_at` 供定时调度判断。切换目标后先运行 `full`。小时任务只接续同一目标的完整父链。
- `publication_status=configured` 表示本机能读取当前收件人、账户和 rclone 配置，所需的 age、rclone 和已配置的 WAL 工具也有执行权限。配置缺失、工具不可用或同名远端切换了收件人或存储配置时分别报告 `configuration_unavailable`、`tools_unavailable`、`profile_changed`。OAuth 令牌正常刷新不会改变归属。缓存检查不会运行工具、联网或核实远端权限，公钥匹配也无法证明离线私钥仍能解密旧备份。
- `coverage_alert` 表示缺少当前覆盖、点龄超过 3600 秒、时间在未来或观测降级。`publication_alert` 表示本机发布条件异常。任一告警或历史水位异常都会令 `alert` 为真。`degraded` 表示远端观测或恢复链出现故障。整盘恢复另看 `disaster_alert`。

升级后遇到 `coverage_status=legacy`，说明旧缓存缺少目标或父链证据。先执行 `status` 实时检查，旧缓存仍按原计划调度。若当前无法匹配全量，执行一次 `full` 再恢复小时任务。若报告 `journal_unavailable`，请检查本机全量及小时链发布记录是否存在、归属运行账户且权限为 `0600` 或 `0400`。从可信副本补齐后执行 `status` 复核。对于本机发布记录，缓存检查只看文件位置和权限，完整内容校验由实时核验完成。切换目标或密钥前暂停发布，保留旧归档、私钥和原发布记录。迁移到独立的新远端时按[首次启用](#首次启用)操作，在新目标验证独立恢复。

日点和周点均从独立全量中选择。保留最近 7 个有全量的 UTC 日期及其小时链、最近 4 个有全量的 ISO 周各自最新的全量，以及最新可恢复点和演练凭据所引用点的完整链。配置独立发布记录副本时，也保留副本覆盖的最新可恢复链。执行 `python3 scripts/backup_remote.py prune` 显式轮转。日全量在满足轮转条件时也尝试轮转。两种方式均要求最近 7 天内成功完成一次当前目标的实际隔离恢复。旧格式缺少目标标识的点、其他实例的点及其父链均保留，请为历史归档预留空间。每次轮转先核对远端清单、父链与对象清册，再流式核对所有保留点及其依赖对象的密文 SHA256。可信发布记录缺失、已配置的副本没有覆盖完整链，或校验失败时，均停止删除。每次删除清单、清理密文和移除本机记录之前，工具会再次核对当前目标、发布配置、保留周期和独立副本设置。检测到变化时停止后续删除。先暂停调度并等待正在执行的任务结束，再变更配置，已经提交的删除请求无法撤回。估算轮转窗口时应计入读取这些数据的带宽和独占锁持有时间。Drive 默认删除到回收站，空间不足时先检查共享配额、回收站和备份规模。将容量调整交给运维。

上传故障后重试会使用新恢复点。无提交清单的对象不会成为恢复点。通过轮转检查后，工具清理属于当前目标、超过七天且有本机发布记录的此类对象。检查发现远端清册异常、保留链对象损坏或读取故障时，本次轮转在删除前终止，保留旧恢复点和未提交对象供排查。本机通常会在命令退出时清理 `$FERTILE_ROOT/backups/.remote-*` 暂存，强制终止后可能留下残余。确认无备份或恢复进程使用对应暂存目录，再按现场空间需求处理。

### 备份中断后的核验

healthwatch 调度的任务包含等待锁、快照采集、上传、核验和自动轮转的总时限，见[定时备份的运行期限](monitoring.md#定时备份的运行期限)。中断后先检查进程和存储状态，等待同类任务退出。检查本机时间戳目录中的 `snapshot.json`、`SHA256SUMS` 和[恢复预检](#恢复步骤)，勿将 `.incomplete-*` 暂存当作已完成的快照。保留最近一次可验证的恢复点。确认没有进程使用暂存后再按现场需求处理残余文件。

异地传输中断时先运行 `python3 scripts/backup_remote.py status`。若上传尚未提交清单，应仍可使用先前的完整链。若清单已经写入但上传程序没有收到确认，缓存可能停在旧点。实时核验会检查可信发布记录和远端密文，确认有效后才更新水位。按恢复点 ID 做隔离恢复，核对结果后再处理未提交对象或重试轮转。禁止直接删除远端的加密对象、清单、绑定标记或本机发布记录。

### 发布记录副本和整盘恢复水位

将 `FERTILE_BACKUP_JOURNAL_COPY` 设为独立可信存储上的绝对目录。选择与部署盘和备份输入不同的文件系统，并确认整机或持久盘丢失后仍可独立取回记录。同一物理盘上的另一分区也会随整盘故障丢失。目录应位于运行根、工作树和所有备份输入目录之外，并与备份 Drive 目录分开保管。

通过保密且能验证来源与完整性的渠道，把本机 `run/backup-remote-points/` 的目录内容完整复制到该位置，保留子目录层级。由运行账户持有，目录权限为 `0700`，记录文件为 `0600` 或 `0400`。每次复制后运行 `python3 scripts/backup_remote.py status`。工具从最新点向前查找，要求点和全部父链属于当前实例且副本记录匹配本机记录，并验证该链的远端密文。应按整盘丢失恢复目标安排复制和复核频率。

`last_disaster_recoverable_at` 和 `last_disaster_recoverable_point` 报告已验证可用独立副本恢复的最新 UTC 时间和点 ID。`disaster_age_seconds` 报告点龄，`disaster_verified_at` 记录最近的有效远端核验时间。仅上传新备份不会推进这项水位。副本缺失或无法验证整条链时，缺值为 `null`，`disaster_alert` 为真。点龄超过 3600 秒、点时间在未来或远端观测降级时也会告警。`status --cached` 和 healthwatch 的 `backup:disaster_age` 使用上次远端核验结果，复核当前备份配置和对应副本。排查整盘丢失风险时使用这组字段。

### 远端文件与 F3 接口

点 ID 为开始采集的 UTC 时间，格式 `YYYYMMDDTHHMMSS.ffffffZ`。远端的 `age-v1/index/<点散列>.age` 保存加密清单，`age-v1/data/<点散列>/<密文 SHA256>` 保存不可变对象。`age-v1/recipient/<recipient 指纹>/` 是绑定目标的空目录，指纹取域分隔后的原生公钥 SHA256。全量和小时发布都核对该标记。远端密文文件大小及对象数量对 Drive 可见。

新发布的加密清单 `format` 为整数 `3`，必填的 `instance_id` 把本机快照的目标摘要、WAL 模式及指定产品集合、已授权的历史归档来源合并计算为摘要。新版工具仍可恢复 `format=2` 的旧点，旧点只计入已知历史。回退前暂停定时发布和轮转，保留新版恢复工具、公私钥和可信发布记录。新版缓存单独标识，旧版工具读取时会报告缺少已知恢复点。独立发布记录副本和演练凭据的定位方式不变。旧版工具无法按目标区分保留集合，遇到格式 3 的提交时会停止轮转。恢复新版调度前先用新版工具执行 `status`，核对当前目标与完整恢复链。

解密后的清单 `id` 为点 ID，`kind` 为 `full` 或 `hourly`。`parent` 为 `null` 或包含父点 `id` 和清单 `sha256` 的对象。`files` 按文件相对路径映射明文 `sha256` 与 `bytes`，`deleted` 列出删除路径。`payload` 按明文 SHA256 映射密文 `sha256` 与 `bytes`。`snapshot` 保存本机快照元数据，其 `captured_at` 按点 ID 的时间格式记录已采集的 `postgres`、`finance-state`、`catalog`、`config`、`research` 各自完成时刻。小时点继承父点的未变对象，全量的对象都可在本点取得。恢复端核对父链、密文对象、解密后文件和重建的快照。远端清单与本机状态 JSON 为 CLI/文件接口。 [命令索引](../scripts/README.md)

F3 接口使用 `finance-market-wal --data-root <FERTILE_DATA_ROOT>` 的 `products` 与 `manifest`，并消费封段清单 v1 和清单枚举的文件。该接口必须返回获准用于私人 Drive 备份的已封段前缀。活动段、内部 checkpoint、锁和可重建的 market projection 不进入异地包。配置了 F3 的实例需提供 `FERTILE_BACKUP_WAL_BIN`。默认检查 CLI 枚举的全部产品，其中任一产品缺少许可即停止发布。许可混合时，用 `FERTILE_BACKUP_WAL_PRODUCTS` 以逗号分隔列出获准备份的准确 `source/product` 对。所选产品不存在或缺少 `ProductPolicy` 许可时停止发布。

切换 WAL 模式（关闭、自动枚举、指定产品）、变更指定产品集合或调整 `FERTILE_BACKUP_HISTORICAL_SOURCES` 后，先发布新全量，再核实独立副本并重新演练。列表重排和可执行文件迁址不改变覆盖范围。旧范围仍能按点 ID 恢复。

状态检查只读本地配置和必要的元数据。显式选择产品时，检查各产品的 checkpoint 文件属性，并读取不超过 64 KiB 的 `access.json` 核对许可。对尚未授权的已知历史来源，只检查第一层系列目录，每个系列最多读取首个目录项。空系列可以保留，发现非空系列立即告警。缓存不会遍历 WAL 段或历史文件。自动模式的全部产品、每个历史系列以及实际授权，均在采集时完整核验。新增产品或系列后请执行一次备份并核对结果。

生产者活跃时先由其 `seal_for_backup()` 发布封段。备份 CLI 此时读取可见的已封段前缀。写者已停时，可向 `full` 或 `hourly` 传 `--seal-wal` 让 CLI 封段。快照内 `wal/manifests/{source}/{product}.json` 保留 F3 清单，`wal/segments/` 内依清单相对路径保存段文件。`snapshot.wal` 按源、产品记录十进制字符串 `sealed_through`。正式恢复核对这些截点，通过 F3 的 `restore --manifest PATH` 在暂存根激活 WAL。核对业务前在隔离根重放投影。 [F3 WAL 接口](https://github.com/viramoon/finance/pull/47)

### 从远端恢复到指定水位

在独立的运行根准备工具、PG 实例和可信的原 Drive 目录读取配置，为业务恢复选择快照记录的行情源。由 vira 从离线保管处提供一次性 age 私钥文件。把文件放在仅操作账户可访问的临时目录，避开工作树、运行根和所有备份输入，包括外置数据根、`FERTILE_BACKUP_CATALOG` 和 `FERTILE_RESEARCH_ROOT`。其路径和解析后的实际位置均须满足此边界。将临时副本保存为只有一个文件系统链接的 `0600` 普通文件，通过 `--identity` 指定路径。恢复程序直接读取该文件。恢复命令退出后移除临时副本。

正式恢复要求所选点及全部父链的密文清单与可信发布记录匹配，校验通过后才会操作数据库。持有 recipient 公钥的一方可以加密自己的数据，因此仅能解密还不足以验证发布来源。保有发布记录时，可用 `status` 查最新可恢复点的 ID，也可从既有运行记录查历史点 ID。显式指定点 ID 时只读取该点及其父链，独立日全量可在其他清单损坏时恢复。使用 `latest` 时，工具由新到旧验证候选链，较新的清单或对象损坏时回退到仍可验证的点。正式恢复请选择已停止写入的独立空数据根和目标库。

```bash
python3 scripts/backup_remote.py restore "$point" --identity "$identity_file" \
  --target-data-root "$empty_data_root" --target-database "$empty_db"
```

正式恢复成功后会在 `run/backup-remote-restore.json` 写入用于轮转的演练凭据。已安装 release 的快照通过 `snapshot.release` 记录 fertile 与三个子仓提交，可据此选择对应的 F2 策略注册表版本。核对 PG 业务表、outbox 去重键、策略版本、SQLite 作业与幂等键、Parquet 清单、各产品封段截点和已知行情缺口。记录恢复点时刻、独立恢复耗时和业务核对结果。链中断时检查密钥与对象完整性，选择较早的完整链或一个独立全量。保留损坏现场供追查。

更换主机时，从独立副本把原有目录层级复制到新运行根的 `run/backup-remote-points/`。记录文件由新运行账户持有，权限维持 `0600` 或 `0400`，目录权限为 `0700`。使用原来的远端名称、目录、Drive 账户、rclone 后端设置和 recipient，让恢复程序能够识别原有记录。OAuth 令牌可重新获取。复制完成后重新执行 `status`，以新运行根实际验得的点为准。此前确认的整盘恢复点可作为核对依据。

也可用 `--snapshot-to` 向尚不存在的绝对路径解包独立快照。有发布记录时，该命令用记录核对来源，通过后在 JSON 输出中报告 `publication_verified: true`。若当前目标的发布记录目录存在但其中没有可信记录，命令会失败。在未装配发布记录的独立运行根，可按点 ID 或 `latest` 解包用于隔离检查，JSON 输出为 `publication_verified: false`。禁止将未经来源验证的解包文件交给 `scripts/restore.sh` 或 PostgreSQL 导入。发布记录遗失时保留旧远端供检查，并在新专用目录从独立全量重新开始发布。

```bash
python3 scripts/backup_remote.py restore "$point" --identity "$identity_file" --snapshot-to "$snapshot_dir"
```

### 隔离演练

演练使用一次性 `/tmp` 目录作为 rclone `local` 后端，`DRIVE_ACCOUNT` 留空，在临时目录现场生成 age 密钥对。用例覆盖仅用公钥加密、无私钥无法解密、临时私钥恢复、上传失败、断链和容量不足，以及无关清单损坏、等长对象篡改与全量丢失后的水位。检查 local 目录中的可见名称与原始字节，确认快照路径和合成数据没有明文泄露。使用合成或回放数据，沿用 IBKR paper 只读边界。

```bash
export FERTILE_TEST_RCLONE=/absolute/path/to/rclone
export FERTILE_TEST_AGE=/absolute/path/to/age
export FERTILE_TEST_AGE_KEYGEN=/absolute/path/to/age-keygen
python3 -B tests/backup_crypt_test.py
python3 -B tests/backup_remote_test.py
python3 -B tests/backup_wal.py
python3 -B tests/backup_schedule.py
```

将 PostgreSQL 17 的服务端和客户端工具加入 `PATH` 并设 `FERTILE_TEST_POSTGRES=1`，可在 `backup_remote_test.py` 中一并演练独立 Unix socket 上的空库恢复。`FERTILE_BACKUP_TEST_WAL` 可选择指定本地 F3 CLI 的绝对路径，用合成封段验证真实 CLI 的恢复和再读取。`backup_schedule.py` 使用控制端的 PyYAML，模拟时钟和子进程检查日、小时调度及告警。

### 跨版本历史恢复点与热升级留存清理

远端格式升级（见 [安装与升级手册](../deploy/installation.md#已登记实例的操作)）将历史恢复点（`backups/history`、`backups/system`、`fertile-v1-*.bin` 与 `config/age/revisions/*`）以及研究/策略发布登记目录（`registry/releases/*`）与活动数据集独立登记，绝不混入活动目录或批量改写旧密文恢复点。需要从早期版本的加密配置恢复点恢复时，仅对所选单个恢复点在受信本机解锁，并经相邻版本转换函数（`A → B → C`）按需逐步转换，远端其余历史恢复点保持原字节不变。

热升级产生的新旧对象按迁移批次（`batch_id`）绑定。未引用旧暂存或被替代对象的清理，仅在**回滚窗口已结束**且**新版恢复能力已完成验证**后才允许执行；清理绝不删除当前生效清单仍引用的分区或历史恢复点。可用真实 `rclone` 本地后端运行 `python3 -I -B tests/drive_format_migration_test.py -v` 验证前版迁移、加密公钥升级、空机恢复、故障注入与回滚保护。

## 非活动旧 SPY catalog 的单独备份

日常 `scripts/backup.sh` 的行情与队列备份以当前活动 `FERTILE_DATA_ROOT` 为准。本机活动根是 `data-paper`，因此日常快照不包含非活动 catalog 下 `$FERTILE_ROOT/data/catalog/data/bar/SPY.XNAS-1-DAY-LAST-EXTERNAL` 的固定 21:00 UTC 日线及同一 catalog 下的 `data/equity/SPY.XNAS`。

迁移前确认旧 catalog 已无写入方，以下命令将日线和 equity 元数据复制到日常备份轮转之外的新目录，保留 Nautilus catalog 目录结构。可将 `legacy_backup_parent` 改为另一个独立的持久绝对路径。两次复制都成功后才会打印备份 catalog 路径。复制失败时保留原件，排查原因后用新目录重新复制。

```bash
legacy_catalog="${FERTILE_ROOT:?先设置实例的持久根}/data/catalog"
legacy_backup_parent="$HOME/fertile-legacy-spy-backups"
legacy_backup=$(
  mkdir -p -- "$legacy_backup_parent" &&
  copy_dir=$(mktemp -d "$legacy_backup_parent/spy-21utc.XXXXXXXX") &&
  mkdir -p -- "$copy_dir/catalog/data/bar" "$copy_dir/catalog/data/equity" &&
  cp -a -- "$legacy_catalog/data/bar/SPY.XNAS-1-DAY-LAST-EXTERNAL" "$copy_dir/catalog/data/bar/" &&
  cp -a -- "$legacy_catalog/data/equity/SPY.XNAS" "$copy_dir/catalog/data/equity/" &&
  printf '%s\n' "$copy_dir"
) && printf '%s\n' "$legacy_backup/catalog"
```

在 `$legacy_backup` 下记录备份时间、源目录和文件、提供方及原消费方、标的 `SPY.XNAS`、实际首尾日期和条数、固定 21:00 UTC 时间口径、OHLCV 和复权口径。后续迁移将这份副本作为 `--source-catalog`，原件保持只读。

## Parquet 分区复用

本机和异地快照可复用上一个本机常规快照的 Parquet 分区。大小不同时直接复制。大小相同时，在暂存区核对硬链接和本轮来源的 SHA256。内容不一致时先解除暂存链接，再独立复制。跨文件系统或已达硬链接数量上限时也使用独立副本，其他链接错误会中止采集。

生成清单时仅复用本次已核对且文件身份、大小、修改时间及状态变更时间均未改变的摘要。元数据变化会触发内容复核，已匹配分区丢失或内容改变则中止发布。恢复时仍逐文件校验，旧快照无需转换。快照间可能共享文件，勿原地修改已发布的分区。

## 配置

手工操作先加载本实例的 `env.sh`，使用与服务相同的 `config/runtime.env`。备份要求活动数据根已挂载，路径遵循 `FERTILE_DATA_ROOT` 及 `FERTILE_MARKET_SOURCE`。IB 默认为 `data/`，回放默认为 `data/replay/`。PG 默认连接 `$FERTILE_ROOT/run/postgres`，端口来自 `FERTILE_POSTGRES_PORT`。备份库名依序取 `PGDATABASE`、`FERTILE_WEB_DATABASE`、`web`。恢复库名由 `--target-database` 指定。若 web 使用外部 PG，手工备份和恢复需提供对应的 libpq `PGHOST`、`PGPORT` 与角色认证，备份另传 `PGDATABASE`。

supervisord 管理的 web 使用外部 PG 时，运行账户需将自动备份连接参数写入 `$FERTILE_ROOT/secrets/backup-postgres.env`，文件权限为 0600。每行一个 `KEY=VALUE`。必填 `PGHOST`、`PGPORT`、`PGDATABASE`、`PGUSER`。角色需有连接维护库和导出 web 库的权限。TCP 连接需提供 `PGPASSWORD`、绝对路径 `PGPASSFILE` 或客户端 `PGSSLKEY` 之一。支持 `PGSSLMODE`、`PGSSLROOTCERT`、`PGSSLCERT`。凭据不要写进运行配置或备份目录。

控制器为 healthwatch 提供 web 使用的配置文件名与目标摘要。每次自动备份核对正常运行的 `web-database.env` 或回退时的 `web-rollback-database.env` 中的单一目标，与专用备份配置的主机、端口、库名及显式指定的 SSL 模式保持一致。端口依次取 URL 的查询参数、URL 的主机端口、web 密钥文件的 `PGPORT`、服务计划的 `FERTILE_POSTGRES_PORT`。配置缺失、目标不一致或 URL 无法唯一解析时，调度报告失败并停止自动备份。切换目标后，先同步专用配置，再按[重启检查](ruler-runbook.md#重启与外部入口)重新生成服务计划并核对 web 与 healthwatch。手工备份和独立定时器仍由调用方提供 libpq 参数。

可在 `$FERTILE_ROOT/config/backup.conf` 设置以下非机密值。进程环境中的同名变量优先。

| 变量 | 默认值 | 作用 |
| --- | --- | --- |
| `FERTILE_BACKUP_DAYS` | 7 | 最近几个有备份的 UTC 日期各保留当日最新一份，最小 1 |
| `FERTILE_BACKUP_WEEKS` | 4 | 最近几个有备份的 ISO 周各保留当周最新一份，可设 0 |
| `FERTILE_BACKUP_CATALOG` | `$FERTILE_DATA_ROOT/catalog` | 自定义 collector catalog 时指向实际已挂载的绝对路径 |
| `FERTILE_BACKUP_REMOTE` | 空 | 启用异地备份时填已命名的 Drive 目标，例如 `archive:fertile`。 |
| `FERTILE_BACKUP_JOURNAL_COPY` | 空 | 独立可信存储上发布记录副本的绝对目录，用于确认整盘丢失后的可恢复点。 |
| `FERTILE_BACKUP_AGE` | `/usr/bin/age` | age 可执行文件的绝对路径。 |
| `FERTILE_BACKUP_RCLONE` | `/usr/bin/rclone` | rclone v1.76.0 可执行文件的绝对路径。 |
| `FERTILE_BACKUP_WAL_BIN` | 空 | F3 实例填写 `finance-market-wal` 可执行文件的绝对路径。异地备份检测到 F3 数据时需要该配置。 |
| `FERTILE_BACKUP_WAL_PRODUCTS` | 未设置 | 可选，逗号分隔的 `source/product` 精确列表。省略时要求 F3 枚举的所有产品均获准备份。 |
| `FERTILE_BACKUP_HISTORICAL_SOURCES` | 空 | 逗号分隔的异地许可来源，可选 `ibkr-minute`、`binance`、`hyperliquid`、`binance-spot-trades`。 |

本机快照在 `snapshot.json` 中用 `instance_id` 记录来源、数据与 catalog 路径、研究根、数据库端点及库名的摘要。日调度与新鲜度只认当前实例有数据库的常规快照。恢复前的 `before-restore` 快照与不同实例分别轮转。旧快照没有实例摘要，独立保留，升级后首次到期会补一份。未来时间戳不计入完成时间或轮转名额。

本机保留集合取日备份与周备份的并集。按周或按日重复命中的同一快照只占一份。本机 `scripts/backup.sh` 发布和轮转本机快照，远端发布由 `scripts/backup_remote.py` 执行。迁移或更换存储目标时先暂停发布，按[首次启用](#首次启用)准备新的命名目标，再验证新全量和隔离恢复后恢复调度。

部署前可在 `config/backup.conf` 保留以下占位，待账户、权限和离线保管条件确认后再填写 Drive 目标。

```dotenv
FERTILE_BACKUP_REMOTE=
FERTILE_BACKUP_JOURNAL_COPY=
FERTILE_BACKUP_AGE=/usr/bin/age
FERTILE_BACKUP_RCLONE=/usr/bin/rclone
# 启用时将 FERTILE_BACKUP_REMOTE 填为命名目标，例如 archive:fertile。
# 接入 F3 时再设置 FERTILE_BACKUP_WAL_BIN 的绝对路径。
# 混合许可实例为 FERTILE_BACKUP_WAL_PRODUCTS 填写获准的 source/product。
```

## 恢复步骤

以运行服务的非 root 账户操作。使用有建库权限、能读取和改名已有目标库、能还原对象所有者及授权的 PG 管理角色。本机默认 PostgreSQL 管理员通过 Unix socket peer 连接。目标实例应先具备归档引用的所有角色（本机包括 `fertile_web`）、扩展和表空间。预留一份目标现状备份、一套暂存状态文件和一套数据库所需空间。使用受信任的备份，SHA256 用于发现传输和存储损坏。

```bash
source "${FERTILE_ROOT:?先设置实例的持久根}/env.sh"
snapshot="$FERTILE_ROOT/backups/<已选快照时间戳>"
target_data="$FERTILE_ROOT/data-paper-rollback"
target_db=web_rollback
scripts/restore.sh "$snapshot" --dry-run
(cd "$snapshot" && sha256sum --check SHA256SUMS)
```

`--dry-run` 核对所有文件的 SHA256、快照结构、行情来源和 PG 归档格式。仅传快照时可在 PostgreSQL 停止期间运行。同时指定 `--target-data-root` 和 `--target-database` 后，dry-run 还会核对路径和库名是否合法，并检查数据根、各目标目录及目标库是否被占用。检查需要连到 PostgreSQL 的 `postgres` 维护库。目标库不存在时视为空，已存在时须能连接该库并读取其应用 schema、对象定义和大对象元数据。数据库不可达或查询失败时，命令会在标准错误中点名目标库并退出 1。

预检先将快照中的文件名与 `SHA256SUMS` 核对。缺件或多件时直接报告相对路径，文件集合一致后才读取内容。遇到首个摘要不符的文件时，错误信息含 `checksum differs for` 和该文件的相对路径。含封存 WAL 的快照在这次预检中对每个段计算一次 SHA256，同时核对快照清单和 WAL 清单。发现差异时可改选其他恢复点，再次运行 `--dry-run`。

发现占用且未加 `--overwrite` 时，命令在标准错误中输出 `non-empty restore directory` 或 `non-empty target database`，点名目标并退出 1。加 `--overwrite` 后，占用目标会收到 `Warning:`，说明正式恢复会替换、移除或保留哪些内容。其余检查都通过时退出 0。以退出码判断整次检查是否通过，因为 `SHA256 verified` 可能先于占用错误输出。dry-run 只读检查，不创建目录、数据库、锁、恢复日志或临时归档。正式恢复仍需停止写入方，并在未加 `--overwrite` 时重新检查占用。

下例使用 supervisord 停止业务。systemd 实例先由管理员执行 `sudo systemctl stop fertile.target`。

```bash
scripts/fertile down
scripts/postgres.sh start
scripts/restore.sh "$snapshot" --dry-run --target-data-root "$target_data" --target-database "$target_db"
scripts/restore.sh "$snapshot" --target-data-root "$target_data" --target-database "$target_db"
scripts/postgres.sh stop
```

手工单独启动 PG 时，把 `FERTILE_POSTGRES_PORT` 设为现场值。supervisord 实例的发布与运行指针切换见 [Ruler 回滚手册](ruler-runbook.md#从升级前快照回滚并切回新版)。systemd 实例按 [普通服务器部署指南](../deploy/linux-server.md#systemd) 切换发布和启动整栈。

- 写入模式同时要求 `--target-data-root` 和 `--target-database`。数据根为具体的绝对目录，父目录须存在。默认将业务状态、行情 catalog 和研究目录恢复到目标的 `finance-state/`、`catalog/`、`research/`。可通过 `--target-research-root` 显式选择 `$FERTILE_ROOT/data/research` 下已有父目录的路径，用于恢复独立配置的研究目录。快照内的 `config/` 仅供核对。
- 非空数据根、非空研究目标或包含应用对象的目标库需要 `--overwrite`。目标库检查涵盖应用 schema、对象和大对象。覆盖仅替换快照管理的目录和有归档的目标库，数据根其余文件保留。快照缺少数据库归档时，目标库原样保留。快照尚无 `research` 项时，所选研究目录保留。
- 库名一致时使用 `pg_restore --create`，保留归档中的数据库级元数据。库名不同时，先用 `template0` 创建指定库，再用 `pg_restore --dbname <目标库>` 导入 custom 归档。省略 `--create` 后，原库名仅用于核对归档与清单，PG 继续恢复对象所有者和对象级 ACL。数据库级所有者、ACL、注释、locale、表空间和 `ALTER ROLE ... IN DATABASE` 等设置采用新库的默认值或由 DBA 单独配置。对于受管 web 库，控制器启动时会为 `fertile_web` 补上连接权限和 SQLx 搜索路径。
- 写入前取得 `run/control.lock`，为目标现状生成一份 `Before-restore snapshot`。旧目标库在恢复期间改为临时名称。`run/restore-journal.json` 保存进度。断电或 `SIGKILL` 后，在同一 PG 实例恢复可用、业务保持停止的情况下，带同一组显式目标重试同一条命令。工具先回滚未提交的切换或完成已提交的清理，再校验快照。等待操作成功再启动业务。

### 恢复期间的写入进程

切换目录前，停止服务及独立启动的采集、投影、历史导入、回测与执行进程，直至恢复结束。正式恢复和中断恢复都在控制锁下检查数据库连接，并持有目标目录已有的写入锁，覆盖采集、行情 WAL、投影、历史发布与节流、回测工作进程和存活子任务租约、决策目录的执行账本。历史发布采用共享锁，允许恢复前快照读取同一序列。日常备份仍支持并发写入。

回测队列发布结果前会把 `finance-state/backtests/lease-<id>.lock` 改名为 `publishing-<id>.lock`。两者指向同一执行锁。即使提交失败、租约过期或父进程退出，子进程仍可能持有文件描述符。恢复工具必须同时检查两种名称和 `worker.lock`。遇到 `stop active finance writers before restore`，保持停机，核对存活子进程和队列恢复结果，等锁释放后再试，禁止手删锁。两种锁及工作进程锁均不进入本地和异地快照。队列数据库使用 SQLite 一致副本。

首次启用这个工作进程须按[整包切换](../deploy/installation.md)核对配套恢复工具。降级前继续使用新工具停写、对账并排空工作进程及子任务。旧工具不能识别发布中的锁，不可抢先接管恢复。回归命令为 `python3 -B tests/backup_restore.py RestoreWriterGuards`。

锁冲突或无法完整枚举时，先处理相关进程和目录访问问题，再用原目标重试，保留恢复日志。检查不会创建缺失的业务目录或锁文件。独立命令不得在恢复中途启动新序列或写入新目标。大目录恢复需要为已有锁各保留一个文件描述符。

## 验证

CI 用私有 Unix socket 和一次性 PostgreSQL 17 数据目录运行以下演练。测试依赖 Python 3.11+、PyArrow 26.0.1 和 PostgreSQL 服务端工具。备份与恢复脚本本身只依赖 Python 标准库和 PG 客户端。

```bash
export PATH="$(pg_config --bindir):$PATH"
python3 tests/backup_restore.py
```

演练包含精确 PG 金额、中文记录、序列、ACL、SQLite WAL、定点 Parquet、硬链接、秘密排除、删库恢复和 SIGKILL 中断重试。独立目标演练检查 dry-run 对空库和非空库的处理、空库恢复、改名恢复、原库与原目录的隔离，以及覆盖失败后的回滚。缺 PG 服务端工具时，离线校验、目录占用和轮转用例照常执行。只有真实 Parquet 演练依赖 PyArrow。

研究日线使用运行配置 FERTILE_RESEARCH_ROOT 指向的持久 catalog。快照包含已发布的 Parquet、每标的 `dataset.json`，排除导入暂存目录。验证恢复时同时核对来源 SHA、拆股审核记录、区间、作业队列与回测摘要。恢复早于研究功能的旧快照会保留当前研究目录。需要切换数据批次时先停止接单并让作业结束，再由 Ruler 执行快照和配置切换。

## 已停用来源的历史备份

新建本地与远端快照都排除已停用的 Yahoo 历史分区、扫描状态和对应研究快照。先从 `FERTILE_BACKUP_HISTORICAL_SOURCES` 移除旧条目。旧原件和已有快照仍按原始许可单独保全，按原保留周期轮转前确认是否需要单独留存。

旧快照仍校验全树摘要、来源配对及代际指针。先用 `scripts/restore.sh "$snapshot" --dry-run` 只验包。需要复核时另选空的隔离目录、未使用的数据库名和独立运行环境，再按本手册执行显式目标恢复。禁止指定活动目录、活动数据库或单独映射研究根。旧行情只保留归档指针与证据，不重建可用的 current 链接。严禁将隔离根接入工作进程。含停用数据的已有目录受保护，覆盖模式也不能替换。

研究节点只读取已核准的离线快照。宏观归档的修订和隔离标记由 `macro_dataset` 转换，精简包需同时保留它与 `research_drive_snapshot`。验收时从暂存目录实际调用 `extract_macro_archive_records`，仅导入快照模块不会触发延迟加载。保持旧行情读取器、下载命令、官方来源采集和付费补数入口关闭。遇到缺失模块时重新构建、验签并安装整包，禁止从旧备份单独拷贝脚本或将隔离区接回工作进程。

如需回滚，停用新任务并恢复先前审核过的脚本与配置，维持停用来源关闭。独立迁移须另行核验许可、场所、公司行动和时间证据，再生成新快照。生产启用依赖 Finance 对应 PR 合入后的发布版本，本变更不切换指针。

轮转后按保留的完整链刷新本机覆盖记录，淘汰的小时点不再触发重复全量。升级快照支持内置数据目录和 replay 目录下的历史代次指针，校验系列、来源和目录清单，并把相对链接目标纳入校验。
