# 部署

普通服务器从[统一安装与升级](installation.md)开始。生产机执行 `sudo ./install.sh production`。`sudo ./install.sh research` 属于旧常驻服务，新课题按[研究任务入口](../docs/research-workflow.md#研究任务入口)核对版本，不安装此角色。当前历史 v1.0.0 没有签名安装包，新流程按完整提交验收，不改标签。编译与 Wheel 选择见[构建说明](build.md)，对应源码与替换见[重编说明](rebuild-nautilus.md)，发布门禁见[发版规则](../docs/release.md)。

[系统清单](service.yaml) 记录部署契约、健康端点和持久路径。[服务配置](services.yaml) 同时为 systemd 与 supervisord 提供进程、启用条件、依赖、就绪、卷和运行限额。[普通服务器部署指南](linux-server.md) 包含 Ubuntu 24.04 和 Debian 12 的构建、systemd、tini 与 supervisord 及 HTTPS 反代步骤。Ruler 按[操作手册](../ops/ruler-runbook.md)管理本地压测盒子。

finance API 和采集器分别在本机环回的 8081、8082 端口提供健康检查。回测由独立 worker 消费持久队列。web 默认监听 `127.0.0.1:8090`，连接 PostgreSQL，调用 finance API 并托管同版本的 frontend dist。普通服务器由运维显式配置其 HTTPS 入口及公网检查。Gateway 默认使用已授权的 paper 只读会话，live 需要显式配置专用用户名和白名单。[Gateway 运维](../ops/ibgateway.md)

上述文件和工具保存在部署根内，`stable` 默认使用 `/var/lib/fertile`，`cloudbox` 默认使用 `/home/box/fertile`。环境变量 `FERTILE_ROOT`、`FERTILE_BOX_HOME` 可覆盖默认根。部署锁定三个 gitlink，按 fertile 提交写入 `releases/`，`current` 指向整栈基准。完成应用兼容检查与就绪门槛后，可单独更新服务的发布指针。[热升级与本机接口](hot-upgrade.md)

生产发版的统一版本来自 VERSION。工具引导和云盒子恢复见 [bootstrap](bootstrap.md)，云盒子的守护选型见 [ADR-002](../docs/adr/ADR-002-process-supervision.md)。

## 核心服务的目录与启动边界

用 `scripts/fertile status --json` 分别核对每项服务的 `live` 和 `ready`。未配置或未执行的探测为 `null`。连接失败、超时、状态行或响应头无法解析时，该项为 `0`，其他探测仍独立返回。对合法 HTTP 响应保留原状态码，不跟随重定向。就绪核验另见[单进程热升级](hot-upgrade.md)。

| 进程 | 声明为可写的目录（未标根时相对于 `${data}`） | 只读数据目录 |
| --- | --- | --- |
| `finance-api` | `finance-state/backtests`、`private-strategies`、`${research}/research-v2`，启用账户时与 `host-setup` 共用 `private-subaccounts` 读写卷。启用[市场雷达](../docs/configuration.md#市场雷达)后管理 `market-radar` 下的雷达、分钟线与实收账本 | `catalog`、`finance-state/{bars,collector,decisions,factor-research,market-projection,market-wal}` 以及 `${research}`（私有收件箱除外）。支持[研究视图](../docs/configuration.md#持有者研究视图)的发行版另只读 `${root}/run/research-dispatcher/views` |
| `finance-options` | [启用历史补录](../ops/option-history.md)后只写 `market-radar` 下的独立研究库、临时文件与锁 | 同目录下只读实收账本 |
| `finance-collector` | `catalog`、`finance-state/collector` | |
| `finance-backtest-worker` | `finance-state/backtests` | `${research}` |
| `finance-strategy-sync`（安装器显式关闭，旧实例未设开关时按配置自动拉取） | `private-strategies` | |

supervisord 和 systemd 默认在专用配置就绪后启动只读同步。没有配置和绑定的新实例可离线启动。发布须在唯一一台主机显式开启。该服务只使用同版编译器、运行时和独立的 Drive 配置，不启动执行器。已有绑定或显式启用时，配置缺失、权限不符和二进制缺失分别检查 `needs_credentials`、`invalid_credentials_permissions` 和 `missing_binary`。确认服务存活后，还应刷新本机版本的核验时间。见[私有分钟策略同步](../docs/configuration.md#私有分钟策略同步)。

API 的队列数据库同时承载作业、策略登记和回放输入快照。worker 的租约锁、临时作业目录、日志和结果都在队列目录下。首次建立队列或采集状态时仍可创建所需父目录。核心采集器写 Nautilus catalog、采集状态和回放起点，并在 catalog 根探测可写性。WAL 由独立行情生产者写入。

`ro` 与 `rw` 声明进程的预期读写归属。systemd 使用声明路径生成 `RequiresMountsFor`，核对为这些目录提供存储的文件系统。可选数据子目录可以尚未生成。实际访问沿用宿主文件系统权限。单服务热升级的兼容检查要求 `after` 和卷布局一致，卷布局变化属于整栈维护范围。[热升级边界](hot-upgrade.md#升级与兼容回退)

[旧双机研究服务](research-service.md)由独立用户维护，本地调度默认禁用。它不继承下列核心服务环境。启用前核对收件箱、输入、审批、时钟和交换区权限。

使用[研究计划](../docs/distributed-research.md#只在批准环境启用实际输入)前，核对 `FERTILE_RESEARCH_ROOT` 是获准的本地绝对目录并确认挂载就绪。首次安装会在新建的默认研究根内准备 `research-v2`。自定义或已有目录需预建此独立子目录，由 API 运行身份持有，权限为 `0700`，不得使用符号链接。只在此子目录允许 API 写入收件箱及 SQLite 辅助文件。研究根和行情分区仍按只读提供，旧回测 worker 不获得写权限。单独挂载收件箱时依照服务清单重新生成 systemd 依赖。首次引入或回退这个卷均须整栈维护。通用快照不包含该目录，按[备份与恢复边界](../ops/backup.md#数据与位置)核对。

[服务清单](services.yaml)的 `research_tools` 列出与当前制品一起交付的受控入口。它们不随 `fertile.target` 启动。资料发布见[研究与战绩](../docs/configuration.md#研究与战绩)。宏观入口以 `FINANCE_PYTHON="$bundle/runtime/venv/bin/python" "$bundle/finance/scripts/finance-macro" --help` 查看。固定 `bundle=$(readlink -f "${FERTILE_ROOT:-/var/lib/fertile}/current")` 后按同一目录运行 `"$bundle/runtime/venv/bin/python" -I -B "$bundle/fertile/scripts/research.py" --release "$bundle" demo`，应看到 `simulation`。发布核对源文件、命令权限、`pyarrow`、`tzdata`、`exchange-calendars` 和 `apsw`。研究工具不得复用主机页凭据。

web 的 systemd 启动关系面向 PostgreSQL。回测 worker 停止时，web 可提供页面和状态查询。finance API 不可用时，默认 `/healthz/ready` 在 PostgreSQL 和静态首页正常的前提下返回 `200 degraded`。启用 `WEB_REQUIRE_FINANCE` 时，finance 不可用返回 `503 not_ready`。回测作业执行仍依赖 worker。
