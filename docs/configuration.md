# 配置与密钥

应用按 config/base.yaml、config/<profile>.yaml、显式环境变量顺序加载，后者覆盖前者。部署 profile 为 cloudbox 或 stable。Nautilus 的回测 / 沙盒 / Live 和 IBKR 的 paper / live 账户模式各有独立配置。frontend 只访问同源 web API。

## 生产游客看板

生产机标记有效时，守护程序只向 Web 进程注入 `WEB_GUEST_BOARD_DIR`，固定指向本机 `secrets/guest-board`。启动时创建 0700 私有目录，按机器用户、标记和路径逐项复核。目录被替换、权限过宽或启动计划过期会阻止启动。该设置独立于行情雷达、期权采集和账户同步，不接受共享数据库环境文件、服务清单或用户指定的替代路径。不可把此目录复制到另一台机器或作为公开静态资源。

在配套 Web 与前端版本均已锁定后，检查生产首页和深链响应均含 `fertile-guest-board` 标记。公网反向代理不要缓存业务内容，不向外转发 `/healthz/`。旧版 Web 不识别此变量，须在入口开放前核验匿名权限和实际版本。安装、回滚或切换 Web 版本后重新执行以下验收。

1. 退出后直接访问系统、回测详情、行情与回放入口，只应看到游客收益、通用未来事件、公开博客和管理登录。匿名读取旧系统、回测、账户和行情接口应被拒绝，含流或下载。首次启用时没有任何账户或策略入选。
2. 登录管理页，从会话菜单进入「管理游客公开范围」。以合成账户逐个选择，必要时单独批准正在运行的策略，核实原币种、含仓估值、扣除出入金的日盈亏及零值和缺口。只公布整组完全平仓交易的开平日及收益率。KOL 仅录入获许可的公开纯文本，严禁粘贴私有资料或行情。
3. 取消选择后用新窗口核实公开响应。授权保存在该目录的 `guest-publication.json`，不含真实账户凭据。若更换账户别名所指的实体或策略，先撤销公开再重新选择。退出或会话失效后核实私有状态已清除。

## 持久运行配置

在运行根 `config/runtime.env` 中配置每行一个非敏感 `KEY=VALUE`。控制器按允许的变量列表加载。supervisord 模式下，显式传给控制命令的同名变量优先。systemd 服务各自从文件加载运行参数。长期配置保存在文件中，启动、恢复、巡检使用相同的设置。

| 参数 | 生效位置 |
| --- | --- |
| FERTILE_ROOT、FERTILE_BOX_HOME | 先取已导出的 `FERTILE_ROOT`，其次取 `$FERTILE_BOX_HOME/fertile`。两者均未设置时，若已导出 `FERTILE_PROFILE=stable` 则取 `/var/lib/fertile`，否则取 `/home/box/fertile`。bootstrap 生成的 `env.sh` 保存实际路径。选择持久根发生在读取 `runtime.env` 之前。 |
| FERTILE_MARKET_SOURCE | 默认 ib。测试使用 replay，独立存入 data/replay。生产源与回放源切换需核对 catalog 与队列目录。 |
| FERTILE_PROFILE、FERTILE_DATA_ROOT | 选择服务配置和持久数据目录。默认 profile 为 `cloudbox`。普通服务器在运行文件中设置 `FERTILE_PROFILE=stable`。显式数据挂载必须存在。 |
| FINANCE_API_PORT、FINANCE_COLLECTOR_PORT、WEB_PORT | 默认在 `127.0.0.1` 监听 8081、8082、8090。8080 保留给现有网站。 |
| FERTILE_POSTGRES_PORT | 受管 PostgreSQL 的 Unix socket 端口编号，默认 5432。 |
| FERTILE_RESEARCH_ROOT | 默认为当前 FERTILE_ROOT 下的 data/research，API、worker、备份共用。可显式设置为该目录本身或其具体子目录，恢复到独立数据根时也可设为 `$FERTILE_DATA_ROOT/research`。使用具体的绝对路径。 |
| FERTILE_WEB_DATABASE | 受管本机 web 的数据库名称，默认 `web`。可通过控制器命令环境临时选择已恢复的库。使用普通 PostgreSQL 库名，开头为字母或下划线，随后可含字母、数字或下划线，最多 63 字符。 |
| FINANCE_COLLECTOR_CONFIG | 指向当前行情源的配置。运行绑定时用发布目录外的私有文件绝对路径，按[分钟试跑](../ops/paper-trial.md)核对目标与参考。 |
| IB_GATEWAY_ADDRESS | 本机 Gateway 地址 `host:port`。默认 paper 为 `127.0.0.1:4002`，live 为 `127.0.0.1:4001`。端口须与所属账户模式匹配。`localhost` 按 `127.0.0.1` 处理，受管 Gateway 只监听 IPv4 回环。 |
| IB_GATEWAY_AUTO_RESTART_TIME | IBC 每日自动重启时间，24 小时制 `HH:MM`，时区为 UTC，默认 `23:45`。live 每周日 01:00 `America/New_York` 的 IB Key 验证按交易方时区执行。 |
| FERTILE_ENABLE_MARKET_RADAR | 默认 0。设为 1 时为 finance-api 配置[市场雷达](#市场雷达)，增加私有目录与启动前检查。 |
| FERTILE_ENABLE_OPTION_HISTORY | 默认 0。启用 [ThetaData 补录与逐笔对账](../ops/option-history.md) 时设为 1，要求雷达开启且行情源为 ib，使用独立的 `secrets/option-history.json`。 |
| FERTILE_ENABLE_STRATEGY_SYNC | 默认自动拉取[私有策略版本](#私有分钟策略同步)。省略时按专用配置启动，`0` 停用，`1` 要求配置到位。 |
| FERTILE_ENABLE_STRATEGY_PUBLISH | 默认 0。仅在唯一发布机将本项和 `FERTILE_ENABLE_STRATEGY_SYNC` 都显式设为 `1`。独立于行情备份和诊断。 |
| FERTILE_ENABLE_FINANCE_PROJECTOR、FERTILE_ENABLE_WEB_NOTIFIER | 值为 `1` 时启用对应进程。projector 需要 F3 模块和 WAL 命令，notifier 需要 W3 制品、已迁移的数据库及专用环境文件。默认关闭。[进程条件与交接](../deploy/hot-upgrade.md#宿主与持久目录) |
| FERTILE_ENABLE_RESEARCH_DISPATCHER | 默认 0。设为 `1` 时启用硬隔离无特权进程 `finance-research-dispatcher`（`Nice=10`、`IOSchedulingClass=best-effort`），读取 `secrets/research-dispatcher.json` 与 `secrets/research-dispatcher-rclone.conf`，读取准入标识、必要主机配置与 `tools/colab`，本机持久写入限于 `data/research-dispatcher` 和 `run/research-dispatcher`，无法访问券商密钥与交易数据。 |
| FERTILE_HEALTH_CONFIG | 站点巡检覆盖文件的路径。可在未来生产服务器的文件里显式填写 `public_origin`。 |
| FERTILE_PUBLIC_ORIGIN | 运维显式启用公网巡检的 HTTPS origin，如 `https://<your-origin>`。非空环境变量优先于覆盖文件。 |
| FERTILE_BACKUP_HISTORICAL_SOURCES | 新增历史 K 线、逐笔日归档在私人 Drive 上的许可来源列表，默认空。仅在全部序列获准后配置。 [备份配置](../ops/backup.md#配置) |
| FERTILE_BACKUP_DAYS、FERTILE_BACKUP_WEEKS | 本机与异地备份的日、周保留点数。可写入 `config/backup.conf`。 [备份配置](../ops/backup.md#配置) |
| FERTILE_BACKUP_REMOTE、FERTILE_BACKUP_AGE、FERTILE_BACKUP_RCLONE、FERTILE_BACKUP_WAL_BIN | 在 `config/backup.conf` 配置命名 Drive 目标及 age、rclone 和 F3 CLI 的绝对路径。远端默认关闭。 [异地备份](../ops/backup.md#私人-google-drive-加密备份) |
| FERTILE_BACKUP_JOURNAL_COPY | 可选，在 `config/backup.conf` 配置独立可信存储上发布记录副本的绝对目录。留空时整盘丢失恢复水位未验证。 [发布记录副本和整盘恢复水位](../ops/backup.md#发布记录副本和整盘恢复水位) |
| FERTILE_BACKUP_WAL_PRODUCTS | 在 `config/backup.conf` 配置 F3 许可混合时的产品范围，以逗号分隔准确的 `source/product` 对。 [F3 配置](../ops/backup.md#远端文件与-f3-接口) |

控制器为 web 注入同一 release 的 WEB_STATIC_ROOT、finance HTTP 地址和 PostgreSQL socket。本机 web 使用独立的 fertile_web PostgreSQL 登录角色，通过 Unix socket peer 映射认证。运行时角色仅在其私有迁移 schema、app 和 blog 内具有相应权限，首次 SQLx 迁移的数据库 CREATE 权限由控制器临时授予并收回。管理员备份继续使用原 peer 身份。正常运行的外部 `DATABASE_URL` 放在 `secrets/web-database.env`，`FERTILE_WEB_DATABASE` 使用默认值。单进程热升级由控制器持久化服务制品指针和事务，格式与恢复步骤见[热升级与本机接口](../deploy/hot-upgrade.md)。实例日常操作见 [普通服务器部署指南](../deploy/linux-server.md) 与 [Ruler 手册](../ops/ruler-runbook.md)。

外部 PostgreSQL 的 supervisord 迁移回退由手册示例临时传入 `FERTILE_ROLLBACK_EXTERNAL_DB=1`，并用 `FERTILE_WEB_DATABASE` 声明恢复库名。控制器从专用 `secrets/web-rollback-database.env` 验证 `DATABASE_URL`，服务进程启动时再次核对。回退模式随持久记录恢复。[回退和重启步骤](../ops/ruler-runbook.md#从升级前快照回滚并切回新版)

重复准备受管库时复用带部署标记且符合权限约束的 `fertile_web` 角色，并保留角色 OID。遇到标记缺失或不符、角色属性不符合要求，或存在角色成员关系时，准备步骤会拒绝继续并保留原角色。集成演练分别检查旧库接管、受管身份复用和非受管角色拒绝。

本机只做本地压力测试和部署复验。保持 `FERTILE_PUBLIC_ORIGIN` 未设置，巡检覆盖文件中的 `public_origin` 省略或设为 `null`。公网采样记录为跳过，部署冒烟使用 `tests/e2e-smoke.sh local --paper-only`。未来的生产服务器由运维配置自己的 HTTPS origin。公网冒烟还需在 `tests/e2e-smoke.sh public` 后显式传入该 origin。[巡检与告警](../ops/monitoring.md)

## 私有分钟策略同步

管理员在 `/strategies?library=paper` 导入策略，也可用同一发布的 `finance-strategy register-paper` 在本机登记。两者都由 finance 编译为同一种规范 JSON。登记成功仅表示本地已保存。Web 和 CLI 的新增内容都应在指定发布机登记。

- 在私人 Google Drive 上使用独立、未共享的策略目录。每份文件以完整 SHA-256 加 `.json` 命名。目录里不放授权、行情、账户、凭据、日志或其他内容。文档在 Drive 中可读，保密性依赖账号和文件夹权限。使用前检查所有者和共享范围。
- 同步进程需要 `rclone` 和当前用户持有的 `$FERTILE_ROOT/secrets/paper-strategies.conf`（普通文件，0600，禁止硬链接和符号链接）。用 `rclone config --config "$FERTILE_ROOT/secrets/paper-strategies.conf"` 授权该账号，只保留 `[strategies]`，`type = drive`，`root_folder_id` 为私有文件夹 ID，并包含单行 `token`。可选字段为 `scope`、`client_id` 和 `client_secret`。键名小写、等号分隔、行首无缩进。确保既能读到已有文件，又能在发布端新增文件。其他应用创建的对象可能在受限授权下不可见，首次只拉取并人工核对清单。
- 部署机使用自己的 rclone OAuth 授权。策略服务不读取服务账号私钥，也不需要日志或备份的 age 解密私钥。请勿把令牌放进环境变量、命令行、仓库或排障记录。离线演练用临时目录验证传输和恢复，正式授权须在部署机上核对。
- 声明同步服务的发行包必须包含可执行的 `finance-strategy` 和 `finance/scripts/finance-strategies` 以及分钟策略、同步模块。v2 还要一起打包 `minute_inputs.py` 和 `market_seats.py`。构建和复核发行包时会检查这些文件。同步用的 `rclone` 由宿主提供。
- 在支持自动拉取的版本上，supervisord 和 systemd 启动时都会检查独立配置。升级前如已放置配置文件却希望保持离线，先在 `config/runtime.env` 显式设 `FERTILE_ENABLE_STRATEGY_SYNC=0`，并保持发布关闭。仅用手工挂载目录同步的实例也应这样设置。
- `finance-strategy-sync` 每 300 秒核对。只拉取时不会上传本机新版本。发布端先验证云盘对象和版本绑定，再补传本机独有对象并读回。两端都不主动删除、覆盖或选择新版。发布机可能补回从云端移除的对象。故障时先停止发布，核查目录、权限和版本冲突。失败轮次不更新回执。重试从 30 秒退避至最多 600 秒。
- 私有缓存为 `$FERTILE_DATA_ROOT/private-strategies`（0700）。更换云盘目录时，先核对旧目录和所有未发布版本，再从空的独立缓存只读恢复。历史回执不能证明实时连通。未获回执的版本不能固定试跑，已固定的版本不依赖盘中网络同步。
- 隔离恢复时两个开关都设为 0。控制器识别 `migration-rollback.sha`、保留的回退数据根和库名，包括外部 PostgreSQL 连接中的回退库。识别到隔离目标时自动拉取暂停，显式启用会被拒绝。回退到仅支持手动开启的版本时，若需继续只读同步，须先显式启用拉取。在回退到缺少同步服务的旧制品前，停止同步并用新版控制器将两个开关显式设为 0。只切换指针时也会校验已配置实例的目标制品。旧控制器可能拒绝新键，即使值为 0。为其使用移除这两个键的独立配置，保留原实例配置。详见[隔离回退与重启](../ops/ruler-runbook.md#从升级前快照回滚并切回新版)。

外部数据库连接不明确时，手工改写策略库、手工拉取和后台同步均停用。排查 `invalid_database_configuration` 时，核对 Web 连接文件的所有者和 0600 权限，检查 PostgreSQL URI 的转义、端口（1–65535）、`hostaddr`、TLS 模式及语句缓存大小。每项类型化参数都要有效，即使后面有覆盖值。锁定的 SQLx 不接受带作用域标识的 IPv6 地址，例如 `[fe80::1%25eth0]`。改用可直接访问的普通 IPv6 地址、主机名或正确编码的 Unix 套接字。省略库名时服务默认使用 `PGDATABASE=web`。请勿填写空白、重复的 `dbname` 或 `user`，也不要让 URI 路径与查询库名冲突。空库名会让 PostgreSQL 按用户名选库。此检查只决定同步权限，不更改 Web 的启动配置。修正后重新生成计划并重启受影响的服务。

查看 `scripts/fertile status --json` 中 `finance-strategy-sync` 的 `strategy_mode` 和 `state`。两个开关只能省略或填写 `0`、`1`。表中“省略”表示整行不写。

| 同步开关 | 发布开关 | 模式与行为 |
| --- | --- | --- |
| 省略 | 省略或 0 | `auto_pull`。有专用配置就只读拉取。首次未配置且无本地绑定时，进程状态为 `disabled`，巡检跳过。已有绑定却丢失配置时报告 `needs_credentials`。 |
| 1 | 省略或 0 | `pull`。只读拉取，即使首次启动也会报告缺少授权。 |
| 1 | 1 | `publish`。只在唯一发布机启用。Web 和 CLI 都在这台机器登记新版本，后台同步后以云端回读为准。 |
| 0 | 省略或 0 | `disabled`。安装器显式采用此项。后台停用，运行配置未变化的非隔离主机可在[主机页](../ops/host-setup.md)单独配置并只读拉取。 |

仅设置发布开关为 1 会报错。省略同步开关时，已配置同步的隔离实例显示 `isolated`，仅支持手动启用的旧制品由新版控制器显示 `legacy`，两种情况均不自动启动。使用新版控制器接管旧制品时，先停止原同步进程，再执行 `scripts/fertile ensure`。supervisord 会在重建计划时更新启动检查，保留所选制品的同步程序和运行时。

首次补齐配置或工具后，supervisord 执行 `scripts/fertile ensure` 重建计划，systemd 重启 `fertile-finance-strategy-sync.service`。若进程已在运行，临时断网或令牌失效后会自行重试。启用发布前及每次变更 OAuth 权限后，先用只读模式核对文件数和获批版本的完整摘要。成功返回的空清单也会更新回执，详见[远端清单变化](../ops/accounts-diagnostics.md#同步与固定版本的日志)。变更模式、数据根、数据库或发布机前先停止原进程，确认已停。修改配置不会中止正在进行的发布。数据根改变后还需重新安装 systemd 单元。出现 `CONFIG_DRIFT` 时先核对运行模式、启动时的环境覆盖和挂载点，再核对上传计数与核验时间。

v1 的固定文档与 v2 的角色模板都按同一套规范字节和摘要同步。若旧版同步器看到未知版本，将拒绝整个批次。先升级所有读取、上传、校验和执行端，或用全新私有目录和独立空缓存试迁移。回退前恢复原版专用目录和原缓存，另按[诊断版本切换](../ops/accounts-diagnostics.md#诊断版本切换)保全日志并复核读取能力。不要把新旧目录绑定到同一个缓存。目录只存由编译器登记的版本对象。研究数据、快照、运行绑定草稿与授权分目录，执行批准和账本留在本机。详见[按版本固定计划](../ops/paper-trial.md#固定计划)。

授权配置文件、同步目标和回执只供相应的进程使用。不要与 `FERTILE_BACKUP_REMOTE`、`FERTILE_LOG_REMOTE` 复用目录或配置。参阅[试跑固定步骤](../ops/paper-trial.md#固定计划)和[试跑排障](../ops/accounts-diagnostics.md#分钟策略排障)。

## 只读账户与诊断

`FERTILE_ENABLE_ACCOUNTS=1` 启用独立采集进程和管理员接口。只读输入放在 `secrets/accounts.json`。IBKR 需设置 `FINANCE_ACCOUNTS_PYTHON` 和单一允许账号。`FERTILE_RUN_MODE` 支持 normal、observation、debug。`FERTILE_LOG_REMOTE` 非空时独立归档结构化诊断。前两项默认关闭或 normal，日志远端默认空。私有配置和恢复见[只读账户与诊断归档](../ops/accounts-diagnostics.md)。

## IBKR 账户模式

运行账户在 `$FERTILE_ROOT/secrets/ibkr.env` 填写以下设置。新文件存在时优先使用。纸面实例仍可用旧版 `secrets/ibkr-paper.env`，其中仅填写两项登录凭据。使用 `FERTILE_MARKET_SOURCE=ib` 的旧单通道配置每个实例只使用一个账户模式。准备 live 专用第二用户名、开通权限及回退步骤见 [Gateway 运维](../ops/ibgateway.md)。

[双通道与停单](../ops/host-setup.md#双通道与执行账本的许可核对)和旧单通道受管网关互斥。Paper 和 Live 分别登录。先核对只读网关、实体别名、绑定摘要和交易合约，再按实体重验管理员身份并授权。回放只演练许可。配置保存、策略同步与观察均不发单。执行开关、预检、持仓、余额、报价和限额仍分别核对。过期、断连或重启后必须重新检查。

配套 Finance 支持账户模式后，在同一受管实例配置 `FERTILE_ENABLE_ACCOUNTS=1`、非回放数据根及[私有实验室](../ops/host-setup.md#私有策略实验室)的两项路径。重建服务计划，重新生成使用这些挂载的 systemd 单元。启用账户服务后，仅 Finance API 和主机配置服务声明 `$FERTILE_DATA_ROOT/private-subaccounts` 读写卷。主机随原有子账本启动按绑定监听的进程。没有实验室设置或发布缺少模块时不会启动该进程。交易标准、用途许可和配置回退见[执行进程说明](../ops/host-setup.md#运行和检查执行进程)。

`stop-new-orders` 可选择全局、实体或子账户。主机与 Finance 通过 `private-subaccounts/subaccounts.sqlite3` 的同一持久围栏同步，在资金预留后、送单前再次复核。停单不撤在途单、不平仓，需在 `/portfolio` 和 `/portfolio/risk` 核对剩余风险。Paper 与 Live 的账户范围、凭据和许可分别验证。

| 设置 | 取值 |
| --- | --- |
| `IB_ACCOUNT_MODE` | `paper`（默认）或 `live`，其它取值拒绝启动。 |
| `IB_ALLOWED_ACCOUNT` | 单个允许查询的账户。live 必填，格式 `^U[0-9]+$`。paper 可选，填写时必须以 `DU` 开头。 |
| `IBKR_USERNAME`、`IBKR_PASSWORD` | IBC 登录凭据。live 使用取得只读权限和独立行情订阅的专用第二用户名。 |

`IB_GATEWAY_ADDRESS` 和 `IB_GATEWAY_AUTO_RESTART_TIME` 为非机密运行配置。账户模式和白名单由服务从私有文件读取，通过探针校验。用户名和密码只用于本机 Gateway 登录。常见错误码和 `waiting_for_2fa` 的恢复步骤见 [故障与演练](../ops/ibgateway.md#故障与演练)。

### 独立 Paper 下单验收

受管 Gateway 保持只读。需要验证委托时，按[首月试跑与验收](../ops/paper-trial.md)使用隔离的本机 Paper Gateway，在执行进程专用环境设置 `IB_PAPER_GATEWAY_ADDRESS`、单一模拟账户及独立 client ID。禁止把可写会话并入通用服务配置。通过 `FERTILE_HEALTH_CONFIG` 指定的巡检 YAML 显式设置 `paper_trial: true` 才会增加 Paper 巡检项，默认关闭。启用巡检本身不会启动策略或发送委托。

## finance 独立程序参数

以下变量属于 finance 进程环境。控制器为受管进程选择本次发布的配置目录和 Python 环境，并为受管 worker 将 `FINANCE_STRATEGY_BIN` 设为所选发布的 `bin/finance-strategy`。独立 launcher 的参数由其进程配置提供。

| 程序 | 配置与默认行为 |
| --- | --- |
| F4 `finance-binance` | `FERTILE_PROFILE` 选择 `cloudbox` 或 `stable`。`FINANCE_CONFIG_DIR` 与 `FINANCE_BINANCE_CONFIG` 选择配置，默认 `config/binance/<profile>.yaml`。两种自带配置均为 `enabled: false`，缺失配置也关闭。`FINANCE_PYTHON` 和 `PYTHONPATH` 指定 Nautilus 传输运行环境，`FERTILE_DATA_ROOT` 指定 F3 数据根。总仓独立服务模板默认关闭。 |
| F5 `finance-hyperliquid` | 受管服务名为 `finance-collector-hyperliquid`，默认关闭。以发布内 `finance/config/collector/hyperliquid.yaml` 为示例，在 `$FERTILE_ROOT/config/hyperliquid.yaml` 填写审核后的标的和产品用途权限，并在 `config/runtime.env` 设置 `FERTILE_ENABLE_FINANCE_HYPERLIQUID=1`。服务使用所选发布的 Python 环境和当前实例的数据根。 |
| F9b 行情线调度 | 由 Rust 调用方显式启动的 paper 只读库，默认常驻股票／热点期权／轮换期权／预留为 9／16／45／30。需要可用的专用行情 client ID。配置由调用方传入，受管 collector 入口保持原有 `ib`／`replay` 配置。 |
| F12 历史期权 | 调用方提供已确认的未到期候选合约、只读 `PaperMarket` 会话和数据根，probe client ID 和节流状态沿用历史任务。Databento 默认关闭，调用方提供 `EstimateConfig` 可离线估算。本仓为 F12 增加的独立常驻进程及环境开关数量为零。 |
| F13 `finance-backtest-worker` | 原 launcher 读取所选发布的 `FINANCE_BUILD_ROOT`，与 API 使用同一 `FERTILE_DATA_ROOT` 的 SQLite 队列。`FINANCE_WORKER_LEASE_SECONDS` 默认 15 秒，`FINANCE_WORKER_CONCURRENCY` 默认 1，`FINANCE_JOB_TIMEOUT_SECONDS` 默认 600，`FINANCE_JOB_MEMORY_MB` 默认 8192。配置作业通过 `FINANCE_STRATEGY_BIN` 指向同一 finance 制品。替代 worker 模板默认关闭。 |
| F13 `finance-decision` | 总仓模板默认关闭。独立 launcher 默认 `python3`，`FINANCE_PYTHON` 可指定构建的 Python 解释器。要求 `FERTILE_DATA_ROOT`、`--plan` 和 `--replay`，可用 `--follow` 跟随追加文件。配置策略使用同构建的 `FINANCE_STRATEGY_BIN` 或从 `PATH` 查找。结果写入实例的 `finance-state/decisions/decisions.sqlite3`。 |

独立 `finance-api` 也读取 `FINANCE_BINANCE_CONFIG`，默认读取发布内 `config/binance/<profile>.yaml`。该读取仅报告配置状态。IBKR 期权和场所深度由获授权的 paper 只读行情所有者接入，沿用既有数据根和端口。[Binance 公共行情](https://github.com/viramoon/finance/blob/fb884f78814c2d2362ca8d9031cf48f31c73e371/docs/integrations/binance.md) · [期权流](https://github.com/viramoon/finance/blob/fb884f78814c2d2362ca8d9031cf48f31c73e371/docs/option-flow.md) · [回测作业](https://github.com/viramoon/finance/blob/fb884f78814c2d2362ca8d9031cf48f31c73e371/docs/backtest-jobs.md#worker-运行与恢复) · [实时决策](https://github.com/viramoon/finance/blob/fb884f78814c2d2362ca8d9031cf48f31c73e371/docs/decision-process.md)

Hyperliquid 使用独立的公共行情连接。`FERTILE_MARKET_SOURCE` 继续为核心采集器选择 IB 或 replay。启用前按产品授权设置落盘、非展示计算和异地备份权限。示例配置只允许进程内展示。启用落盘后，使用发布内 `finance-market-wal` 的 `watermarks` 和 `quality` 检查 `hyperliquid/perp-public`。 [Hyperliquid 运行手册](https://github.com/viramoon/finance/blob/fb884f78814c2d2362ca8d9031cf48f31c73e371/RUNBOOK.md#hyperliquid-公共行情)

## web 管理会话与集成凭据

以下变量可选，写在 `config/runtime.env`，由 supervisord 和 systemd 的控制器传给 web。未启用时省略对应行。修改后，supervisord 按 [Ruler 重启检查](../ops/ruler-runbook.md#重启与外部入口) 重新读取配置并替换配置有变的进程。systemd 重启安装配置所选实例的 `fertile-web.service`。

| 参数 | 用途和默认行为 |
| --- | --- |
| `WEB_PUBLIC_ORIGIN` | HTTPS 入口填写与浏览器 `Origin` 完全一致的值，省略默认端口、路径和尾部斜杠。未设置时，浏览器管理会话限同源 `http://127.0.0.1:<port>` 或 `http://localhost:<port>`，须精确匹配请求的 `Host`。此设置独立于 `FERTILE_PUBLIC_ORIGIN` 公网巡检。 |
| `WEB_ADMIN_SESSION_TTL_SECONDS` | 会话期限，默认 900 秒，允许 1 至 900 秒。重启 web 后已有会话需要重新登录。 |
| `WEB_CREDENTIAL_DIR` | 与公钥路径成对设置。填写 web 运行账户所有的 0700 持久绝对目录，例如 `$FERTILE_ROOT/secrets/web-credentials`。目录须避开版本、静态资源及整栈备份采集路径。两项均省略时，集成凭据录入返回 503。 |
| `WEB_CREDENTIAL_RECIPIENT_PUBLIC_KEY_FILE` | 与密文目录成对设置。填写 web 可读的 RSA 公钥 PEM 绝对路径。公钥由 web 运行账户或 root 所有，组和其他用户不可写。私钥由获授权的接收方保管。 |
| `WEB_RESEARCH_LIBRARY_FILE` | 可选的研究资料库 JSON 绝对路径。仅传给 web，默认未配置。资料库与原始导出放在仓库、发布目录、静态目录和公开归档之外。详见[研究与战绩](#研究与战绩)。 |
| `WEB_OPENAI_CALENDAR_KEY_FILE` | 外部日历专用密钥文件的绝对路径。使用运行账户可读的私有 0600 文件，密钥正文不可放入 `runtime.env`。 |
| `WEB_OPENAI_CALENDAR_MODEL` | 经明确批准的模型名，非空且 UTF-8 编码不超过 100 字节。 |
| `WEB_OPENAI_CALENDAR_RESERVE_MICROUSD` | 每次外部请求预留的微美元整数，范围 1 至 100000000。按批准的模型和请求上限保守估算。 |
| `WEB_OPENAI_RATE_CARD` | 经核准的单行 JSON 费率，绑定模型、截止时间、输入上限、每百万输入和输出 token 的微美元单价，以及单次检索微美元。未知或过期即暂停收费。 |
| `WEB_OPENAI_OTHER_RESERVED_MICROUSD` | 该项目其他用途的月预留，微美元整数，默认 0。仅能限制走同一账本的请求。 |

`runtime.env` 只放 origin、期限和路径等非机密值。启用凭据录入后，在 PostgreSQL 备份之外单独保管配套 JWE 密文和接收方私钥。权限、密钥轮换和备份说明见 [web 运行手册](https://github.com/viramoon/web/blob/08c371c80fe62b7feacfbd463baa2e815d9eb181/RUNBOOK.md#集成配置及凭据)。

### 外部日历

计划[回退到 v1.0.0](../deploy/installation.md)时，先私下保存新版配置，停用日历和研究资料库，移除所有日历与费率键和 `WEB_RESEARCH_LIBRARY_FILE`。旧版连空值也不能识别。不同迁移终点需先对账并准备隔离副本，详见[本地回放的隔离数据库回退](../deploy/installation.md#本地回放的隔离数据库回退)。通过目标版本的回退预检后再停服切换。

回退前还须停用公告取证，确认旧版环境中已移除费率与外部预留设置 `WEB_OPENAI_RATE_CARD`、`WEB_OPENAI_OTHER_RESERVED_MICROUSD`。保留当月累计预留和[待发布批次](../ops/macro-schedule.md#官方采集进程中断后如何恢复)，先对账再切换。

默认省略所有日历设置。仅在已获付费授权后同时配置密钥文件路径、模型、单次预留和有效费率并重启 Web。其他用途月预留可选。两种守护均只传给 Web 服务。通知、数据库迁移和研究节点不接收这些设置。不要在共享数据库环境文件中设置。管理员通过 `GET /api/v1/market/calendar/external` 查看缓存状态。常规抓取相隔至少四小时，先在 PostgreSQL 的 `app.market_calendar_budget` 按 UTC 月预留，累计上限 100000000 微美元。失败仍占用预留额度。额度不足时暂停至下月，并在响应中标记 `budget_exhausted`。本机预留不代替供应商费用限制。

停止抓取时从 `config/runtime.env` 移除所有日历与费率键，按本节步骤重新加载 Web。无缓存时显示 `disconnected`，启用但尚无结果时为 `empty`。已有结果在关闭、刷新失败、超额或距上次获取满 12 小时时显示 `stale`。保留原有预算和缓存记录，核对供应商授权后再决定是否恢复。`app.market_calendar_external` 是滚动候选缓存。研究使用前需另核实来源、许可和历史可见时间。CI 只使用替身和未启用状态。

单独启用[公告证据与官方采集](../ops/macro-schedule.md)时，事件命令与常规日历共用同一数据库和额度。

## 生产机 Drive 研究调度

本节只适用于旧 `colab-task.v1` 协调器。新课题先查[研究任务入口](research-workflow.md#研究任务入口)和[独立的 v4 开关](#研究快照和生产机调度器)。旧任务配置在生产机[本机设置](../ops/host-setup.md#配置-drive-研究任务)保存。以下字段仅用于生产机私有 `secrets/production.json`，不得写入 `runtime.env`、安装参数、旧研究节点或浏览器存储。这三个目录不得与历史双副本、开发与留出快照、研究交换区或隔离调度器的目录重合。缺少 Finance 协调入口的旧发布保持等待。

| 配置 | 约束 |
| --- | --- |
| `drive_colab_enabled` | 布尔值，默认关闭。主机页只回显这个研究开关。旧配置在内存中补默认值，读取不改写已批准的采集、许可、归档身份和密钥 |
| `approved_research_data` | 启用时必须明确批准所选历史源的明文存放与托管执行，至少勾选 `archive_ib` 或 `archive_theta`。仅有宏观归档不够。登记统一账本后，V1 每份清单还须[绑定研究账号、目录与各来源的托管批准](research-acceptance.md)。账户订阅或开关本身不能授予共享盘使用权。停用时撤回此授权 |
| `research_in`、`research_data`、`research_out` | Drive 文件夹 ID 或分享链接，在本机提取 ID。分别供投递、明文 Parquet 数据池和认领、回执、产出使用。三个 ID 互斥，也与 setup、paper-strategies、primary、backup 互斥。绑定后留空沿用，停用仍保留绑定 |
| `colab_account_sha256` | 专用研究账号邮箱的 64 位小写十六进制 SHA-256。只在本机与专用 CLI 核对身份 |
| `colab_env` | `tools/colab` 下的单层目录名，首位字母或数字，后续仅字母、数字、点、短横线或下划线，总长不超过 96。不得填写命令或绝对路径 |

主机以原配置盘的授权生成单独的 `secrets/production/research.conf`，权限 0600，仅有 `research-in`、`research-data`、`research-out` 三个普通 Drive 连接。加密的 `history` 和 `history-backup` 及其密码仍只在独立的历史归档配置。设置不同的根 ID 不能代替 Drive 访问控制，须核对父目录和继承权限。上述连接文件、密钥和生产凭据都留在生产机，Colab 仅用专用研究身份按授权读写研究区。

## 生产机历史请求调度

配套 Finance 包含 `data_layer/backfill.py` 时，`production_service.py` 在采集监管循环中调用 `production_backfill.py`，独立于研究开关和 Drive 授权。雷达、独立 EQUS、`finance-options`、日链与官方宏观采集使用同一个 `FINANCE_BACKFILL_HEALTH` 绝对路径。显式启用独立雷达的旧部署由 `supervision.py` 传递路径，生产监管器仅采样，不再启动第二组写者。尚未锁入配套 Finance 的发布仍为已开启的旧 Drive 任务或独立纯数据请求提供 v1 信号。

旧版受管生产机在 `config/runtime.env` 使用 IB 来源并同时启用 `FERTILE_ENABLE_MARKET_RADAR=1` 和 `FERTILE_ENABLE_OPTION_HISTORY=1` 时，监管器也为独立期权写者生成 v1 信号。按实际数据目录核对 `market-radar/options-v1.sqlite` 的心跳和实时积压。心跳失效、终端暂停、实时积压过高或策略异常时，`theta_ready` 为假。状态恢复后，写者仍须检查主机余量和自身许可。此路径不放行 IBKR 历史请求。无监管器或缺少有效采样时，新的历史请求保持等待。

`run/production/backfill.json` 是服务用户私有的 `production-backfill.v2` 信号，目录 0700，文件 0600。它与 Web 的 `status.json`、研究会话的 `research-health.json` 分开维护。`observed` 和 `valid_until` 为 Unix 整秒。通常相隔 10 秒采集两次 CPU 读数，信号最长有效 30 秒。启动首样、失效、采样异常或时钟未同步时暂停新历史请求，恢复采样后常驻写者自动续跑。研究开关改变无需重启这些采集进程。

| 量 | 口径 |
| --- | --- |
| `cpu_bps`、`load_bps` | CPU 忙碌比例和按可用 CPU 数归一的一分钟负载，单位为整数基点。后者可以超过 10000 |
| `memory`、`swap`、`disk`、`cache_disk` | 可用内存、已用 Swap、行情数据盘和缓存盘的可用字节数 |
| `io_ms`、`clock_error` | 两个目录中较慢的同步写入毫秒数、内核报告的时钟误差整秒上界 |
| `ibkr_ready`、`theta_ready`、`databento_ready` | 托管模式分别核对 Gateway 与雷达、Terminal 与期权写者心跳及暂停状态、独立 EQUS 写者。各自的产品许可和配速仍由 Finance 核实 |
| `realtime_ready` | 交易告警或期权写入积压时暂停后台派发。只计已到期的盘中热点及顺序证据和待投影写入，超过 50 项触发。历史缺口数量不会使回补自行停摆 |

Finance 仅在 CPU 忙碌度不超过 7500 基点、归一负载不超过 8500 基点、可用内存至少 1 GiB、已用 Swap 不超过 512 MiB、两盘各剩至少 2 GiB、同步写入不超过 50 毫秒且时钟误差不超过 1 秒时派发后台历史请求。还要实时采集正常、对应来源就绪并有实际请求余量。各写者在 `run/production/history-slot` 上共用一个非阻塞名额，实时订阅和交易报价不占用它。ThetaData 的历史请求独立走 Terminal HTTP，无需等待 IBKR 或 Pro 实时流。分源状态、最近成功时间与验证方法见[生产行情](../ops/market-sources.md#历史调度与等待原因)。发布条件见[Drive 研究任务](research-workflow.md#drive-研究任务)和[异常处理](research-operations.md#故障处理)。

## 研究与战绩

研究管理员从「量化研究」打开 `/research-library`。Web 通过 `GET /api/v1/research/library` 读取本机快照，按资料截止日和生成时刻展示策略研究、预测核对与原始表格。文件与策略作业数据根互相独立。缺少文件只影响资料库读取。

**受管资料库 v2** 使用[Web 受控离线导入](https://github.com/viramoon/web/blob/main/docs/library.md)定义的 `library-sources.v2` 清单、结构化 Docs 与 Sheets 导出及独立 `library-access.v1` 许可。按资料身份核对父目录、文档标签或表格 gid、区域、表头、修订、摘要和截止时点。暂存、许可、发布、计算输入各用独立 0700 私有目录，文件 0600。按获准发行版的 Web 提交核对具体格式。下列命令以交付安装的专用运行用户执行，`SOURCE`、`POLICY`、`DEST` 分别为上述清单、许可、阅读快照的绝对路径。先确认输出目录已准备且为空。

~~~bash
umask 077
bundle=$(readlink -f "${FERTILE_ROOT:-/var/lib/fertile}/current")
publisher=("$bundle/runtime/venv/bin/python" -I -B "$bundle/web/scripts/research_library.py")
"${publisher[@]}" --dry-run "$SOURCE" "$DEST" --policy "$POLICY"
"${publisher[@]}" --publish "$SOURCE" "$DEST" --policy "$POLICY"
"${publisher[@]}" --verify "$DEST" --policy "$POLICY"
~~~

核对 `checked`、`published` 或 `unchanged`、`verified` 的计数。`--dry-run` 和 `--verify` 不更改许可状态。仅将 `DEST` 的绝对路径写入 `config/runtime.env` 的 `WEB_RESEARCH_LIBRARY_FILE`。Web 在共享锁内核对整个发布目录，包括 `DEST.readable`、`DEST.versions/index.json`、对应版本归档和状态标记。不得单独复制、替换、清理或恢复快照。原文查看与计算派生分别授权。`--typed` 只适用于已获派生许可的来源，结果另存至独立目录。

首次配置按上节刷新进程配置。后续以同一工具发布并回读，再在页面核对截止日、条目、原件和卡片版本。更新失败时只有仍在许可内并经重新核验的旧版可读，检查 `stale_reason`。若出现 `published_pending_recovery`，先保留现场，使用同一授权输入重发。需要回退时在当前许可下执行 `"${publisher[@]}" --rollback "$VERSION" "$DEST" --policy "$POLICY"`，然后重新验证。撤权时立即停同步、关闭访问并执行 `"${publisher[@]}" --revoke "$DEST"`。收到 `stop_service_required` 时停止对外提供该实例，直至完成持久撤回并确认管理员不可读。原件、暂存、派生资料和备份各自按许可处理。禁止用历史许可恢复访问。

旧版 v1 仍可在完全独立的目录按[单文件兼容步骤](https://github.com/viramoon/web/blob/main/RUNBOOK.md#v1-阅读包兼容入口)转换获准的单标签文档和 CSV。v1 与 v2 不得混用同一输出目录。浏览器不直接拉取或同步云端文件，原件另行授权。

用合成样本验收时，确认未登录的 GET 与 HEAD 均被拒绝，已授权会话能分组阅读并查看未截断的字段，退出后私有内容消失。部署记录只保留验收结论。真实文件、私有地址及页面截图不得进入 Git、日志或 CI 制品。

## 隔离历史验收的路径

本机 `runtime.env` 未设置 `FERTILE_RESEARCH_ROOT` 时，live API 与 worker 都读取 `$FERTILE_ROOT/data/research`。把验收日线导入该目录会立即让现网作业看到新快照。验收时仅为导入命令和 finance 隔离运行器指定专用研究根，使用独立绝对路径，避开 live 默认研究根及其子目录。

隔离运行器的数据根与研究根须为互不包含的实体绝对目录，专用队列写入验收数据根下的 `finance-state/backtests/jobs.sqlite3`，API 使用空闲的本机环回端口，避开 8081、8090、8082。手工归档 Ken French 和 FRED 时，为归档命令另行指定独立绝对路径 `FERTILE_DATA_ROOT`，公开历史版本写入该路径的 `catalog/historical`。执行步骤见 [隔离验收官方四窗口历史作业](../ops/ruler-runbook.md#6-隔离验收官方四窗口历史作业)。

## 凭据与轮换

主生产机可通过[本机 Web 配置页](../ops/host-setup.md)初始化。管理入口仅在显式启用且主机标记有效时可用。命令行文件仍按下表生效，勿在管理页操作同时修改文件。

| 文件 | 使用者与内容 |
| --- | --- |
| secrets/web.env | 可选。文件中只有 `WEB_ADMIN_TOKEN`。只读看板可匿名访问，提交回测等写操作需要 `Authorization: Bearer <token>`。 |
| secrets/host-setup.enabled | 本机选择主生产机配置页的标记。仅使用安装控制器创建和撤销。 |
| secrets/setup-rclone.conf | Web 配置快照专用的单目录 Drive 连接。不得指向策略库或普通数据备份目录。 |
| secrets/thetadata/.env | 本机 Theta Terminal 使用的 `THETADATA_API_KEY`。不传给看板、采集器或执行器。 |
| secrets/web-database.env | 仅在另配数据库时提供 DATABASE_URL。默认本机库由部署创建角色，使用 Unix socket 的 peer 认证，无需输入或生成密码。 |
| secrets/web-rollback-database.env | supervisord 外部库迁移回退专用。属主为运行账户，权限 0600。`DATABASE_URL` 的 URI 路径须是恢复库名。 |
| secrets/web-smtp.json | [同站生产机管理页](../ops/host-setup.md#smtp-邮件)保存的 SMTP 草稿，含登录凭据。只随主机配置加密快照迁移，恢复不改变本机通知主账号。 |
| secrets/web-smtp-primary.env、secrets/web-smtp-*.json | 持有者在中继接受测试邮件后选择设为主账号，主机写入固定中继、地址及独立的认证文件引用。仅 web-notifier 启动时加载，普通 Web 和采集服务不接收。 |
| secrets/web-notifier.env | 原有手工部署配置。有 Web 主账号时沿用这里的超时、静默与投递限额，账号六项由 Web 主账号提供。没有 Web 主账号时仍使用原有配置。notifier 与 web 使用同一 DATABASE_URL。 |
| secrets/ibkr.env | 相对于 `$FERTILE_ROOT`。用于单通道 paper 或 live 的 Gateway 登录、账户模式与白名单，详见 [IBKR 账户模式](#ibkr-账户模式)。 |
| secrets/ibkr-paper.env | 兼容的 paper 登录文件，在没有 `secrets/ibkr.env` 时使用。仅包含用户名和密码。 |
| secrets/ibkr-paper-channel.env、secrets/ibkr-live-channel.env | 同机双通道独立配置：Paper（`4002` 只读／`4003` 模拟执行）与 Live（`4001` 只读／`4004` 独立实盘执行）。两通道同时存在时强制使用不同的 `IBKR_USERNAME` 和不同的账户号；Live 执行默认关闭，需通过只读探针、重验管理员令牌与临时本地授权方可开启，进程或主机重启后一律回到非委托状态。 |
| secrets/research-dispatcher.json、secrets/research-dispatcher-rclone.conf | 启用 `finance-research-dispatcher` 时的专用 0600 配置与三目录纯 Drive 连接（`research-dev` 与 `research-in` 须为 `drive.readonly`，`research-out` 为受限写入，严禁包含 `holdout`、`crypt` 或交易密钥）。本机 `:8091` 配置页启用研究快照时另在 `secrets/production/` 生成物理隔离的 `dev`／`holdout` 快照发布配置。 |
| secrets/alerts.env | 可选 ALERT_WEBHOOK_URL。默认告警写本机 JSONL。 |
| secrets/backup-postgres.env | supervisord 选用外部 web 库时，自动备份专用的 libpq 参数。核对主机、端口、库名和显式 SSL 模式。切换目标后需同步配置并重新生成服务计划。 [配置与认证](../ops/backup.md#配置) |
| secrets/backup.env | 启用异地备份时设置 `AGE_RECIPIENT` 和 `DRIVE_ACCOUNT`。 [空值模板](../deploy/backup.env.example) |
| secrets/backup-rclone.conf | 启用异地备份时配置命名 Drive 后端、专用根目录及 OAuth 令牌。 [空值模板](../deploy/backup-rclone.conf.example) |
| 共享网站与隧道 | Maas · Ruler 管理现有网站、隧道、DNS 和凭据。fertile 只提供 127.0.0.1:8090 的源站。 |

创建 secrets 目录时使用 0700，凭据文件为服务属主的 0600 普通文件。运行时 env.sh 只提供工具链路径和缓存配置。备份排除凭据，Git 忽略 secrets/ 和本地 .env 文件。轮换时在盒子本地替换对应文件并重启相应服务，保留脱敏后的就绪和业务验证结果。详情见 [Gateway](../ops/ibgateway.md)、[监控](../ops/monitoring.md) 和 [管理令牌](../ops/ruler-runbook.md)。

备份私钥由 vira 离线保管。远端恢复通过 `--identity` 接收运行根、工作树和所有备份输入目录外的一次性私钥文件路径，包含单独挂载的数据根、catalog 和研究目录。正式恢复核对本机 `run/backup-remote-points/` 发布记录。换机时从可信副本装配记录。 [异地恢复](../ops/backup.md#从远端恢复到指定水位)

## 市场雷达

受管生产机使用[品种清单、自动换月与权限](../ops/market-contracts.md)。三份意向从配置盘只读导入。雷达读取私有目录和短时有效计划，子进程无权写用户清单。上市异常检索借用 Web 日历预算账，必须另行开启。动态范围由发布组合与实际回执决定。下列手工说明保留给独立部署和旧记录复核。

默认关闭。只打开合成看板时无需更改部署。用 `/market/radar?market=replay` 检查候选、0DTE、大单、信号、盘后复盘和两日公布值。用 `/options/interest?market=replay` 验证 IBKR OPRA 接收时间轴。两个页面的回放均在浏览器内生成。

### 启用前

1. 在已交付的 finance 仓库查看 `docs/integrations/market-radar.md` 中的完整样例和[来源说明](https://github.com/viramoon/finance/blob/main/docs/integrations/market-radar.md)。逐个核对展示、非展示计算和本机记录许可。省略尚未获得授权的来源。历史初始化只读本机 CSV，不发起 Databento 下载。
2. 以运行用户在 `$FERTILE_ROOT/secrets/market-radar.yaml` 保存样例中 `market_radar` 下的字段。顶层可包含 `core`、`budget`、`local`、`theta` 和 `ib`，不包裹 `api` 或 `market_radar`。要求文件为同一用户持有的 0600 普通文件，目录 0700。不要存入 release、公共配置目录或 Git。不得写入券商登录信息或 Terminal 凭据。
3. 运行 `scripts/fertile data-root` 核对数据根。其下的 `market-radar` 须为服务用户的 0700 目录，首次启动可由 API 创建。提前导入时放置 `daily.csv`、可选的 `minutes/YYYY-MM-DD.csv`。启用 `ib.protect_positions` 后，以 `held.txt` 每行一个大写底层代码维护保护名单。不会自动查账户持仓。私有目录包含行情和派生状态，排除在现有备份范围外。
4. `FERTILE_MARKET_SOURCE=replay` 仅允许雷达使用本机来源。网络源要求 `ib` 运行模式。IBKR 需单独的正整数 client ID，与核心采集器和其它客户端分开。未覆写预算时，配额示例为 100 条，预留 5 条。此值不代表账号的可用行数。按实际账户、TWS、其他 API 的占用调整，历史分钟请求另受限。若雷达使用 IBKR，不可同时启用旧的 `api.subscription_owner`，旧 OPRA 时间轴依赖后者。ThetaData 全市场逐笔依赖本机已登录的 Terminal 和对应权限。VIX 指数、VIX 期权与 CFE 的 `VX-YYYYMMDD` 单独核对，期货合约需手动换月。
5. 在 `$FERTILE_ROOT/config/runtime.env` 写入 `FERTILE_ENABLE_MARKET_RADAR=1`。只向所选发布的 finance-api 注入私有文件路径。supervisord 使用 `scripts/fertile ensure` 更新计划。systemd 的卷声明发生变化，需要在维护窗口按[主机安装流程](../deploy/linux-server.md)重新生成单元。关闭时改为 0 或移除该行，按同样步骤应用。回退到不支持该键的旧控制器前须移除该行。

### 从私有快照准备席位

雷达只从本机已审批的 `core` 读取常驻集合。未配置时为空。升级前把原有常驻名单写入独立私有快照，先完成授权、合约和额度核对。Google Drive 上的证券主表、原始名录、衍生品关系和席位快照放在研究目录，和[策略同步目录](#私有分钟策略同步)分开。总表只供查询。按日期保存新版本，审核后固定文件摘要，禁止把浏览器改表、云盘拉取或策略上传当作运行审批。

席位文件采用 UTF-8 JSON 对象，字段固定。版本 `apiVersion` 为 `fertile.finance/market-seats/v1`，`kind` 为 `MarketSeats`，`as_of` 为 `YYYY-MM-DD`。另有以下两项。

- `core` 为非空且不重复的雷达代码数组，数量必须等于 `budget.core`。按本机已确认的交易所、品种、币种与合约身份逐项核验。雷达只按集合分配，数组顺序不保证连接顺序。证券、现金指数、期权根、期货根及具体月份不能相互替代。
- `budget` 中 `lines` 为分配总量，`reserve` 为其他消费者预留。常驻、锁定、盘前、到期、异动分别对应 `core`、`locked`、`premarket`、`expiring`、`flow`，可选 `scanner`。以上各池加预留必须正好等于总量。另填 `hold_minutes`（0 至 390）与 `replacement_margin`（0 至 100）控制轮换。全部字段为非负整数。指定扫描配额须有本机 `ib.scanner`。开启扫描而省略配额时，按服务规则从盘前和异动合计调出至多 20 条，来源不足就拒绝候选。

工具返回的 `radar` 是雷达可用总量上限，`reserve` 不可借用。各池配额仅决定分配偏好，空位可借，持仓和手动锁定优先于核心。若受保护的标的过多，常驻标的也可能被挤出。运行前逐项核对实际分配。返回的 `scanner` 是扫描候选的优先配额，值为 0 时仍可能使用空位。要关闭扫描，应在本机删除 `ib.scanner` 并在快照中省略 `budget.scanner`。

从唯一审批的 Drive 文件取得原始字节，放在工作树外的独立 0700 目录。使用单独保存的审批摘要。下列命令假设已加载实例环境，设置了 `FERTILE_ROOT`、`FERTILE_DATA_ROOT`，并在本机核实所有私有路径和当前权限。工具要求快照和原配置都是同一运行用户持有的 0600 单链接普通文件，路径绝对且不经过符号链接。YAML 不接受别名、锚点、重复键、合并键和自定义标签。

首次升级时，先在已核准的总仓检出目录按[部署手册](../ops/ruler-runbook.md)准备环境。将 `candidate` 设为目标发布的完整提交 SHA，执行 `scripts/fertile build --ref "$candidate" --stage-only`。仅在暂存和清单验证成功后继续。旧 `current` 尚无席位工具。若单独固定 `finance-api`，以该服务实际将使用的完整发布为准。候选生成工具、下方预检程序与配置目录须来自同一目标发布，先确认它支持外置常驻集合。

```sh
release="$FERTILE_ROOT/releases/${candidate:?需核准的目标发布提交}"
private="$FERTILE_ROOT/secrets"
"$FERTILE_ROOT/tools/supervisor/bin/python" -B "$release/fertile/scripts/market_seats.py" \
  --snapshot "$APPROVED_SEATS_FILE" --sha256 "$APPROVED_SEATS_SHA256" \
  --lines "$CONFIRMED_LINES" --reserve "$OTHER_CLIENTS_PEAK" --secrets "$private"
```

确认账户上限 `--lines` 和最小保留量 `--reserve`。取值必须符合 `1 ≤ --reserve ≤ budget.reserve < budget.lines ≤ --lines ≤ 2000`。独立计入 TWS、采集、执行报价、其他客户端与切换重叠的峰值。每个期权或期货合约单独核算，不按根计整条链。不要假设跨客户端自动去重。历史补数速率、扫描榜名额和行情深度还需单独核对。只有已分配并通过时效检查的订阅才能提供实时观察。

工具只在同目录新建一次 `market-radar.candidate.yaml`，只替换 `core` 和 `budget`。本机 `ib`、`theta`、授权、锁定、关注和交易时段继续沿用，最多 64 KiB。失败时先核对摘要、预留量、扫描分配和文件权限。若候选已存在，先归档并复核，不覆盖。在同一受限终端检查候选与原文件差异。使用目标发布的离线解析器核对其余配置。下例仅适用于目标行情源为 `ib` 的实例。先从实例确认并导出实际生效的 `FERTILE_PROFILE`、`FERTILE_DATA_ROOT`、`FERTILE_RESEARCH_ROOT` 和 `IB_ACCOUNT_MODE`，保留相同的本机许可环境。

```sh
FERTILE_MARKET_SOURCE=ib \
  FINANCE_CONFIG_DIR="$release/finance/config" \
  FINANCE_MARKET_RADAR_FILE="$private/market-radar.candidate.yaml" \
  "$release/bin/finance-api" check-market-radar
```

预检不连接券商，不证明权限或实际容量。操作员复核快照日期、原配置未变、执行白名单、持仓和外部用量。在维护窗口按现有配置发布流程安装候选并重建计划。启用期权历史的 systemd 实例更换雷达文件后还需按[安装流程](../deploy/linux-server.md)重新生成并安装单元，再核对 API 与期权写入服务使用同一代配置。保留上一个获批文件供回退。上线后核对占用峰值、受保护标的、拒权、延迟与挤出，不能只看文件里的额度。

### 期权历史与热力图

底层可用 IBKR 独立建库，期权可按根单独启用 1 分钟 OHLC。重点根、实时池、数据授权和网页核验见[分钟历史与空洞图](../ops/minute-coverage.md)。

`finance-options` 仅经本机已登录的 Terminal HTTP 取数。配置、初始建库、收盘补录、低盘保护和验收见[操作手册](../ops/option-history.md)。监管启动时锁定两份私有文件的版本，校验授权标识、端口、现有数据库和已选发布，变更后须重新生成服务计划。雷达的实收连接由 finance-api 独占。历史采集不占 IBKR 行情线，不接触交易凭据。

### IBKR 市场扫描

- 已启用并获授权的雷达可在私有文件现有 `ib` 段下增加 `scanner: {}`。省略该字段时不申请扫描。不要新建第二个 IB 行情所有者。默认十榜为日内涨跌、开盘以来涨跌、异常放量、成交量最活跃、成交笔数速率、成交量速率、期权异常放量、隐含波动率上升。范围为美股 STK.US.MAJOR，盘中按实际参数目录和权限启用。仅提供候选合约及名次。
- 其它方向见[采集端榜单与配置](https://github.com/viramoon/finance/blob/main/docs/integrations/market-radar.md#ibkr-市场扫描)。`ib.scanner.codes` 是完整替换清单。可选 1 至 10 个不同代码，`ib.scanner.rows` 为每榜 1 至 50 行。其它程序占用扫描名额时相应减少。例如以下子段只请求开盘跳空、美元成交额与隐波相对历史水平四榜。

```yaml
scanner:
  rows: 30
  codes: [HIGH_OPEN_GAP, LOW_OPEN_GAP, MOST_ACTIVE_USD, HIGH_OPT_IMP_VOLAT_OVER_HIST]
```

- 十榜各 50 行仍受现有行情线约束。按默认 100 条减 5 条预留，开启后保护 10、常驻 20、盘前 15、到期 15、异动 15、扫描 20。空位可借，实际持仓保护、总额度和行情权限优先。按需设置 `budget.scanner` 并核对 `premarket` 和 `flow`。只禁用扫描时同时移除扫描配额。
- 无账户验证用 `/market/radar?market=replay&view=scan`。正式入口为 `/market/radar?view=scan`。先看每榜最后更新和有效状态，再查去重上榜、入池及实时报价差额。单榜 180 秒未更新失效。拒绝或目录不支持时核对权限和代码，等新会话验证。速率榜只表示活跃度，急涨急跌基于实时池内四根连续闭合分钟收盘价，阈值为三分钟 ±1%。指数和期货可参与实时池计算，无法通过股票榜取得它们的行情。

### 验收与异常恢复

- 启动和热升级前，控制器在同一环境下调用目标版本的 `finance-api check-market-radar`。它只检查设置及文件权限，无需中断现有实例。配置错误时检查所选发布是否支持该功能、属主与权限、数据根、来源冲突及 client ID。修复后重新生成计划。热升级期间不要替换私有配置，详见[交接约束](../deploy/hot-upgrade.md#市场雷达交接)。
- 隔离验收 `tests/t3c_radar.py` 使用合成授权与离线预检覆盖默认和替代榜单、行数与数量上限、客户端编号与回放限制。真实进程只启用本地来源，验证网关权限与未启用时的空筛选。该测试不会连接券商。
- `/healthz/ready` 不验证行情订阅。用有受限行情权限的 web 管理员在 `/market/radar` 核对数据源、日 RSI 可筛数、入池、实际订阅、实时、分钟就绪和停查状态。期权流另核对日内首末成交、中断和迟到计数。行情缺失时保留未知。盘后补录默认关闭，启用后只将完整交易时段计入补齐，回补不会改写已发出的信号。
- 使用当日可见的实际期权根与到期日查看 ThetaData 日更 OI。做市商对侧张数仅从成交与有效前置 NBBO 估计，不能识别交易者或推导真实净持仓。保留期、口径和盘后限制见 finance 的说明。授权中止后关闭来源，按许可处置对应本地记录。

## 持有者研究视图

在同一安装核对每个进程实际选用的发行版。只读研究页需要生产者、Finance API 或实验室启动器、Web 和前端具备相应能力。旧组合不要求新目录。升级先核对[开发试验和目录](research-workflow.md#目录与开发试验)，再按下表准备已授权的本机输入。未配套时保留既有界面和原始回执，不能据空白界面推断未计算。

| 使用者 | 受管设置及目录 | 更新方式 |
| --- | --- | --- |
| 策略实验室 | 在 `config/runtime.env` 成对填写 `FERTILE_LAB_ROOT` 和 `WEB_STRATEGY_LAB_PYTHON` 的真实绝对路径。前者为服务身份独占的 0700 目录，独立于资料、行情、留出、凭据、运行目录和程序。后者为已核验发行版内的 `fertile/scripts/strategy-lab-python`，不可放在可写实验室中 | 服务计划仅向 Web 注入这两个值。主机从本地配置读取，独立授权后导入反馈，或仅将实验室目录交给[账户进程](../ops/host-setup.md#运行和检查执行进程)。不可与子账户账本、策略会话或调度器目录交叠。操作者核准活动目录、开发镜像和轮次摘要后再验证阅读。无须开启托管、绑定策略或启用信号 |
| 计划与算力 | `finance-research-dispatcher` 在原有私有目录下独占写 `run/research-dispatcher/views`。受管服务按所选 Finance 包的 `runtime/research/plan_views.py` 启用只读卷，自动为 `finance-api` 设置 `FINANCE_RESEARCH_VIEWS_ROOT`。此内部变量不写入用户配置 | API 只读 `capacity/dispatcher.v1.json` 和 `plan-views/<计划摘要>.json`。授权调度器按真实路由与回收记录刷新。`trial-evidence` 仅供获准的离线复核，不由 API 发布。停派或视图故障不会触发重派。Web 经受保护的 HTTP 接口读取，不能访问调度器的会话库或密钥 |
| 课题描述、独立审核与血缘 | 在 `FERTILE_RESEARCH_ROOT` 下分别使用 `plan-metadata`、`plan-findings`、`plan-reviews` 和版本化 `catalog`。按完整计划摘要核对描述、展示审批和独立采信。后两种审批各自保留 `-records` 历史 | 由具备相应权限的离线发布工具写入。原计划正文及摘要保持不变。课题标题不能代替审批，审核必须绑定实际成果 |
| 因子、期权与账户 | 因子读 `FERTILE_DATA_ROOT` 下已有的 `finance-state/factor-research`。期权和账户分别沿用市场雷达、只读账户的独立授权 | 由各自发布者提供真实序列。查询不会自动开订阅、补采、创建回测或启用账户 |

按原守护方案重建服务计划。systemd 在启动前按[调度器要求](#研究快照和生产机调度器)准备私有运行目录，安装与发行版匹配的单元。先以未登录会话验证拒绝，再用持有者会话按[读回清单](research-operations.md#持有者读回核对)核验。回退时保留私有数据和原始证据，恢复对应的服务计划、启动器及兼容目录。未含新模块的发行版不接收调度器视图路径。

## 独立行情请求与反馈

生产机持有者在设置页「采集与存储」配置。默认关闭。先核对安装的 Finance 含 `runtime/research/data_only.py`，需要 Web 查看进度时还要安装配套 Web、前端并配置[私有实验室](research-workflow.md#开发研究和交接)。

1. 启用研究快照，分别绑定开发区与留出区。为「研究补采与反馈」另备两个私有 Drive 目录 `fertile/research/market-in` 与 `fertile/research/market-out`，填写各自链接或 ID。两个目录不能共享同一 ID，也要与历史、配置、研究计算队列、策略、开发区和留出区隔离。用独立同级目录并核实实际授权，避免父目录的继承权限泄露其他数据。
2. 接收纯数据计划前，核实当前有效的 Databento 名录、EQUS.SUMMARY 股票或 ETF 综合量分钟线或日线、历史起始日、双副本、免计量范围及跨机研究许可。只授予确有权使用的范围。若获准将**从未收录的历史缺口**用作开发数据，再勾选事前登记。既有留出、部分入库、来源冲突或失效许可不允许重分类。保留真实收录时间，不能把迟到记录当作历史交易信号。
3. 如需汇总反馈，单独勾选导入。生产服务用已配置的 `FERTILE_LAB_ROOT` 和 `WEB_STRATEGY_LAB_PYTHON` 核实私有实验室设置。研究端也需明确允许发送筛选后的意见。可单独导入反馈，无须启用行情请求。不开启托管执行、旧协调器或交易授权。
4. 保存后主机将设置写入私有采集配置，在 `secrets/production` 生成 `research-snapshot.json` 与专用的 `research-snapshot.conf`。不得分发给 Agent。仅给研究端提供[独立三通道](https://github.com/viramoon/agent/blob/c32df9045cc0d4d920ff4d753f3376344de1efd1/docs/strategy-drive.md#纯数据通道)或受限同步镜像。Agent 只能向请求区投递、从回执和开发区读取。不要授予留出、历史、主机配置或凭证访问权。
5. 原 `research-snapshot` 作业约每两分钟检查。按系统负载和采集健康让行。每次最多推进 16 个请求、导入 32 条反馈，下一次轮转继续。「研究补采与反馈」显示本次计数，超过十分钟未更新时显示等待检查。逐项结果到「策略实验室 → 研究反馈」按请求编号核对，最终以研究端按原编号复验的结果为准。

**换名录后怎样核对补采范围。** 每轮 `data_only` 都会核对持有者的采集设置与 `secrets/production/equities.json`。选择[官方名录](../ops/market-contracts.md)后，补采只接受当前授权下已发布且摘要一致的目录版本。授权过期、目录与采集配置尚未同步或内容校验失败时，「研究补采与反馈」提示「核对通道配置和采集授权」（`unavailable`）。本轮不登记新需求，也不会退回残留的手填文件。核对许可和名录同步状态后，按原编号等待下一轮。手填模式沿用私有的 `secrets/production/definitions.csv`，旧版配置省略名录路径时只认这个文件。

补采无须托管计算许可。开发对象会记录快照的完整许可，撤销托管权限后，仍带旧授权的快照配置须先同步才能继续补采。

作业每轮按代码分组保存全部修订。对每个交易日的请求，先按代码和上市起日选出请求时点可见的最新修订，再核对上市区间、场所、资产类型及采集账本中的定义版本。名录已排除的标的会返回 `unlisted`。

受管生产机每轮分别核对行情请求和反馈导入的开关。当前设置与研究快照配置都已允许、收件和回执目录一致时，相应通道才会运行。关闭反馈后，下一轮停止导入和向实验室写入请求进度，保留已有记录。仍获准的行情请求可照常处理。关闭行情接收后，仍可单独导入已获准的反馈。

例如，持有者已关闭新历史登记，研究快照配置还未同步。此时行情仍暂停，已获准的反馈可以导入。管理页同时显示「核对通道配置和采集授权」和本次导入的反馈数。导入成功只说明意见已送达。补采仍须核对原请求回执。

关闭接收会停止新一轮处理，不撤销已收录分区。已登记的优先级按原时限失效。恢复配置后须重新核对并主动开启。保留 `secrets/production/data-only-journal` 和原始分界记录，普通发布和重启均需据此保持开发与留出的隔离。不要通过清空登记、改时钟或更换目录来解除阻断。故障参见[研究排错](research-operations.md#故障处理)。

## 研究快照和生产机调度器

生产机持有者可通过[研究调度管理页](managed-research.md)分别保存、预检、启用和停派。未显式设置服务开关时，已启用的管理配置可启动隔离单元。停派后保留回收。

`research.v4` 仅在本机已绑定受审程序、准入和计费授权均有效且通过主机健康检查时才允许申请新会话。未绑定程序时报告 `program_required`，已占用会话仍须回收。已有 `colab-task.v1` 代码包走独立协调器。在同一安装使用两种协议前按[研究任务准入与回退](research-acceptance.md)停机登记。

在「采集与存储」配置研究快照时，指定与配置、历史双副本、策略、收发队列完全独立的 `dev` 和 `holdout` 根。另行核对 Drive ACL 和目录树，保证根之间没有父子继承或快捷方式串联。每个源须有 `cross_device` 许可才可导出，托管计算还须有 `hosted_colab`。旧配置默认关闭这些开关。快照作业首次运行将开发截止点（默认当时前 30 天）写到私有的 `secrets/production/research-cutoff.json`。备份时保留该文件及发布水位，重启不能滚动开放历史留出集。不可将一次性导入数据套用 IBKR 许可。发现混合源未释放的行情行时会拒绝发布。

未配置时不自动申请计算。显式设置 `FERTILE_ENABLE_RESEARCH_DISPATCHER=0` 会禁止页面启动隔离服务。只允许在支持专用 systemd 挂载隔离的生产机启用。按以下顺序准备，所有路径相对 `FERTILE_ROOT`。

1. 以服务用户准备 0700 的 `data/research-dispatcher`（独立 HOME）、`run/research-dispatcher` 和 `run/production`。在 `tools/colab` 下核对唯一的 `cli-*/bin/colab` 与 `rclone-*/rclone`。不得复用个人 Colab 登录。
2. 按上表准备 0600 的三目录配置与 `production-research-dispatcher.v1` 配置，使用专用 `colab_account_email`，指定 `policy_grant_file` 为 `secrets/research-dispatcher-policy.json` 的绝对路径，或用 `manual_grants_dir` 指向专用的 `secrets/research-dispatcher-grants`。策略须绑定实际收发目录。计算单元限额 `cu_budget_limit` 使用十进制文本。快照发布凭据和持仓目录均不可加入该配置。
3. 以服务身份和最小环境运行 `python3 -I -B scripts/production_research_dispatcher.py preflight --config "$FERTILE_ROOT/secrets/research-dispatcher.json"`。预检不申请资源。真实运行还要求服务沙箱、独立凭据与外部计费授权。配置只读挂载，替换后须重启调度器。缺失或过期的 `run/production/research-health.json` 会阻止新分配。核对 `run/research-dispatcher/dispatcher-status.json`、受管会话及余额，勿以单元存活判断已完成计算。
