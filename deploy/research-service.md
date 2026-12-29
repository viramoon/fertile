# 研究模式与双机接续

**仅供维护旧实例和复核隔离演练。** 新课题请查[研究任务入口](../docs/research-workflow.md#研究任务入口)，不安装或启用常驻节点。旧服务在升级或恢复后可能重新启动。按原版本核对进程、授权、账本和目录，已有角色不要重复初始化或接入 v4 目录。

## 受管研究机

离线研究机只接收工作节点所需的程序。源码安装和候选包安装均排除生产机专用的 Drive 协调器、任务打包、认领账本、任务存储及托管加载器。已有工作节点的授权、任务账本和结果回传保持独立。

带合约回放的版本会随离线引擎安装合约目录、计价和记账模块。市场规则只读取同一发行包中的 `finance/python/fertile_finance/core/market_policy.json`，文件必须与 `market_policy.py` 配套。缺件时应恢复完整发行包。此处不引入账户网关、交易入口或现场配置文件。

旧研究机的[原安装命令](installation.md)为 `sudo ./install.sh research`。安装后 `fertile-research.service` 自动启动，等待配置。使用 `sudo fertile setup`，按提示输入从受信设备导出的研究专用 rclone 配置和本机任务授权目录的绝对路径。回车可保留已导入的一项。也可非交互导入。

~~~bash
sudo fertile setup --drive-config "$DRIVE_FILE" --grant-policy "$POLICY_GRANT_FILE"
sudo fertile setup --drive-config "$DRIVE_FILE" --grants "$GRANT_DIR"
sudo fertile setup --revoke-policy "$POLICY_ID"
sudo fertile status --json
sudo fertile doctor
sudo fertile logs research
~~~

授权文件须由当前用户或 root 持有，权限 0600。上面的 setup 命令分别用于策略授权、逐单授权和撤销，按需选用。研究机用独立凭据只读 `research-in`、受限写回 `research-out`。只允许可信的 `research_orchestrator` 写入专用收件箱，须在 Drive 上单独限制写入者。不要传入生产配置盘、完整历史根、留出集或券商凭据。

`--grant-policy` 导入的 `study-policy-grant.v1` 须设置 `role=worker`、允许提交者 `research_orchestrator`，并绑定本机实际使用的输入输出根。有效策略使节点退出 `waiting_grant`。受管 worker 从原有 Exchange 自动发现 v2/v3，核验模板、数据范围、预算和期限，对每条请求摘要派生授权，账本在 `worker/policy-ledger/policy_grants.sqlite`。同一请求重试不重复扣减。撤销的策略 ID 不能再导入。手工 `--grants` 独立有效，需要停机时另行停用。v4 分片租约在[调度器验收](../docs/research-workflow.md#增量研究快照统一-agent-cli-与并行算力闭环)中单独验证，未接入常驻 worker 的自动发现。

`sudo fertile status --json` 探测并输出 `capabilities`，`sudo fertile doctor` 另在临时隔离目录运行七项自检。核对 `gpu-capability-manifest.v1` 的验证模式、时间和设备。模拟或 CPU 验证不能证明真实 CUDA、远端授权或跨机吞吐。

`waiting_drive`、`waiting_grant` 表示尚缺授权。程序和工具按提交存放，`/var/lib/fertile/worker` 保留原角色配置、策略账本、任务和状态，升级绝不重置已有账本。用 `sudo fertile stop` 暂停，`sudo fertile start` 恢复开机自启。受管节点不需要再运行下方的手动初始化（手动角色亦可通过 `research_service.py grant-policy --home "$ROLE_HOME" --policy-file "$POLICY_GRANT_FILE"` 与 `revoke-policy --home "$ROLE_HOME" --policy-id "$POLICY_ID"` 管理同款策略授权）。

## 手动角色与非 root 部署

手动[角色入口](../scripts/research_service.py)默认关闭，安装、诊断、备份和恢复均不会启动研究或交易。操作前检查[数据政策](../docs/data-policy.md)与[分权决策](../docs/adr/ADR-008-research-service.md)。只在获准的研究账户中运行。不要向服务、日志、仓库或工单复制交易数据根、个人 Google 配置、实际授权、原始数据、标识或报告。

## 选择研究模式

同一套代码可以在同一台机器上只运行研究。初始化时的选择只作用于指定的私有 `--home`。使用 `--mode research` 后，`status` 中的角色为 `worker`，只领取开发分区的候选任务。它不能读取主收件箱或留出分区，也不能发布控制。机器没有永久角色，停用研究也会保留历史和已用额度。再次启用时使用原目录。

研究入口不会切换 `FERTILE_PROFILE`，不会启动或停用主管、Web、交易、采集和账户服务。运行研究不要求先启动业务服务。若机器已有其他工作，须按原有管理流程单独处理。即使暂时停了交易，共用机器仍需接入获准的健康信号。缺信号或授权时保持禁用。专门获准的发布、评价、观察进程使用独立配置 `--role`，不能与 `--mode` 同时传入。

## 选定目录与权限

只运行研究计算时只需研究用户和私有目录。若还承担发布与独立评价，建议在开发机使用两个独立的系统身份。每个运行身份各有自己的系统用户、持久私有目录、审批和凭据。操作系统必须拒绝它访问其他用户的状态和留出。命令行检查无法代替账户、挂载和服务端权限隔离。

| 角色 | 逐摘要许可用途 | research-in | research-out | 本机范围 |
| --- | --- | --- | --- | --- |
| publisher | publish、report | 读写 | 只读 | API 收件箱，已批准的开发输入 |
| worker | research | 只读 | 读写 | 独立状态根，无收件箱和留出 |
| evaluator | research、report、holdout、publish | 读写 | 读写 | 唯一持久揭示账本，独立留出，获准的本地投影或收件箱 |
| observer | report | 只读 | 只读 | 只读摘要，私有本地见证 |
| evaluator 加 `--observe-only` | research、report、holdout | 只读 | 读写 | 仍需生成最终回执，仅复核阶段禁止远端写入。该模式直接回写本地收件箱 |

以下变量只代表本机绝对路径。不要把真实值写入共享脚本。

- `CANDIDATE` 指向同版、经批准且只读的已展开构建。开发机用其 `runtime/venv/bin/python`、`bin/finance-api`、`finance/python` 和 `fertile/scripts`。初始化会固定实际路径和安装内容。发布目录、脚本、rclone 与解释器改变后停止接续。
- `FERTILE_RESEARCH_ROOT` 是 API 的研究根。`--registry` 传该父目录。首次安装会在新建的默认研究根中准备 `research-v2`。已有目录或自定义挂载请先按[存储边界](README.md#核心服务的目录与启动边界)预建或核实收件箱，由 API 身份持有，权限为 `0700`。普通发布者必须在同一收件箱访问边界，只向其提供这个子目录和受限开发输入。禁止挂载其他业务根。无写权限时不要给收件箱放宽权限。
- `DEVELOPMENT` 和 `HOLDOUT` 分别是对应角色的独立 `--source`，用已审批导出或投影准备。开发输入包含计划和开发分区。留出只提供给唯一评价者。普通发布者从未获得这一分区。
- `COORDINATION` 是发布者和分置评价者同机可打开的空目录，只用于目录锁。可由部署方预建为两者可读、不可写的本地目录。不要使用共享网络盘。
- `ROLE_HOME` 使用工作树、发布、数据、普通备份、云同步目录之外的空目录。下文所有操作都在对应身份下使用自己的变量值。默认 `state` 是私有 `--root`，包含锁、SQLite、见证、检查点、缓存和证据。可改传另一个预建空目录。目录权限 0700，文件 0600。只使用本地持久文件系统，不得有符号链接或文件硬链接。临时目录也要私有，不能通过 rclone 同步整个根。独立挂载的状态盘要将策略中的 `require_mount` 设为真。

## 安装与首次配置

先配置目录、角色、资源信号和审批，最后接入专用 rclone。使用 Linux x86_64、Git、Bash、curl、CA 证书、GNU 工具、tar、gzip、flock 和 cmp。各身份在同一审核提交的总仓执行。研究节点只初始化 Finance 子模块，无需递归检出、编译交易引擎、安装 Web 或管理员凭据。

```bash
umask 077
export FERTILE_ROOT="$HOME/fertile-research-tools"
bash scripts/dev.sh setup-research-node
source "$FERTILE_ROOT/research-node-env.sh"
bash scripts/dev.sh doctor research-node
```

安装从锁定的 Finance 依赖准备托管 Python、交易日历及其依赖和 rclone。安装仅访问软件源。裸 Python 缺日历时不能放宽交易保护。先检查锁定源码和 `doctor research-node`。最小节点的环境不包含 GPU、回测引擎或 Colab。

**只做研究计算**时，无须安装整栈或给机器指定固定身份。先选自己的目录与命令入口。

```bash
export ROLE_HOME="$HOME/study-worker"
SERVICE="$PWD/scripts/research_service.py"
```

共用机器在[接入获准的巡检信号](#在共用开发机接入现有巡检)后运行一次以下命令。已有同身份独立受信源时，按下节使用私有信号。

```bash
python3 -I -B "$SERVICE" init --home "$ROLE_HOME" --mode research \
  --signals "$SIGNALS" --signals-owner "$MONITOR_UID"
```

只有专用、无交易和其他业务、只处理获批且有到期时间的历史快照的主机才可改用以下命令。该选项仍需本地授权和专用交换配置。

```bash
python3 -I -B "$SERVICE" init --home "$ROLE_HOME" --mode research --offline-host
```

以上两种配置选其一。接下来按[一次性批准、连接和启停](#一次性批准连接和启停)核准每个请求、配置两个研究交换根并诊断。之后只需用同一个目录启停和查看状态。

```bash
python3 -I -B "$SERVICE" start --home "$ROLE_HOME"
python3 -I -B "$SERVICE" status --home "$ROLE_HOME"
python3 -I -B "$SERVICE" stop --home "$ROLE_HOME"
```

**另外承担发布或评价**时，由部署方提供上述只读构建、私有输入与对应访问边界。发布身份运行下面的命令。先[配置巡检导出器](#在共用开发机接入现有巡检)，按部署方提供的 `SIGNALS` 和 `MONITOR_UID` 接入。

```bash
export ROLE_HOME="$HOME/study-publisher"
SERVICE="$CANDIDATE/fertile/scripts/research_service.py"
python3 -I -B "$SERVICE" init --home "$ROLE_HOME" --role publisher \
  --release "$CANDIDATE" --registry "$FERTILE_RESEARCH_ROOT" \
  --source "$DEVELOPMENT" --signals "$SIGNALS" --signals-owner "$MONITOR_UID" --coordination "$COORDINATION"
```

开发机的**独立评价身份**使用同版构建并执行以下命令。该身份没有主收件箱访问权。

```bash
export ROLE_HOME="$HOME/study-evaluator"
SERVICE="$CANDIDATE/fertile/scripts/research_service.py"
python3 -I -B "$SERVICE" init --home "$ROLE_HOME" --role evaluator \
  --release "$CANDIDATE" --source "$HOLDOUT" --signals "$SIGNALS" --signals-owner "$MONITOR_UID" \
  --replica --coordination "$COORDINATION"
```

只读观察者使用最小环境，执行 `python3 -I -B "$SERVICE" init --home "$ROLE_HOME" --role observer`。不得分配输入或计算权限。无需向任何角色转交 Web、券商、通知、备份或市场日历服务的环境变量。

## 本地信号和准入

`init` 创建 `research-service.v1` 配置、私有状态、默认 `policy.json` 与空的 `grants` 目录，相同参数可重复。也可在初始化时用 `--policy`、`--grants`、`--drive-config` 指向互不嵌套的专有路径。初始化对实际状态目录持排他锁，写入归属后才完成配置。并发抢占同一卷会收到 `busy` 或 `state_not_empty`。若初始化中断，在原目录用完全相同的参数重试。服务只续写属于该配置且内容完全匹配或为已知前缀的暂存文件。`initialization_conflict` 表示暂存内容或已有配置不符，禁止覆盖或清空。发现归属不一致或已有其他历史，保留原卷并换用已核实的空目录。

策略使用 Finance `Policy` 格式。默认保护美股时段及前后 30 分钟，至少保留 2 GiB 空盘、1 GiB 内存，要求两次健康样本，样本最多 60 秒，单次 600 秒，每请求本地上限 16 次并限制本地输入、存储与 CPU 消耗。保留 GPU 关闭。策略可以进一步收紧。全局严格排他 `exclusive` 无所有权证明时保持受阻。

专用离线主机读取 Linux 内核 NTP 误差和 logind 整机空闲信号。授权及快照到期仍有约束。缺系统总线、未知空闲、时钟失步时不得假定可接单。共用开发机推荐接入下节巡检导出器。已有独立批准的同身份生产者也可仅指定 `--signals`，每次原子写入一个私有 `research-signals.v1` JSON 对象。

| 字段 | 来源与单位 |
| --- | --- |
| schema、observed | 固定格式名和原采集 UTC 秒。须在策略允许的时效内更新 |
| clock_error、feed_age_ms | 可信时钟误差上界秒、数据延迟毫秒 |
| user_active、protected | 主机用户活跃、交易或其他业务要求保护，布尔值 |
| fresh、authorized | 数据新鲜、准入批准，布尔值。任一否定即停止接单 |
| backlog、decision_ms | 积压时延、决策延迟，非负整数毫秒 |

服务独立检查路径、卷标和审批，实测本地落盘延迟，保留业务时间戳并累计数据时延。每轮和长操作中调用 Finance `measure` 更新 CPU、内存、交换和磁盘样本。监视器离线、信号过期、盘失联、时钟或负载异常就让出。手工续写健康时间会掩盖断流，禁止使用。没有可信业务生产者的共用机保持关闭。

### 在共用开发机接入现有巡检

在本机[巡检](../ops/monitoring.md)所在的运行身份下启动[只读导出器](../scripts/research_signal_export.py)。只支持已批准的开发机配置。巡检必须确认主管进程、Finance API、采集器和行情正常，明确报告实时决策、Gateway、账户进程均已禁用，且无 Paper 试验。未知状态一律拒绝。导出器不读交易数据库，不访问账户、Google 或外网。

部署方准备单独的读取组和空目录 `SIGNAL_DIR`。目录属主为巡检身份，属组仅包含获准研究读取者，权限 2750。无须把研究身份加入业务服务组。选用可跨重启使用且位于源码、发布、运行数据与备份之外的绝对路径。巡检用户持有私有文件 `SIGNAL_APPROVAL`，权限 0600。审批方签发 `research-monitor.v1` JSON 对象，字段恰为下表各项。缺失、撤销和过期均拒绝。

| 字段 | 含义 |
| --- | --- |
| schema、profile | 固定为 `research-monitor.v1`、`development` |
| authorized、expires_at | 明确批准的布尔值和到期 UTC 秒。无默认授权 |
| max_age | 允许的原始样本有效期，5 至 900 秒，必须覆盖采样周期。推荐 60 秒配 30 秒巡检 |
| max_feed_age_ms | 可接受的行情年龄上限，1,000 至 86,400,000 毫秒。由业务负责人按来源批准 |

使用经核验的实际发布路径。以下示例由巡检用户执行，`MONITOR_ROOT` 指向该用户现有的巡检实例。各变量只使用无空格及特殊字符的绝对路径。先验证单次导出，再运行同一命令加 `--follow`。

```bash
EXPORT="$CANDIDATE/fertile/scripts/research_signal_export.py"
SAMPLES="$MONITOR_ROOT/logs/healthwatch/samples.jsonl"
"$CANDIDATE/runtime/venv/bin/python" -I -B "$EXPORT" \
  --samples "$SAMPLES" --approval "$SIGNAL_APPROVAL" --output "$SIGNAL_DIR"
```

显式启用开机接续时，在巡检身份的用户管理器安装以下单元。非 systemd 主机用独立 supervisord 进程管理相同的前台命令，停用时先撤销许可，再停导出器。

```bash
umask 077
mkdir -p "$HOME/.config/systemd/user"
(
set -o noclobber
cat > "$HOME/.config/systemd/user/fertile-research-signals.service" <<EOF
[Unit]
Description=Approved healthwatch signal export
[Service]
ExecStart=/usr/bin/env -i PATH=/usr/bin:/bin $CANDIDATE/runtime/venv/bin/python -I -B $EXPORT --samples $SAMPLES --approval $SIGNAL_APPROVAL --output $SIGNAL_DIR --follow
UMask=0077
NoNewPrivileges=yes
Restart=on-failure
RestartSec=15s
StandardOutput=null
StandardError=null
[Install]
WantedBy=default.target
EOF
)
systemctl --user daemon-reload
systemctl --user enable --now fertile-research-signals.service
```

每 5 秒读取一次最新完整巡检记录，保留原始时间，读取 logind 空闲信号和内核时钟误差，过期按审批、巡检、行情三个期限中最早的一个判定。积压按巡检超过应有周期的延迟计算，决策延迟只在明确没有执行队列的开发配置中为零。导出器原子写入 `$SIGNAL_DIR/signals.json`，模式 0640，仅含 `research-signals.v2` 准入字段及 `valid_until`。撤权或源出错只发禁止标志与原因。停止服务用 `systemctl --user disable --now fertile-research-signals.service`。异常断流后原有效期不会延长。

原始 `valid_until` 随观测传给 Finance 的资源检查。任务许可、原始信号和测量时效中最早的截止时间同时约束监护进程。到期前尝试刷新，只有仍获准的新观测可延长运行。即使传输或采样卡住，监护进程也按本机单调时钟与 UTC 时间中先到的界限收束任务。被中断的请求仍可能已经到达远端，下一轮须先核对已有回执。

各获准身份使用 `SIGNALS="$SIGNAL_DIR/signals.json"` 和部署方核定的导出者 UID `MONITOR_UID`。只有这一项显式指定生产者的信号允许组读，读者核对目录、文件的属主、属组和权限。不要把原始日志或审批文件交给读取者。

## 一次性批准、连接和启停

1. 从 Web 的历史列表或同版 `scripts/research.py --release "$CANDIDATE" list "$REGISTRY"` 核对既有请求摘要。每个角色从审批方私下取得对应的 `study-grant.v2`，原子安装到 `$ROLE_HOME/grants/<请求摘要>.json`。上限 64 份。文件的 `request`、`snapshot`、`cohort`、`input`、`output` 必须与批准的计划、分区范围和两端目录一致。`expires_at` 必须覆盖请求有效期。`purposes` 恰为角色表中的用途，`sole_evaluator` 只给唯一评价者。`derive_non_display`、`retain_outputs`、`cross_device` 为真，`redistribute` 为假。OAuth 不授予任何研究许可。
2. 分别批准两处独立的专用 Drive 根，核对服务端 ACL 与目录身份，仅给表内权限。配置使用恰好两个 `type=drive` 的 remote，名为 `research-in` 和 `research-out`，不同 `root_folder_id`。只读端使用独立的 `drive.readonly` 授权，可写端使用符合目录访问需要的 `drive.file` 或 `drive`。不得复用拥有额外范围的身份。配置文字不能缩减既有令牌在服务端的权限。只在本机交互完成 OAuth，先授权再放置凭据，不接受计划传来的命令。`--mode research` 仅使用 `$ROLE_HOME/rclone.conf` 或显式 `--drive-config`，忽略环境里其他角色的配置。使用 `--role` 初始化时仍允许指定 `FINANCE_RESEARCH_DRIVE_CONFIG`，显式参数优先。
3. 在各身份下连接、核对并启用。下面的 `rclone config` 只在需要创建专用配置时运行。不要向自动化日志输出配置。

```bash
rclone --config "$ROLE_HOME/rclone.conf" config
python3 -I -B "$SERVICE" doctor --home "$ROLE_HOME"
python3 -I -B "$SERVICE" doctor --home "$ROLE_HOME" --online
python3 -I -B "$SERVICE" start --home "$ROLE_HOME"
python3 -I -B "$SERVICE" status --home "$ROLE_HOME"
```

离线诊断检查运行时、日历、信号、授权与 Drive 能力。业务授权否决时不得接入或发出远端挑战。`work_deferred` 指示允许连接但因活动或保护而延期的工作。挑战只用于验证读写能力，不能代替业务授权。

`doctor --online` 和 `start` 依次检查输入根和输出根。每个根先核对 `research-access-*.json` 列表的名称、文件 ID、大小等信息。列表中有零字节挑战就会报 `drive_probe`。列表通过且有挑战时，只选取按文件名字典序排列的第一份，按 ID 回读并核对内容与文件名是否匹配。抽中的内容损坏会报 `drive_probe`。未抽中的非空文件仍可能有内容错误，检查通过不能证明整个目录健康。没有挑战时只能证明列举请求成功。

在线诊断不会向远端写入挑战。仅在明确获准后执行 `start`。启动时每个允许写的根通过上述检查后，还会单独写入一个随机的 `research-access.v1` 挑战并按 ID 回读。后一个根检查失败时，前一个根可能已留下新挑战。启动不在只读根试写，不修改 ACL。只读端应在写端启动后再次核对已有对象。保留挑战供后续核验，按独立留存规则处理。

默认创建本用户的 systemd oneshot 和 timer。首次约 10 秒后运行，每轮退出后至少等 15 秒。重启后由用户管理器恢复。若需无人登录时运行，先让系统管理员为该专用账户批准并启用 linger，核对 `loginctl show-user "$USER" -p Linger`。非 systemd 环境将上述启动命令改为 `start --foreground`。首次成功启用后可在独立 supervisord 用户进程组中用绝对路径运行 `python3 -I -B "$SERVICE" run --home "$ROLE_HOME"` 开机接续。保护好守护器配置，不转交业务环境。进程异常可从原 `run` 恢复，显式 `stop` 则不会重新接单。

```bash
python3 -I -B "$SERVICE" stop --home "$ROLE_HOME"
python3 -I -B "$SERVICE" uninstall --home "$ROLE_HOME"
```

停用立即撤回本机接续意图，等待活动进程组结束。两层 Linux 监护进程共同持有活动锁。内层通过管道感知调度退出，外层在内层异常终止时接管已登记的进程组。任一层单独退出仍须完成清理和回收，停用成功后才能重新启用。收到 `shutdown_pending` 时保持禁用并检查进程，不能据此认定已经停机。卸载移除本工具生成且未被修改的用户单元。两者均保留审批、证据和私有状态，不替代取消研究或撤销服务端凭据。

定时器使用本账户的 `~/.config/systemd/user`。该目录所在的本地文件系统须支持 Linux `O_TMPFILE` 和硬链接，进程还需能访问自己的 `/proc/self/fd`。服务先在私有目录的 `units.json` 记录安装阶段、目标目录和单元身份，再逐个发布已同步到盘的完整文件。首次重载或启用失败、只写出一个单元、卸载过程中断时，保留原私有目录，在原系统账户和用户管理器恢复后重跑上面的 `stop` 和 `uninstall`。只有卸载成功才能认定定时器已清理。切换到前台接续前也要先完成卸载。不要删除安装记录或手动覆盖用户单元。

## 接续、复核和诊断

本节适用于已登记的历史任务。Web 和同版 CLI 只读核对历史。新课题见[研究任务入口](../docs/research-workflow.md#研究任务入口)。评价者只在私有镜像中按现有授权复现已发布、摘要一致且有效的声明和控制前缀，不向主收件箱写入。无需反复运行 `sync` 或 `worker`。发布者先执行 `sync --stops-only`，不等待评价投影或摘要锁。即使普通审批或数据源已移除，仍向正确交换区传播能连续核对的暂停、取消及降额。再轮转有效请求，发布获批的开发输入和清单、汇总进度及近七天周报。普通节点只执行 `worker --phase candidate --steps 1 --request`。每次执行由 Finance 记录支出和发件箱，上传后按 ID 回读。中断、租约过期或回执丢失后由下一轮对账。重复尝试计费，按实验身份去重，异文或重算分歧须人工复核。

若同一请求未送达的控制里既有降额或停止，又有恢复或调整优先级，停止扫描不能代发需要审批的指令，也不能跳过中间修订。其他请求独立的停止仍可送达。仅当发布者未指定 `--request` 的全局扫描退出码为 1，且回执恰为 `{"stops":"requires_publication","pending":N}` 时，才将这类请求留给普通轮转。`N` 是待授权发布的请求数，必须是正整数且不超过登记数。每个请求仍需通过原有审批、监控和重试检查。不得为清除待办而放宽权限或另起手工发布。

计算与评价节点在可写开库前只读核对账本的设备、文件身份、SQLite 结构及上次确认的历史。监护进程在每次执行前记录待核对状态，结束并收回子进程后确认新的计费、传输、复核和揭示历史。文件原地清空、换回旧内容或缺表都会阻塞接单。不要在该根上另起单次任务或手工编辑账本。该检查依赖本机私有目录和独立检查点均受保护，不能代替可信备份或防止多个存储同时回滚。

独立评价者以 `--phase holdout --source` 对冻结选择独立 CPU 复算全部候选，通过后才在持久账本中保留揭示记录并产生最终回执。随后在同版下以 `sync --verify --verify-existing` 复核该请求，显式传 `--registry` 父目录、`--root`、`--source`、`--drive-config`、`--policy`、`--health`、`--grant` 和 `--request`。缺最终回执不得完成。

分置时 `--replica` 仅按已获准清单和控制前缀构造评价者本地投影。该复核禁止重新发布计划和控制。验证摘要由原发布者按相同修订及证据复核后回写原收件箱，Web 按原请求查看进度及报告引用。原始报告留在评价者 `state/report-<摘要>.json`，周报保留本地证据。观察者以 `inspect --brief` 读取摘要，保存到自己的 `state/inspection-<请求摘要>.json`。无可信样本的区间显示未知。

已有独立核验报告的计划暂停或降额至零后，先前修订的摘要不能证明当前修订已核验。分置评价者仅在授权仍有效、同一计划的本地控制历史与远端前缀一致、冻结选择和最终回执都能重新确认时，才核对本地复算凭据、报告、计费、揭示和发件账本。核对成功后补齐控制前缀，按当前修订回写同一报告。此过程不领取新任务，不首次揭示留出，不增加计算或复核支出。取消、撤权、缺回执或凭据冲突时不复用结果。保留原记录并检查 `missing_final_receipt`、`audit_conflict`、`projection_conflict` 或授权状态，禁止用新根重算来补缺。

如评价者已获准在主收件箱边界运行，使用 `--registry "$FERTILE_RESEARCH_ROOT"` 代替 `--replica --coordination "$COORDINATION"`，普通发布端也省略 `--coordination`。只有直接模式可加 `--observe-only`。该选项仅限制复核阶段上传，评价 worker 仍需写结果。仅本地复核期间不要同时启用第二个主收件箱汇总进程。不得在两个主机共享 SQLite。

`status` 中的 `last_controls`、`last_success`、`next_attempt` 为 UTC 秒，`registered`、`approved`、`denied`、`outbox` 表示计划、批准、阻塞分类和待传数量。`sample_age_s`、`feed_age_ms` 反映观测时间与数据时延。未采样时没有有效读数。检查 `reason` 并依据下表处理。

发布者的 `pending_controls` 记录全局扫描报告的待办请求数。非零时核对 `denied`、`reason` 及 `next_attempt`。此时 `last_controls` 仍是上次完整确认停止控制的时间，首次完整确认前没有该字段。即使单项已成功发布，也要等全局扫描以退出码 0 返回 `{"stops":"synchronized"}`，才清零待办并刷新完整确认时间。若降额、暂停都已送达，仅剩恢复或调整优先级，扫描可正常完成。仍需核对普通授权发布后的修订和额度，不能从 `last_controls` 推断已恢复。

| 现象 | 排查与恢复 |
| --- | --- |
| incompatible_runtime、installation_changed | 旧引擎无分阶段、停止或仅复核能力。停止并切换到同版获审构建，禁止回退到无阶段 worker |
| restart_required | 已加载的计算代码与磁盘内容不再一致。即使本轮没有领取、仍有待发记录或只复核原报告，也按故障退避。先用原 `--home` 停稳角色，保留账本与待发记录，核实受信任的同版整包后再启动。只把文件改回原样不能恢复已失效的进程 |
| unresolved_mean | 事件收益均值在协议限定的精度与资源内无法确定。保留原始输入版本、请求、失败尝试和待发记录，暂停该请求，交给研究负责人复核。不得用零或近似值代填、追加额度、删除支出或重开留出 |
| worker_interrupted、runtime_contract | 工作或同步回执不符合预期。核对同版命令、进程退出状态及本地发件记录。状态只列固定的故障分类，不转存外部错误文本 |
| stop_unconfirmed | 停止扫描回执、待办数或退出码不符。轮转已阻断。核对同版命令、控制修订与交换区记录，保留现有状态等待复验 |
| missing_grant、grant_binding、grant_scope、grant_expired | 核准请求、快照、用途、审批期和两个远端。其余获批请求可继续轮转 |
| drive_scope、drive_probe、drive_changed | 核对独立令牌和两处 ACL，修复后在原根验收，不得清空本地见证 |
| signals_missing、signals_stale、clock_error、protection、user_active、pressure、load、disk | 检查可信来源、时钟、挂载与资源。等连续健康样本，禁止补造数据 |
| blocked、conflict、review、budget | 检查额度、排他要求、租约、版本与证据。保留全部原件，不增加计算权限 |
| warming、observing、sample_cadence | 健康预热独立于失败退避。窗口短于连续定时器采样需要时，在本轮补采有界样本。确保 `max_sample_age` 至少为 5 秒且大于两倍的额外样本数，生产者必须及时刷新原始时间 |
| user_systemd_unavailable、uninstall_timer_first | 确认原用户管理器可用，重新停用并卸载，成功后再显式选择启动方式。仅看到 `enabled=false` 不能证明安装清理完成 |
| unit_conflict、unit_directory | 核对系统账户、原目录、文件身份和内容。已有同名单元、替换文件、外部修改或额外覆盖设置都需要人工核查，不能强行接管或清除 |
| waiting、idle、offline、operation_timeout | 同一请求退避最长 900 秒，其他请求按队列轮换。发布者仍优先检查停止控制 |
| backup_in_progress、backup_source_changed | 保留原目录和暂存文件，按下节同参重试。源历史已变化时保持停机，核对前序历史 |
| busy | 有进程仍在占用角色、状态卷、检查点或协调目录。检查同一 `--coordination` 的发布者和评价者是否均已停稳，退出后按原参数重试，不要删锁或清空历史 |
| account_unsealed | 仍有未确认支出。先停用，在原角色执行下节的对账 |
| account_missing、account_changed、audit_conflict、registry_missing | 账本、发件证据或主收件箱缺失或不一致。保留原件，不能删标记、重建库或回滚额度 |
| reconciliation_required、checkpoint_mismatch、restored_history_changed、control_conflict、exposure_conflict | 保持禁用，核对独立备份、远端修订和揭示历史 |
| witness_unavailable、witness_incomplete | 已绑定的交换见证目录丢失、无法枚举，或见证和清单不完整。停机核对原挂载、目录权限及最新可信冷备，禁止新建空目录或删除见证来恢复运行 |
| sealed_history_changed | 已封存原件、登记、控制或账目缺失或改变。保持停机，核对原卷、见证和独立检查点。不要覆盖上次快照或把旧备份当作当前状态 |
| history_unavailable | 无法独占需要核验的库。停稳共用收件箱或协调目录的进程，核实原挂载及原有权限后再重试，不要放宽权限 |
| backup_source_changed | 中断后原卷、数据库文件身份、完整记录或其他源文件发生变化。暂停同参重试，保留意向和所有副本，由负责人对账 |
| backup_history_required | 旧版待提交记录缺少原卷或数据库依据。保留原件，不能用现库重建原始意向 |
| checkpoint_history_required | 清单中有数据库却没有可核对的历史摘要。保持停机，按下文旧清单处置，禁止用现库补签 |

## 原机记账中断后恢复

`status` 中的 `accounting_pending` 表示本次计算或复核尚未确认本地支出。操作尚在运行时，等待该轮结束。断电或全部进程退出后，已启用的角色在开机接续时持角色、活动、状态卷及适用的独立检查点锁，核对保管资格、卷、账本身份和完整历史。尚未新增支出，或本次结果摘要已经持久化且与当前账本完全吻合时，允许完成同一事务。`doctor`、`start` 和停机冷备也执行该检查。首次空账本写入身份时中断，下一次准入只会为仍为空且与已写摘要一致的账本续写卷见证。没有角色会因此自动获得新权限。

**写入方式和历史预算**

每次计算和复核各有一条原始时限预留。冷备和接续核对预留、计费行和已封存前缀，复核投递时还比对领取事件的时限。缺测沿用首次预留，调整当前策略不会重算旧账。旧库缺少预留或绑定不符时保留原卷、独立检查点和原版本工具，停机核查。不可手填时限或清空旧账。

只有已核实、无待处理意向的空闲账本，才允许在状态锁内由 SQLite 从 WAL 切换为 DELETE，复查原身份和完整摘要后再登记 `research-accounting.v3` 意向。冷备副本和原根均按此约束接续。遇到其他连接占用时停稳再试。已有 v2 中断若缺少已确认结果且有新增投递，不能证明原写入方式，保持待核对。等待、整理 WAL 或修改文件时间均不能补充送达证据。

启用前在远端检查、计时器安装和冷备历史核查后重读授权。授权撤销或失效时保持停用，核对授权和信号后重新启动。定时器即使已安装也不能凭安装记录开始计算。

**未提交的写入留下回滚日志时**

若记账意向 `accounting.json` 和 `charges.sqlite-journal` 同时存在，保留两者和原卷。不要删日志、复制正在写入的库、改时间或用读写工具试开。普通查询和 `status` 不会为恢复而改写账本。原角色的 `doctor`、`start`、已启用的 `tick`、停机 `backup` 和获准的停机 `reconcile` 共用下列核对步骤。

1. 核实角色、交换区、原卷、账户及数据库文件身份、锁和检查点持有权。由 SQLite 识别未完成的回滚。仍有写入者时保持待核对，先停稳仍在操作同一根的进程。
2. 若确需回滚，先在私有意向中原子记录 `rollback_through`。它是核验投递与过期的最晚秒数，取原截止、回滚前账本修改时间、当前时间和已记上限中的最早值。它只能收紧，须为正整数且不得晚于原截止。SQLite 回滚未提交的写入后，仍须验证完整的已提交状态和原账目摘要。
3. 写入上限后或完成回滚后再次断电，用原角色、原工具和原参数接续。旧意向缺乏原始写入依据时保持停机，不得用新时间补记。字段无效、持有权丢失、文件身份或证据不符时保持停机，核对原件，不得修改意向、推迟截止或重算。

若实际账本已有新增记录但确认摘要还未提交，保留状态卷、角色目录、见证和检查点。在原身份、原目录、同版工具中执行以下命令。先确认 `stop` 成功。检查原任务、留出及交换区的批准仍然有效，再开始对账。

```bash
python3 -I -B "$SERVICE" stop --home "$ROLE_HOME"
python3 -I -B "$SERVICE" reconcile --home "$ROLE_HOME"
python3 -I -B "$SERVICE" status --home "$ROLE_HOME"
```

对账只读核验账本与远端证据，保留新增的本地见证、已发生但尚未上传的尝试和待发记录。不会领取、揭示、上传或启用角色。对账前后都核验已确认历史、请求与权限，按每次领取核对计费，确认投递内容、控制修订及揭示史。

若远端写入后丢失回执，重试投递期间本机又在提交记账结果前中断，仍按以上步骤停机对账。服务从本次请求原本第一条待发记录开始，按顺序还原原投递摘要。核对本轮起止时限、原最早重试时间、账本写入时间和当前时间，不能靠事后等待补足租期或退避证据。逐条按名称和文件 ID 核对远端记录。

- 已送达的记录须读回完全相同的原文。丢失回执后，即使远端早已有原文，Finance 也只会在队首退避结束后回读。核对中断轮次时，本轮开始和原队首最早重试时间均不得晚于本轮写账上限。恰好到点可继续核验，早一秒也不能补签。同一请求有多条记录时，后续记录不能绕过队首。接受记录的送达还须对应同一次本地待接受支出。
- 投递可以在连续送达后再次离线。对已有的待发队列，只允许队首尚未送达的一项增加一次失败，后续项不能越过它。Finance 从发送开始时刻计算退避，延迟从 2 秒开始，按累计失败次数翻倍，最长 3600 秒。即使远端已存在相同原文，本地仍保留待发和退避状态，待明确恢复运行后由 Finance 回读确认。
- 一轮新计算也可能在让出时再次投递。只有同一笔新领取和支出、按顺序链接的事件和对应结果能证明这条路径。续租、结果或检查点投递失败后，计算端写入让出事件。完成事件投递失败后则写入过期事件。此时若首轮退避已到，Finance 可以再次处理原队首。再次送达时保留第一次的失败记录。再次失败时，账本只留最后一次重试时间，对账须核实事件时刻和写账窗口足以容纳首次 2 秒退避，且第二次失败按 4 秒退避。后续项若未发出或再次遇到传输失败，保留实际待发顺序。停机核对本身不会触发重试。
- 若接受记录从待发变为过期，须核对同一尝试的领取、续租、计算和接受事件链。只有在上次写账前控制已使该尝试失效，或请求、最近一次实际租约已到期，且远端没有接受原文时，才能保留配对的过期状态。过期不算送达，已用费用不退。若远端已有原文，应由 Finance 优先回读，不能直接认定过期。

跳过待发项、回退既有送达、改变其他请求、支出不符、退避次数或时间无据、缺失已送达的原文及异文均阻断。保留原机、原挂载与时间证据，不要复制、回填或修改账本。

成功后 `accounting_pending` 与 `enabled` 均为假，另行明确 `start` 才能恢复。对账本身中断时，在停机状态重跑同一命令。若历史已变化、证据缺失、揭示冲突或原机不再持有有效检查点，保持隔离并交负责人核查，禁止删除待核对记录或把旧冷备当作最新支出。

## 专用冷备、恢复和回退

[通用备份](../ops/backup.md)排除收件箱。先传播暂停或取消，核对所有租约和待传事件，停止本角色及所有会写入相关收件箱或状态的进程。各角色分别备份。快照和独立检查点的父目录须预建为私有目录，位于不同的受保护存储，均不能位于角色目录、输入、发行、凭据或源码下。远离机器保存时另作获批加密。专用快照本身包含敏感历史。

即使分置评价者的投影尚未创建，也须在冷备、恢复及对账前停稳共用同一 `--coordination` 的发布者与评价者。逐个执行 `stop` 并确认成功，不能仅凭 `status` 显示禁用判断传输已结束。对账完成后先单独启动获准的接替评价者，确认它已启用并取得独立检查点的运行资格，再启动仍需运行的发布者。原评价者保持停机。如果在等待候选期间临时恢复了发布者，交接前须再次停稳它。

交接中的 `busy` 会阻止接替者取得运行资格。确认共享目录的其他写入者都已退出，再用相同参数重试。已启用的常驻角色在普通发布轮次遇到协调锁冲突时保留启用状态。首次冲突退避 15 秒，到期后重新核验权限并轮转。同一请求连续失败时退避最长 900 秒。若长时间不恢复，核查协调目录占用情况，不要删除锁或启动第二个副本。

```bash
python3 -I -B "$SERVICE" backup --home "$ROLE_HOME" \
  --snapshot "$NEW_SNAPSHOT" --checkpoint "$LATEST_CHECKPOINT"
```

`research-history.v1` 使用 SQLite 自身备份接口、完整性检查以及文件摘要。包括收件箱、修订、进度、发件箱、审计、揭示、观测、交换见证及报告。排除凭据、授权、原始分区、锁和临时缓存。每次选择新快照路径，持续使用同一可信检查点。独立保存最新点，禁止用历史副本替换它。

私有状态根已有 `exchange.id` 时，冷备必须能完整列出同根的 `witness/`。清单中的 `witness_files` 是受独立检查点保护的文件数。零表示已核实目录为空，`null` 表示尚未绑定交换区。按名称直接读验的控制原件即使还没有 `.seen` 也须保留。只有 `.seen` 而找不到对应原件时停止备份。写前意向 `v2-intent-*.json` 也按原字节保存，它不能证明控制已送达。不得根据意向推断暂停、恢复或降额已生效。

封存和恢复时，角色在私有 `$ROLE_HOME/checkpoint-history.json` 保留最近一份 `history.json` 的原字节，权限 0600。其摘要必须匹配独立检查点。重新启用前、停机对账和再次备份时逐名核实已封存的交换标识、见证原件、写前意向、列表记录、报告、复核记录和周报。已知文件少一对、只余空目录、同数换名或等长改写都会阻断。原根和已启用过的接替根允许增加见证、更新测量和按原流程写入收件箱及账本。恢复副本首次启用前仍需核对外部清单、全部原件、数据库和旁文件。原根无需持续挂载备份卷。

清单的 `database_history` 绑定了每个数据库的结构和当时已经存在的记录。原角色无需持续挂载快照卷，也能按独立检查点核验本机清单。启用和重新封存前，服务先取得协调目录和角色状态锁，再对已有库保留 SQLite 写事务直至检查点提交。只核验已有数据库，不用空库填补缺失历史。即使两库位于不同卷，也必须同时核对。

- 主收件箱和独立评价投影核对全部既有登记、规范文本和控制修订。即使尚未送达，暂停、取消及降额也不得丢失。允许新登记、按序追加控制、刷新进度及 SQLite 日志整理。
- 工作者和评价者逐项核对支出、复核、输入流量、揭示、首次观察和发件箱内容。待发项可以依原证据重试和结清，不允许撤回终态、清零退避或更换原文。只换回旧库，或将 `account.json` 和库同时换回早期版本，都不能抹掉已封存的支出。
- 旧清单包含数据库但缺少上述历史摘要时，服务拒绝自动启用、续备和接替。保留原工具、原卷及旁文件、旧快照、检查点和中断记录。由获准负责人在隔离环境用原配套版本只读核验最后可信点及其后的全部登记、控制、计费、揭示及投递记录。确认完整历史并另行批准恢复方案前保持停机，不能用当前卷重写旧清单、替换检查点或以新身份接单。没有数据库的旧清单仍按交换见证规则核验。

若写本机清单时中断，保留现场，按原参数重试待完成的 `backup` 或 `restore`。已有绑定却缺少该清单、清单与检查点不符或旧工具只留下绑定时，停止接续，核实原卷及最新检查点。只有仍具恢复资格且原件完备的冷备才可恢复到新根。已经启用过的节点须核清此后的支出和揭示史，不能自行补写清单、删除绑定、移用其他节点的副本或强制降版。

若 `exchange.id` 丢失，即使 `witness/` 也不见了，剩余的 `charges.sqlite`、其 `-wal`、`-shm` 或 `-journal` 旁文件，以及按摘要命名的 `verified-`、`replayed-` 或 `report-` 记录，任一项都表明已有交换历史。此时冷备报 `witness_incomplete`，不会替换原可信检查点。旧清单缺少交换绑定却带有这些记录时也拒绝恢复。停机查找原挂载和完整证据，不要删除剩余文件或尝试新绑定。首次绑定前可以已有收件箱、测量、周报、预置输入或初始化中断留下的空见证目录。仅有预置输入和空目录时没有可冷备的历史。

**中断后如何重试**

服务先确认停机、原卷身份、目录权限及账户标记。持有状态和协调锁后，通过 SQLite 取得现有数据库的写事务，允许引擎回滚 DELETE 模式下未提交的修改，再核对账户和逻辑记录。没有写事务的旧查询连接也应先关闭。禁止手工删除日志或复制正在写入的 SQLite 文件。

服务在发布前写入私有的 `backup.json`，其中记录来源核验方式 `research-source.v2`、原卷和库文件身份、其他源文件的摘要、前序检查点、暂存目录、目标路径和待提交清单的摘要。`status` 的 `backup_in_progress` 为真时，用原 `--home`、`--snapshot` 和 `--checkpoint` 重跑同一条 `backup`，即使快照目录已出现也不要改名或删除。服务持锁复核源历史、归属、快照和前序检查点后继续提交。中断期间不能启用或另存一份。若未收到回执而待提交状态已解除，核对目标清单摘要与独立检查点是否一致，禁止覆盖原目标。

同一事务必须对应同一批已提交记录。控制器同时保留收件箱与计费库的写事务，逐字节核实快照，再将各原库与快照逐表逐行比较。检查范围包括结构、登记及控制、进度摘要、发件状态、揭示、缓存和 SQLite 的自增序号等。内容相同的普通查询、日志整理或日志模式切换不妨碍续做。正常运行中可更新的进度或缓存，在**同一冷备事务中**也不能改变。同内容的新库文件不能代替原件。

出现 `backup_source_changed`、`backup_history_required` 或 `archive_integrity` 时，保持原角色和接替角色停机。封存原挂载、数据库及旁文件、见证、备份意向、暂存及目标快照和独立点，禁止删除 `backup.json`、重写检查点、覆盖数据库或改用新目标绕过待办。

1. 由获准负责人在隔离副本核对意向、原卷身份和快照字节，定位独立点是否已经推进。首备尚无独立点时没有可自动接替的恢复点。缺少待提交依据的旧版意向无法自动升级。
2. 如属错误挂载，在停机状态找回完整的原卷，确认期间未发生其他业务写入，再用同一组参数重试。若已提交的内容确有变化，逐项对账最新登记、控制、发件、费用和揭示，包括尚未送达的停止指令。保留新旧两份历史，不能把账本回退到意向中的旧记录。
3. 只在核实最新有效检查点、恢复资格和全部后续业务并获准采用独立恢复方案后接替。任何证据不足时保持隔离，不得以旧快照重算或重新揭示。

**重新启用会使上一次冷备失去恢复资格。** 可信检查点必须持续可用，原角色或恢复副本中只有一个可取得继续运行的资格。在产生新支出前将该资格写入检查点，防止隔离期间的本地尝试在恢复后被退还。若要再次允许冷恢复，先停用目前获准的角色，用同一个检查点和新目标重做冷备。已运行后遗失本机账本时，旧冷备仅可用于调查，须独立找回未计入的支出与揭示史，不能擅自清空检查点。

在同角色的全新空目录重新执行 `init`，准备相同交换区和独立审批，不启动服务。旧评价账户必须已停机且不会自动重启，不能并行启用恢复副本。原收件箱仍存在时严禁覆盖。

对于数据库证据完整或没有数据库的清单，仍逐一核对已列出的见证原件及摘要。旧清单只有交换绑定、没有见证文件且没有明确的空目录记录时，无法确认目录原先是否为空。保持原角色停机，在确认原挂载、账本和见证完整后，从该原根用同一可信检查点和新快照路径重新备份。无法找回完整原根时保持隔离并交负责人核查。禁止补写旧清单或更改检查点。

```bash
python3 -I -B "$SERVICE" restore --home "$NEW_ROLE_HOME" \
  --snapshot "$NEW_SNAPSHOT" --checkpoint "$LATEST_CHECKPOINT"
python3 -I -B "$SERVICE" reconcile --home "$NEW_ROLE_HOME"
python3 -I -B "$SERVICE" status --home "$NEW_ROLE_HOME"
```

只有核过检查点、清单、原件和目标状态的 `restore` 才会为已确认的空见证建立权限 0700 的目录。未绑定交换区的新根不会因此初始化交换区。恢复中断后用同一快照和检查点重试，等待对账的副本仍不能接单。对账前后和首次启用前再次核对见证。此时目录缺失或原件更改会阻断接续。

发布者写入控制时若确认中断，先停稳原角色和接替角色，核对原收件箱、写前意向及交换区的同一修订。若控制已送达但暂不可见，等原件重新可读后，在接替角色重跑同一条 `reconcile`。对账只读远端，不会补发控制。若确认未送达且主收件箱修订超前，接替角色须继续停机，保留阻塞标记。确认原根完整、仍持有最新接续资格且没有其他写者后，才可在原根按正常审批和监控流程启用发布者。逐项确认修订和额度已送达，再停稳原角色，使用同一可信检查点和新路径重新冷备，在全新目录恢复。原根缺失、送达情况不明或资格冲突时交负责人核查。禁止根据写前意向直接发送恢复或优先级指令。

尚无候选或已经暂停时，分置评价者可能尚未创建投影。只有可信清单原本没有该库且没有既往复核记录时，才按空控制前缀对账。恢复仍核对账本、交换见证、远端修订与揭示，直到第一次复核才创建投影。清单列出的投影、主收件箱及已绑定账本均不得缺失。接替节点需从获批的本机监控重新取得健康信号。观测时间早于快照末次记录时会报告 `stale`，应等待新观测，禁止改写旧时间戳。

恢复中断可用同一最新快照继续，存在不一致时拒绝覆盖。对账前后持锁复验最新独立检查点、原始清单、文件身份和 SQLite 旁文件，读取交换区核对授权、见证、控制、结果、发件与揭示。对账前逐一核准任务授权和相应角色的业务许可，拒绝时不读取远端。读取期间和解除阻塞前再次核准，撤权后保留待对账状态，恢复许可再运行同一条 `reconcile`。丢失、替换或不一致时保留阻塞标记。对账完成前及恢复副本首次启用前，保留原快照与独立检查点可读。缺失最新历史、过期授权或检测到别的修订时保留停机状态，交数据负责人复核并取回最新记录，禁止删除阻塞标记。对账成功仍需明确 `start`。回退先停止并卸载调度，再按原批准边界恢复同版本工具。没有匹配的引擎时保留历史和单次诊断，等待兼容版本。无热升级或自动改写旧账本。

## 合成验收

```bash
bash tests/research-node-setup.sh
python3 -I -B tests/research_service_test.py
python3 -I -B tests/research_service_acceptance.py --release "$CANDIDATE"
```

服务测试使用本机 Finance 生成的合成计划和对应工作程序验证接受事件重试。若原件已送达且字节一致，只确认原件。没有回执时先核对工作程序和控制修订，版本不符或仍有未确认的控制意向时，账本、待发记录和远端内容都应保持不变。确认后再按实际续租和暂停时点检查是否过期。

本地传输替身在输入和输出目录之外同卷私有暂存，写完后用硬链接一次发布。目录列表和按 ID 读回都看不到暂存件。同名并发写入保留先发布的原件，中断后的首次重传可以补齐未发布文件。验收分别放入零字节挑战和按文件名抽中的内容错误挑战，评价者均应报 `drive_probe`，保持停用且不产生支出或揭示。验收进程意外退出时按角色和步骤核对退出码、标准输出和错误输出的字节数、已知状态及原因码。未知内容只标明类别，不打印原文，也不得根据空回执猜测原因。

最后一项要求集成后具备上述能力的同版候选。使用一次登记、多进程、独立空根、真实 Rust 和 CPU、合成保护分区和本地 rclone 替身。核对同机研究模式和专用信号、丢回执后重试、父进程中断、停机确认本地新增支出、共享目录占锁时拒绝备份和恢复、候选前及暂停后的评价者恢复、信号到期、账本原地截断、候选接续、独立揭示、回写、只读回读、冷恢复、撤权时拒绝对账、不同节点的支出归属及慢速汇总与撤权后的取消。其他跨仓浏览器与 Finance 并发故障测试见[整体验收](../docs/distributed-research.md)。合成结果不证明真机 ACL、Google 可用性或真实输入有效。
