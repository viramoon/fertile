# 单进程热升级与本机接口

从已验证的完整 fertile 制品中选择一个服务换版。其余进程沿用自己的版本，采集器在 finance API、web 或 projector 换版期间继续运行。读者先检查候选的就绪和游标，再切换。finance API 和 web 使用临时环回端口启动候选，最终在原服务入口更换进程，入口可能短暂不可用。

升级可选择单进程热切换，也可在维护窗口按[受监管启停与手动排空](../ops/ruler-runbook.md#受监管启停与手动排空)切换整栈。后者在停 worker 前暂停提交并确认队列、租约及引擎进程均已排空。

## 已登记生产机

管理员在生产机的任意目录运行下列命令。先核对计划，确认目标和可用性影响后再执行升级。在线、离线和源码的信任要求见[安装与升级](installation.md#升级故障恢复和回滚)。操作期间保持配置、交易授权和数据卷不变。先核对外部备份及回退条件。

```sh
sudo fertile upgrade --dry-run
sudo fertile upgrade
sudo fertile upgrade-status
sudo fertile doctor
sudo fertile status --json
```

默认模式和 `sudo fertile upgrade --hot` 只允许可核验的逐服务交接。预演中 `maintenance_reasons` 列出已知阻断项，尚未取得的制品、实际部署和现场核对均标为待验证。缺少逐服务摘要的早期版本、迁移、平台或服务契约改变时停止。需要停机时另选维护窗口执行 `sudo fertile upgrade --maintenance --dry-run`，确认后用 `sudo fertile upgrade --maintenance`。维护会停止整栈并暂停采集，仍要验证来源、交易安全、排空、快照和数据库兼容性。

当前自动交接范围为内置 stable replay、本机数据库和受管 systemd 单元。控制器会检查交易与策略开关、研究调度、生产采集设置、写入者和服务指针。额外来源、已配置的双通道交易、外置存储、自定义 collector 等缺少完整交接证据时会阻断。不要删除配置、授权或账本绕过检查。实际 IBKR、ThetaData、Databento 接入及外部进程需按各自授权和运维手册核对，回放凭证无法证明这些来源的连续性。

### 服务交接与中断

1. 旧控制器验证并交给受信目标控制器。后者在两把锁内重验两版制品、进程、运行参数、SQLx 迁移台账和磁盘，比较可执行文件、静态资源、解释器、Wheel、运行依赖和脚本摘要。受管 hook 随控制器提供，应用逻辑以服务账户运行。只有计划中的相应 unit 能收到控制器的启停指令，无需指定 hook 路径。
2. 需要更换回测 worker 时，先等待两棵任务队列排空，再在现有 SQLite 库上锁住写入，复核任务、租约和执行锁。旧进程释放生命周期锁后才能启动新进程。核实新进程加载目标模块并持有锁后才恢复接单。期间提交可能等待或返回繁忙，请先核对任务编号及状态。
3. Finance API 和 Web 各自在临时环回端口预热，确认监听归属、live、ready 和持久水位后，回收临时进程并由 systemd 优雅停止原进程。原子替换逐服务指针，凭一次性许可启动新进程，复核固定端口和实际可执行文件。静态资源目录与 Web 进程一起选定。固定端口重绑有短暂不可用窗口，现有 WebSocket 可能断开，Web 更换后内存会话失效。持有者须重新登录、刷新页面并按[实际访问入口复验 WebSocket](../ops/ruler-runbook.md#websocket-入口核对)。
4. 只换读者或离线工具时保留回放采集器，核对 PID、启动时刻及系统启动标识。需更换回放源进程时，先核对订阅、状态目录和两把写锁，等待旧进程确认停止、缓冲归零且释放全部写锁后才启动新写者。按每个标的复核水位推进和实际 Parquet 分钟记录，检查重复和缺失。等待下一条记录可能需要一分钟。只报告已核对窗口，未知或未补齐的缺口不能判为成功。
5. 全部就绪后更新下次启动所用的 systemd 单元与 `current`，清理本事务的临时指针，复查存活进程、数据库与采集后再提交。保留仍在使用的版本目录。`upgrade-status` 中 `selected` 是下次启动选择，`running` 是能核实的实际版本，字节相同的未重启进程可以仍来自原目录。未知值或 `incomplete` 需要排查。查看 `pending`、`phase`、`restarts` 和 `collection`，其中 `missing` 为空表示连续性尚未证明。

预热失败且未停进程时，控制器复核原服务并结束可安全中止的事务。切换途中失败时保留双版本、逐服务日志和 `/usr/local/lib/fertile/state/pending.json`，阻止开机自动拉起混合服务。先检查 `sudo fertile upgrade-status`，排除故障后使用 `sudo fertile recover` 恢复同一事务，入口损坏时使用 `sudo fertile-recover`。恢复会核对实际归属，补完兼容的交接并重新检验持久记录。发生重启会另记事实。禁止手调 unit、清除事务、删锁或重写指针。

需要回退时先运行 `sudo fertile rollback --dry-run`。仅在确认业务数据兼容并安排停机后执行 `sudo fertile rollback`。新增业务写入、迁移不可逆或无法核实时保留两版数据，按[隔离恢复与对账](../ops/ruler-runbook.md#从升级前快照回滚并切回新版)操作，不得直接覆盖。下文的手写 hook 示例供原有非受管部署和隔离演练使用，已登记生产机使用上述统一入口。

## 宿主与持久目录

[进程清单](services.yaml) 提供命令、启用条件、启动依赖、健康检查、卷用途和限额。普通服务器通过 systemd 安装。容器使用 `scripts/fertile container` 以 tini 启动前台 supervisord，云盒子也可直接使用 supervisord。两种守护器使用同一个实例根，部署账户应能操作所选进程。systemd 热升级还需对目标 `fertile-*.service` 的启停权限。核心端口、容器入口和安装步骤见[普通服务器部署指南](linux-server.md)。

| 路径 | 用途 |
| --- | --- |
| `releases/{sha}` | 只读发布制品，每批包含锁定的三个组件及对应的前端产物。`current` 或已安装的 systemd 记录提供整栈基准。 |
| `config/service-releases.json` | 控制器写入单进程发布指针，作用域为记录的基准提交。重启服务时读取与该基准匹配的指针。保留此文件时，再次选择相同基准提交会重新应用相应指针。 |
| 实例数据根 | collector 写获准持久化的源记录，projector 消费已提交记录并更新投影及游标，finance API 读取业务数据与投影，回测 worker 和 API 共用持久队列。 |
| `data/postgres` 与 `run/postgres` | 本机 PostgreSQL 的数据与 Unix socket。web 及 notifier 使用同一个 web 库。 |
| `logs/` 与 `run/` | supervisord 日志和 socket、守护状态及互斥锁。`run/handoff-start/` 中的一次性许可由当前控制进程发放，仅供对应服务和发布启动一次。systemd 日志由 journal 保管。 |
| `state/hot-upgrade/` | 热升级事务，记录步骤、已验证证据和 collector 交接缺口。保留在实例持久盘。 |

持久目录应在源码树外。清单中的卷用途供部署挂载和权限核对。默认优雅退出宽限为 30 秒，回测和 projector 为 60 秒，notifier 为 75 秒。核心 HTTP 进程的文件描述符限额为 4096，回测 worker 为 8192。容器终止宽限应容纳进程顺序停止所需的时间。systemd 与 supervisord 的就绪和限额以清单及各自渲染结果为准。[数据发布政策](../docs/data-policy.md)

| 进程 | 启用与交接 |
| --- | --- |
| `finance-api`、`web` | 环回 HTTP 读者候选检查 live、ready 和运行时兼容性。web 候选使用本次发布的静态制品。 |
| `finance-collector` | 从实例配置选择 `ib` 或 `replay`。IBKR 使用实例配置的 paper 或 live 只读模式，切换中维持单一订阅拥有者。 |
| `finance-collector-binance` | 独立行情源的部署模板，默认关闭。finance 制品为 `bin/finance-binance`，`cloudbox` 和 `stable` 配置均为 `enabled: false`。 |
| `finance-collector-hyperliquid` | 独立公共行情进程，默认关闭。发布含 `bin/finance-hyperliquid` 时，可用 `FERTILE_ENABLE_FINANCE_HYPERLIQUID=1` 和实例 `config/hyperliquid.yaml` 启用。开启落盘时，交接须保持每个产品只有一个 WAL 写者。首次部署带该制品的 systemd 发布时，重新安装 unit 以加入此服务。 [配置](../docs/configuration.md#finance-独立程序参数) |
| `finance-projector` | F3 制品带 `fertile_finance.market_projector` 和 `bin/finance-market-wal` 时，可用 `FERTILE_ENABLE_FINANCE_PROJECTOR=1` 显式启用。使用 WAL 水位与投影游标判断就绪，活动投影的发布权只交给一个进程。 |
| `finance-backtest-worker` | 现有 launcher 接入所选发布的 F13 worker 及同一发布的 `finance-strategy`。worker 启动时创建 SQLite `job_leases`，租约默认 15 秒。升级先排空并停止旧 worker，再启动新版。 |
| `finance-backtest-worker-f13`、`finance-live-decision` | 独立模板均默认关闭。启动 `finance/scripts/finance-decision` 需要已获准计算和留存的 `--plan`、`--replay` 及绝对数据根。决策进程无端口，输出到本地 `finance-state/decisions/decisions.sqlite3`。 |
| `web-notifier` | W3 进程，以 `FERTILE_ENABLE_WEB_NOTIFIER=1` 显式开启。制品需带 `bin/web-notifier`。依赖同一目标库完成 `web migrate`、系统 CA、Linux `/proc` 与支持 SMTP/SMTPS 的 `/usr/bin/curl`。无监听端口，投递状态留在 outbox。 |

回退到尚未识别 Hyperliquid 启用开关的控制器前，从该实例的 `config/runtime.env` 移除 `FERTILE_ENABLE_FINANCE_HYPERLIQUID`。旧控制器会拒绝未知的配置项。

W3 配置由部署账户将 SMTP 中继、固定发件人、自己的邮箱及可选的凭据文件引用写入属主可读写的 0600 `secrets/web-notifier.env`。启动时同时加载 web 的数据库设置。受管 PostgreSQL 的 W3 迁移状态在启动前做只读检查，外部 PostgreSQL 由数据库管理员按 web 的迁移流程准备。等待当前邮件尝试结算的时限见清单。先在隔离实例复验 outbox 和停止行为，再决定何时启用。[W3 邮件进程](https://github.com/viramoon/web/blob/4c966be/RUNBOOK.md#告警与邮件进程)

`FERTILE_ENABLE_WEB_NOTIFIER=0` 时守护器不启动 `web-notifier`。核对 `status --json` 返回 `disabled` 和 PID `0`。W11 的直接启动安全空转是 web 新版二进制的行为。[邮件运行时核对](../ops/ruler-runbook.md#v1-t3a-首批运行时核对)

F3 投影候选使用隔离的投影状态和 catalog。用 `finance-market-wal watermarks` 核对每个产品的 `local_durable` 与 `projected`，并验证新版候选能达到原游标。完成检查后，先确认旧投影释放产品发布锁，再让新进程接管共享状态。生产者接入 F3 时由原进程使用 `MarketIngress::seal()` 提交在线封段并交接，质量恢复结论来自源适配器。旧 bar collector 在接好这些步骤前，沿用各自的采集与就绪接口。[F3 WAL 和投影格式](https://github.com/viramoon/finance/blob/d295d6c/docs/market-wal.md)

使用索引行情目录时，启用 `FERTILE_ENABLE_FINANCE_PROJECTOR=1`。新版 projector 从既有 Parquet 逐段补建索引，并随新投影提交推进索引水位。通过管理员行情目录核对 `projected_through`，再验证所选标的的近期数据和快照。缺少索引时，浏览器沿用兼容的 WAL 读取路径。

### 市场雷达交接

[市场雷达](../docs/configuration.md#市场雷达)启用时，先检查所选发布是否声明私有目录，再用目标版本执行 `finance-api check-market-radar`。该命令可在原进程继续服务时验证配置，不创建账本。systemd 在热升级及受管重启前核对单元声明的开关与存储根。supervisord 把私有配置文件的设备号、inode、长度和时间戳写入计划，不包含清单内容。

候选监听器不接收 `FINANCE_MARKET_RADAR_FILE`。预热后再次确认配置文件没有更换，systemd 同时复核存储声明。随后停止旧服务，正式进程独占目录并申请连接。切换期间上游逐笔可能缺失，需查看大单页的连接与中断状态。启停雷达、切换数据根或跨越不支持雷达的版本均纳入维护流程，不依靠临时监听器确认网络行情。

[市场扫描](../docs/configuration.md#ibkr-市场扫描)复用同一个只读行情连接。重连后等待各榜新批次才恢复候选，日内最优名次只用于盘后补录与复盘。切回不识别扫描分组的旧版本时，停止行情所有者，移除不兼容的扫描配置和配额，按原授权隔离含新分组的私有账本，或恢复升级前兼容副本。不要同时运行两个写入者或把私有行情复制到发布目录。

## 升级与兼容回退

启动和交接前会枚举 `state/hot-upgrade/` 中的事务。目录尚未创建时可以初始化。目录或事务文件不可读、路径异常或内容损坏时，控制器拒绝启动。先核对持久盘挂载和运行账户权限，恢复可读性后检查未完成事务并按下文处理。保留原有事务记录，避免丢失交接证据。

首次采用本控制器时，先在维护窗口安装包含启动许可检查的整栈基准。热切换沿用基准的进程拓扑、运行卷、限额、持久根和端口。变更这些条件时安排整栈维护。直接调用 systemctl 启停及 systemd 安装和卸载均安排在热升级事务之外。要用同一发布统一启动全部服务，在停栈的维护窗口先将 `config/service-releases.json` 移入私有归档，再启动所选基准。

引入或撤销 [Finance API 的私有研究收件箱卷](README.md#核心服务的目录与启动边界)会改变卷布局。两种方向都要安排整栈维护，先核对挂载和私有目录，再验证预览、登记和回读。回退时保留收件箱原件，禁止用日线快照覆盖。

含新增迁移的发布走整栈维护窗口。先手动排空再停旧服务，保留迁移前快照。受管和外部 PostgreSQL 均在新版业务进程启动前单独完成 `web migrate` 并核对 SQLx 台账，通过后再受监管启动。[受监管启停与手动排空](../ops/ruler-runbook.md#受监管启停与手动排空)

需要回退时，将迁移前备份恢复到新建的 `data-paper-rollback-<sha>` 数据根和 `web_rollback_<sha>` 数据库，在这对目标上运行旧发布。`<sha>` 为升级前的 fertile 提交号。旧代码不得连接新版写过的数据库。原数据和迁移台账由新版继续使用，切回前保全回退窗口的写入并对账。[从升级前快照回滚并切回新版](../ops/ruler-runbook.md#从升级前快照回滚并切回新版)

回退期间，supervisord 的重启和巡检须按 `migration-rollback.sha` 选回旧发布的隔离根和库。[Ruler 重启检查](../ops/ruler-runbook.md#重启与外部入口)

下列热切换步骤用于无新增迁移的发布。控制器的 `--migrate` 仍是 hook 接口的一部分，在隔离演练中使用。现网迁移按相应发布的维护窗口流程执行。

1. 保留两版制品和可恢复的升级前备份。用已锁定的子模块构建完整候选并保留原基准。候选必须使用完整 fertile 提交号。

   ```sh
   scripts/fertile build --stage-only --ref "$candidate"
   ```

2. 用独立的合成或回放 fixture 验证两版的读写与依赖。含迁移的演练为两版分别准备数据根和数据库，旧版使用从迁移前快照恢复的目标。核对 API 与消费者、旧回测摘要、队列与租约、已验证 WAL 及投影水位，保留版本、计数和通过状态。应用 schema 先扩展、兼容读取，回填和切读后另期清理旧字段。
3. 在目标实例记录服务 PID、路由、当前版本、数据根和采集水位。准备应用特定的可执行 hook，由其读取本机已授权的状态并实现下节接口。逐个服务执行，先准备并验证其依赖。

   ```sh
   scripts/fertile hot-upgrade finance-api "$candidate" --hook "$approved_hook"
   scripts/fertile hot-upgrade-status --json
   ```

4. 对读者核对原入口恢复就绪、选中的制品及游标，再检查 collector 进程仍在且水位持续推进。控制器先确认候选进程拥有临时监听端口并通过 live、ready，然后仅替换目标进程，再核对原入口的进程归属与就绪。对 collector 按源和产品记录封段截点、租约释放、重新订阅和缺口结论。切换 collector 期间存在采集窗口，系统记录恢复程度。
5. `--rollback` 热回退仅适用于无新增迁移、同一数据根已验证兼容、且旧发布所连接的数据库未被新版写过的场景。满足这些条件时，复用角色就绪或交接流程。

   ```sh
   scripts/fertile hot-upgrade finance-api "$previous" --rollback --hook "$approved_hook"
   ```

换版涉及 web 时，按实际客户端入口复验市场 WebSocket。前置反向代理时核对代理升级头和 `Origin` 转发，直连回环端口时核对本机就绪和鉴权后的 WS 握手、收帧与重连。[WebSocket 入口核对](../ops/ruler-runbook.md#websocket-入口核对)

发生中断时先查看 `hot-upgrade-status`，依据实际管理器、服务发布、候选进程、队列及单写者归属核对状态，再执行 `scripts/fertile hot-upgrade-reconcile "$transaction_id" --hook "$approved_hook"`。操作账户负责清理外部启动的 projector 候选。只接受与前后发布之一相符的恢复证据。若目标服务已停止，hook 必须检查租约与未完成写入，并以 `safe_to_start:true` 允许控制器启动所选版本。supervisord 已退出时，恢复命令会重新拉起守护器，并按需启动该服务的依赖。其它进程待事务完成后走常规启动流程。

若实例的 `ib` collector 依赖同一 supervisord 管理的 Gateway，恢复时依次启动缺失的 Xvfb 和 Gateway，再启动 collector。collector 已运行时重试也会补齐停止的依赖。Gateway 登录或 2FA 尚未完成时，collector 保持未就绪，事务可在确认登录后重试。Replay 与由运维单独管理 Gateway 的实例沿用各自的启动流程。[Gateway 运维](../ops/ibgateway.md)

未完成的事务阻止两类守护器自行启动受影响服务。控制器仅在对应交接步骤或确认安全恢复后发放一次性启动许可。每次 reconcile 都要通过应用的 `reconcile-ready`，包括上次启动后就绪失败、重试时 PID 仍存在的情况。中断且未证实恢复的采集区间仍标记连续性未知。常规整栈切换与启动问题见[Ruler 手册](../ops/ruler-runbook.md#整栈维护)。

若整个容器已退出，可在使用同一持久根和服务账户的维护进程中执行恢复。先确认原容器和守护器已经停止。恢复完成后退出维护环境，确认其守护器停止，再重启正常容器。

旧基准的启动器缺少启动许可检查。若已留下未完成的旧事务，先停旧整栈并停用其自启，保留原事务、发布指针和前后两版制品。维护窗口内暂存包含保护的基准，在停栈状态和实例控制锁下切换 `current`，把核实过的逐服务发布选择迁到新基准。systemd 重新安装 unit 后保持停栈，使用新控制器恢复原事务。完成后恢复常规启停。旧事务继续使用其原 ID 和已有证据。

## 应用 hook 协议 v1

控制器对带 HTTP 探测的服务先核对候选 PID 与各个回环监听端口。共用端口时，每轮只查一次归属，存活与就绪路径仍分别请求并要求 HTTP 200。并发关闭无关文件描述符不会中断核验。应用 hook 返回后再次核对进程和监听端口，若监听已丢失则拒绝本次就绪证明，按事务状态执行中止或恢复。控制器单独启动的临时候选一旦退出就中止验证，受守护器管理的服务仍可在原就绪期限内完成启动。

hook 是部署账户认可的绝对路径可执行文件，使用常规文件，组和其他用户不可写。每次调用传入步骤名作为第一个参数，通过 stdin 接收一个 JSON 对象，通过 stdout 返回一个 UTF-8 JSON 对象。stdout 总计最多 65,536 字节，包含换行，时限为 120 秒。错误用非零退出码返回。请求包含 `version`、`id`、`service`、`role`、`source`、`previous`、`target`、`direction`、`migrate`、`step`、`evidence`、`gap` 和 `status`。`previous` 和 `target` 是完整 fertile SHA，`source` 用于限定被升级的采集源。`evidence` 只包含同事务已经验证的步骤结果。输出仅包含应用健康、兼容性及水位元数据，日志和证据不包含凭据、原始行情或邮件内容。

控制器启动进程后的就绪步骤收到临时的 `runtime` 对象，含已核验的 `pid`、`live_url` 和 `ready_url`。无 HTTP 入口的进程对应 URL 为空。应用可据此核对候选或正式进程的水位和队列状态，控制器仅持久化通过验证的应答字段。

| 步骤 | 输入约束与成功字段 |
| --- | --- |
| `compatibility` | 检查两版的格式、迁移状态与依赖，按各自制品验证读取路径，确认后返回 `{"compatible":true}`。热回退还须满足上节的数据库隔离条件。 |
| `migrate` | 隔离演练显式执行扩展迁移，确认后返回 `{"expanded":true}`。旧制品使用从迁移前备份恢复的另一套目标。 |
| `reader-checkpoint` | 返回 `watermark` 字典，键为 `source/product`，值为本地 WAL 水位的十进制字符串。projector 使用非空水位。 |
| `candidate-start`、`candidate-ready` | 控制器启动 HTTP 读者候选。projector hook 以隔离状态启动候选并返回 `{}`。候选就绪后 hook 返回 `{"ready":true,"watermark":{...}}`，各产品水位至少达到原检查点。 |
| `reader-cutover`、`reader-ready`、`candidate-abort` | 控制器回收 HTTP 候选，projector hook 负责回收隔离候选。projector 切换时，控制器收到 `{}` 确认后才停止旧 projector 并启动新进程。应用在原入口重新就绪后返回 `ready:true` 与 `watermark`，水位继续满足检查点。切换前失败时，按同样分工终止候选并清理隔离状态。 |
| `collector-seal`、`collector-release` | hook 让旧写者停止摄取并封段，返回 `watermark`。控制器停旧进程后，hook 验证写者锁及来源订阅已释放，返回 `released:true` 与最终 `watermark`。仅展示源可在封段时返回 `display_only:true` 与空 `watermark`，此后该事务沿用空水位。 |
| `collector-start`、`collector-ready`、`collector-gap` | 控制器在确认交接证据后启动新写者。就绪后 hook 返回 `ready:true` 与 `watermark`。按产品核对缺口，返回 `products`，以 `source/product` 为键，每项含 `continuity` 和可选的 `missing_count` 十进制字符串。 |
| `worker-drain`、`worker-stop`、`worker-start`、`worker-ready` | 排空后 hook 返回 `drained:true`，控制器停启目标 worker。应用确认可继续消费同一队列后返回 `ready:true`。启用的 notifier 使用相同的交接流程，检查 outbox 和当前投递尝试。 |
| `reconcile` | 只读核实实际进程和持有者，返回 `reconciled:true` 与 `active_release`。若所选服务已停且确认可安全启动，另返回 `safe_to_start:true`。 |
| `reconcile-ready` | 每次恢复确认均调用，包含现存进程。检查应用就绪后返回 `{"ready":true}`。 |

采集缺口的 `continuity` 取值为 `unknown`、`ticks-restored`、`bars-restored`、`snapshot-only` 或 `unrecoverable`。封段、释放或新进程就绪水位里出现的每个产品，均须在 `products` 中有对应结果。`unknown` 的计数必须为空。仅展示的同源产品也可提交产品级结果。既有来源级应答仍适用于零个或一个已知产品。多产品事务以 `gap.products` 为准，来源级摘要保持未知和空计数。

本地单调水位可证明写入进度。源连续性需要源级序号或补数证据，例如 Binance 重建快照后的更新 ID、Hyperliquid 快照与成交覆盖、IBKR 市场深度 reset 与可取得的历史窗口。事务的 `gap.opened_at` 和 `gap.ready_at` 是控制器观察到的封段前和新进程就绪后时间。

T3a 的五个核心服务入口继续沿用，其中回测 launcher 加载 F13 worker。带 F3、W3 制品的发布支持各自的显式启用开关。独立行情、额外 worker 和实时决策模板维持默认关闭。交付验证使用隔离进程和生成模板，真实 paper 的连续性由获授权人员另在私有实例核实。[T3a 运行时核对](../ops/ruler-runbook.md#v1-t3a-首批运行时核对)

## 隔离验证

在总仓运行 `python3 -B tests/supervision_plan.py FinanceReleaseArtifacts -v`，逐项核对部署包的依赖。使用 Drive 迁移的主机入口需要 `host_migration.py` 和 `drive_migration.py`，缺少任一文件都会被部署清单校验拒绝。未引用这些组件的旧入口仍按原有依赖校验。

`python3 -B tests/admin_upgrade_test.py -v` 覆盖计划、故障、执行锁与连续性。离线一次性系统演练由 [upgrade-drill.py](../tests/upgrade-drill.py) 调用 [managed_hot_guest.py](../tests/managed_hot_guest.py)。同一候选的独立物理副本充当未登记基准，指定四个服务执行真实交接，核对 PostgreSQL 不重启、逐服务 PID、回放数据、HTTP 会话失效、WebSocket 握手与控制帧。该演练验证接管机制，两版不同正式签名包之间的兼容性仍须按实际发布重验。

演练只使用临时根、合成输入和本机环回。守护 CI 及集成 CI 要求实际入口演练通过。依赖准备与演练分开执行。[守护 CI](../.github/workflows/supervisor.yml) · [集成 CI](../.github/workflows/integration.yml)

- `python3 -B tests/rollback_docs_test.py -v` 核对文档规定的恢复顺序，并用本地替身检查手册示例的恢复目标、启停环境和失败退出。[文档 CI](../.github/workflows/docs-check.yml)
- `python3 -B tests/upgrade_runbook_test.py -v` 核对 WS 入口分流、手动排空和回退顺序、notifier 禁用说明，并用合成 SQLite 队列执行手册中的只读排空查询。[文档 CI](../.github/workflows/docs-check.yml)
- `python -B tests/container_hot_upgrade_test.py --require-native` 以锁定的控制端 Python 运行真实 `scripts/fertile container` 入口。用进程树核对 tini、控制器和 supervisord，再用真实 `hot-upgrade` 切换及回退 API。核对候选读到的水位、原端口恢复以及同一 collector 的追加序列贯穿切换。集成 CI 用 `--finance-api` 和 `--finance-config` 传入构建产物及其配置，采集端仍使用合成生成器。[容器与热切换演练](../tests/container_hot_upgrade_test.py)
- `python3 -B tests/systemd_process_test.py --image fertile-systemd-drill` 使用预先准备的镜像，在禁网的独立容器内运行 systemd。生产安装入口生成 unit，容器内管理器实际启动、重启和停止合成进程。核对 cgroup、运行账户、限额、collector PID 和 TERM 退出证据。只校验夹具时使用 `--validate-fixture`。[原生 systemd 演练](../tests/systemd_process_test.py)
- `python3 -B tests/published_queue_readback.py --finance-source PATH --candidate BINARY` 用合成 SQLite 夹具验证队列格式兼容。从本地 Git 对象离线构建此前发布的 finance `7600be4`，与本次构建的 API 分别运行。集成 CI 在依赖准备阶段用同一脚本的 `--fetch-published-dependencies TARGET` 按宿主平台预取已发布 gitlink 对应的 `Cargo.lock`，并预取当前 gitlink 的依赖。演练构建仍使用 `cargo build --offline --locked`。先由旧版写入作业，扩展独立 SQLite 夹具，再经新版 API 写入另一作业。重启旧制品后，由其 HTTP 读回新版写入的作业并列出两条记录。缺少 socket 的环境可用 `--build-only` 核对两份制品。含迁移发布的回退测试使用迁移前备份恢复的目标。[已发布制品回读演练](../tests/published_queue_readback.py)
- 快速回归覆盖合成水位、单写者释放、半段恢复、按产品记录缺口和中断重试。paper 冷恢复使用模拟 Gateway 和就绪状态。可用 `scripts/fertile verify-systemd` 检查渲染的 unit。[热升级事务演练](../tests/hot_upgrade_test.py) · [命令与管理器演练](../tests/hot_upgrade_cli_test.py) · [中断恢复](../tests/hot_upgrade_recovery_test.py)
- `python3 -I -B tests/drive_format_migration_test.py -v` 使用真实 `rclone` 本地后端与临时 age 密钥，演练 Drive 远端格式逐版转换（`A → B → C`）、只读预演、既有 `fertile/` 基线导入（保留 `registry/releases/` 与冷分区）、新机直装最新版绑定旧格式 Drive 分阶段解锁、仅持公钥升级与空机恢复比对、持久化切换日志崩溃恢复、并发/断网/空间不足故障注入、切换后新增写入阻止直接回滚与发布门禁校验。详见[安装与升级手册](installation.md#已登记实例的操作)。

部署包不含源码仓库的 `tests/` 目录。上述 Drive 测试入口加载随包交付的[离线迁移演练](drive_format_migration_drill.py)。在装有 `rclone` 的隔离环境中，也可以从包内 `fertile/` 目录运行 `python3 -I -B deploy/drive_format_migration_drill.py -v`。演练使用临时目录和临时 age 密钥。发布清单绑定演练文件的相对路径和 SHA-256，构建后和发布前分别与部署文件、源码核对，文件缺失或内容不符时停止发布。

Drive 离线演练依赖 Python 加密组件。构建环境的 Python 缺包时，测试入口会用部署控制器的 `/usr/bin/python3 -I -B` 重跑同一套演练。两者均缺包时验收失败。

主机设置和策略检查可在精简 Python 环境启动。备份和恢复敏感配置时优先使用本机 `age` 与 `age-keygen`。若对应命令不可用，且管理服务的 Python 环境也无法加载加密组件，操作会以 `age_backend_unavailable` 停止。请检查系统依赖 `python3-cryptography` 后重试。敏感配置不会降级为明文。

### 升级前的配置核对和停写

主机只在已提交批次与本机配置逐项一致时使用公钥升级。受保护的本机记录包含版本、批次、密文和普通配置摘要所绑定的字段校验值，不上传该校验值。断网后的重试使用原先暂存的记录。主动撤销凭证并成功同步后，新记录会反映该撤销。

若缺少旧版校验记录，或凭证、采集设置、Colab 预算等在提交后丢失或变更，请保留旧远端版本，由持有人解锁核对。不要通过重建空配置覆盖旧批次。接管待确认、发现旧写者或升级暂停期间，主机暂停名录发布、行情归档和研究快照。名录任务在每次上传前复核暂停标志和远端写者，保留未发布的增量，解除后再同步。
