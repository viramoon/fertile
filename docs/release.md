# fertile 发版与集成规则

> **治理切换**　下文的版本与手动验收流程适用于未启用候选路由的仓库。按 [ADR-0225](adr/ADR-0225-release-candidates.md) 完成保护、隔离和迁移并将 `FERTILE_CANDIDATES` 设为 `enabled` 后，升版 PR 只做轻量校验和锁验证。完整生产检查随受保护的候选 SHA 执行，所有者一次审批后按[候选发布手册](candidate-delivery.md)创建附注标签并签名发布。生产部署仍需单独授权。

系统版本由总仓标签确定。v1.0.0、v1.0.1 等标签位于 fertile，三个子仓由 gitlink 锁定。部署与回滚使用同一总仓提交构建的服务、前端和运行环境。

## 普通集成与版本准备

普通 PR 按总仓已锁定的组合开发和验收。保持 `finance`、`web`、`frontend` 三个 gitlink、`contracts/finance.openapi.json`、`contracts/web.openapi.json`、`deploy/nautilus-wheel.json`、`VERSION` 和 `RELEASES.md` 不变。若功能依赖新版子仓，在独立检出中联测，在 PR 中记录候选的完整 SHA、联测结果、未满足的依赖和启用条件。正式组合须通过原有检查，新能力等依赖就绪后再启用。

只有明确获准准备版本后，才能在 fertile 同仓从 `issue-<正整数>-bumpversion` 向 `main` 提交版本 PR。`bumpversion` 是流程和分支约定。CI 比较 PR 实际合并基准与候选合并树。版本 PR 可沿用原指针，必须在同一 PR 中递增 `VERSION` 并生成 `RELEASES.md`。分支名和 CI 通过均不授予发布权限。

除上述八项外，版本 PR 只允许以下配套改动。业务代码另走普通 PR。

- 更新 Web 指针时，按需同步 `deploy/service.yaml` 的 `migration_head`。
- 更新 Finance 指针时，按需同步 `deploy/toolchain.env` 的 `NAUTILUS_TAG` 和 `NAUTILUS_COMMIT`。
- 同步 `docs/`、`deploy/` 下的 Markdown 说明、`contracts/README.md` 和根目录 `README.md`。

## 候选、整机观察与授权

版本 PR 全部检查通过并合入后，只有得到打标签授权才能对该合入提交创建附注标签。候选提升、签名发布和生产部署各自需要单独授权。v1.0.0 保留历史标签，不能走新工作流补发。候选由总仓完整提交、工作流运行与尝试编号、release_id 和清单 SHA256 共同识别。[ADR-005](adr/ADR-005-verified-production-artifacts.md) 记录取舍。

维护候选依次用 `scripts/check-submodules.sh`、`scripts/contract-diff.sh --check-pins`、`scripts/contract-diff.sh --check-integration-pins` 核对已提交的指针，再用 `scripts/contract-diff.sh --check` 重新导出契约。`scripts/release.sh --dry-run` 只预览自上一标签以来的变更。`scripts/release.sh --check` 检查待提交的发版记录，若当前版本号已属于另一个提交，应拒绝通过。不得为了通过这项检查改写历史发布记录或移动旧标签。

1. Finance 只读检查上游。版本、工具或补丁变化都需独立审查。Finance 通过全部 PR 检查并合入后，Web 和前端依次从已合入的上游提交重新生成契约，逐仓等待最新提交全部 CI 通过再合入。三个子仓都合入，且 Finance 对应的 main 提交通过双模式 Wheel 验收后，才在总仓 PR 更新 gitlink 和[制品 pin](../deploy/build.md#独立-wheel-的验收与复用)。任何源码变更均须重新核对生成链。
2. 普通 PR 与普通主线推送只运行[轻量检查](ci.md)。准备版本时先核对子仓完整验证，在版本 PR 中以 `ci-pr` 跑跨仓集成及专项演练。合入后在最终 main 提交上执行[生产验收](../.github/workflows/release-validation.yml)。它要求匿名可取的完整递归源码和来源核验，下载 Finance 已通过独立预期的两份 Wheel。Ubuntu 24.04 x86_64 构建机使用[兼容 Debian 12 的开发库](../deploy/build.md#独立-wheel-的验收与复用)，以隔离实例执行双模式、契约与客户端、T3、完整 T7、F 系列、合成 Paper、PostgreSQL 迁移、进程/数据库恢复和真实浏览器。金融字段逐项精确对比，黄金结果见 Finance 的构建文档。此路径不依赖手动启用 T7。
3. 同一 release 运行目录只打包一次。仅在两种系统的生产机和研究机预编译安装、角色隔离、升级与重启均成功，生产回退和故障恢复通过，且来源、许可、归档成员、二进制和 Wheel 复核通过后上传 `fertile-candidate`。两种系统的全新源码安装各用一台独立 runner，同样为必需作业。先打印可用 CPU、内存和磁盘，清理一次性托管机无关 SDK 后至少要求 2 CPU、14,000,000 KiB 内存，候选 30 GiB、源码作业 42 GiB 可用空间。资源不足时失败，不回退编译模式。失败须审阅阶段统计，扩容或调整隔离步骤后重验。
4. 发版 PR 按下文维护 VERSION 与 RELEASES.md。合入产生新 SHA 后必须在独立生产工作流验收该 main 提交。仅接受 main 推送或手动派发的完整成功运行，所有作业、候选和两项安装必须属于同一次尝试。缺项时重跑全部作业。禁止提升 PR 或普通集成演练的制品。下载该次完整成功运行的 `fertile-candidate`，核对 Actions 记录的归档摘要并在对应的干净递归 checkout 复核以下六份文件。验收日志中的 `VERIFIED_ASSETS` 提供六个文件的字节数和摘要，`VERIFIED_PAYLOAD` 记录组件目录摘要，`VERIFIED_REPLAY` 按模式列出实测指标。`VERIFIED_BUILD` 与 `VERIFIED_AUDIT` 记录实际制品和安全扫描覆盖。审阅时可下载同次运行的 `fertile-candidate-review`，其中的 `manifest.json`、`SHA256SUMS` 和 `RELEASE-NOTES.md` 直接取自已验收目录。先复核该 ZIP 的 Actions 归档摘要，再核对三个文件与 `VERIFIED_ASSETS` 的摘要。该副本不能安装，也不能用于授权或替换完整候选。它们便于检索，正式提升仍要下载并核验实际文件。候选的临时演练签名另存，生产只增加 `SHA256SUMS.sigstore.json`，不重编、不重新打包。

| 文件 | 核对内容 |
| --- | --- |
| `fertile-vX.Y.Z-linux-amd64.tar.zst` | Rust 服务、静态前端、迁移、配置模板、控制器、可迁移运行工具、离线 Wheel 与第三方声明 |
| `nautilus-source.tar.zst` | 对应库源码、锁文件、重编脚本和 LGPL/GPL 许可。见[替换与再分发](../deploy/rebuild-nautilus.md) |
| `manifest.json` | 来源、工具链、两种构建凭据、目录和逐文件摘要、风险评估与兼容边界 |
| `install.sh` | 含固定控制器的独立入口 |
| `RELEASE-NOTES.md` | 目标身份、精度、许可证和安装说明 |
| `SHA256SUMS` | 以上五项的精确摘要 |

[本次依赖审计](../deploy/build.md#独立-wheel-的验收与复用)须在构建容器外完成，构建器只读使用绑定到同一提交、运行和尝试的报告。即使复用已批准的 Wheel，也须重新获取上游信息并执行完整安全评估。审计失败不得使用旧报告继续，恢复后须从新目录开始。

### 旧流程的 24 小时观察

启用候选路由后按[四小时加速回放压测](observation.md)验收。以下手工步骤仅用于未启用候选路由的旧流程。

在隔离的 Ubuntu 24.04 x86_64 systemd 主机用[演练入口](../deploy/installation.md#隔离候选)安装已核验的同一候选，不启用券商和可选写入者。以运行用户写入全新的私有目录。

~~~bash
root=/srv/fertile-replay
sudo -u fertile /usr/bin/python3 -I -B "$root/current/fertile/scripts/release_observe.py" \
  --root "$root" --seconds 86400 --interval 60 --output "$root/logs/observation"
~~~

保留 `samples.jsonl` 与 `summary.json`，逐样核查服务 PID、启动时钟、CPU ticks、RSS、健康探测耗时和合成回放含重启结果，检查样本摘要与时延分位。PID 变化、错误、恢复、业务摘要漂移、间断超过两个周期或少于整日均阻止通过。短时 smoke 与 Finance 的长时间进程内回测不计作整机验收。失败先保留证据、定位故障再从头观察。

### 正式提升

先在独立生产验收的同一次尝试中展开作业列表，逐项核对[五项必检](ci.md#必检和回退)。计划和汇总也必须各成功一次。若提示 `expected complete successful production acceptance from a single attempt`，检查该次尝试的作业名称、总数、提交及各项结论。旧版只有构建和两项安装的报告无法通过当前校验。保留失败记录，排查后重新完整验收，不能跨尝试补齐。

以下步骤只在仓库所有者另行明确授权创建新 tag 和公开发布时执行。验收、观察和依赖审查均完成后，在受控验证机设置 `CANDIDATE` 指向未添加演练签名的六文件目录、`SUMMARY` 指向同一制品的观察汇总，然后生成待审草稿。

~~~bash
python3 -I -B scripts/release_approval.py "$CANDIDATE" --draft "$SUMMARY"
~~~

候选打包时核对扫描原件、两个 Cargo 锁和撤回版本清单。提升时再从同一检出重算锁摘要、注册表包数、精确包名及版本。缺少任何一个工作区的撤回核查记录，必须重新验收。

**以下填表步骤仅适用于独立的 24 小时手动发布流程。** 受保护的新版候选按[一次审批与续作](candidate-delivery.md#一次审批与续作)使用验收作业生成的完整确认文本。

手动流程逐条核实 RustSec、Python 及 Finance 通告的适用性。`advisories` 还按 `yanked:<工作区>:<包名>@<版本>` 列出撤回项，即使两个工作区涉及同一个包，也要结合各自的依赖路径分别处置。记录撤回原因、适用性、替代计划和缓解证据。每项须有可复查的依据，处置仅可为 `not_applicable` 或 `mitigated`，未解决时不得签发。审查第三方许可、对应源码、签名与 LGPL 替换条件后填写 `license_review` 和 `security_review`。存在不利包状态、审计已满七天或结论不完整时重新评估并重验。仓库所有者本人在最终合入 PR 上以一条未经编辑的新评论提交完整 JSON，只保留公开摘要和处置依据，不贴原始日志或密钥。

按批准的合入提交建立全新附注标签。管理员应限制标签写入并为 `production` 环境配置独立审批。仅在该标签手动派发 [release.yml](../.github/workflows/release.yml)，输入 main 验收运行号、所有者审批评论号和 `publish vX.Y.Z <完整提交>`。只读作业校验标签、合入 PR、工作流来源、所有作业结论与每项制品。受限发布作业再次校验摘要，用 GitHub OIDC 和固定版本的 cosign 签署索引。仅创建全新草稿，逐项核对远端七份摘要及标签对象后公开。失败时保留草稿排查，禁止覆盖既有发布、自动重打标签或选择相似版本。发布后按[生产命令](../deploy/installation.md)在受控主机分批安装，升级与生产切换另行授权。

## 还原发布版本

以下用历史标签 v1.0.0 演示源码还原。该标签没有签名安装资产。验收主线变更时请使用[同提交候选](../deploy/installation.md#隔离候选)，不要将历史标签作为当前安装目标。

在已有检出中先保存总仓及所有子模块的本地修改，确认工作树干净，再执行以下命令。新检出可直接使用 [README 的递归克隆命令](../README.md#部署与启动)。

~~~sh
git fetch origin --tags
git switch --detach v1.0.0
git submodule sync --recursive
git submodule update --init --recursive
scripts/check-submodules.sh
scripts/contract-diff.sh --check-pins
~~~

避免使用 `git submodule update --remote`。它会跟随分支移动，使工作树偏离发布提交。按[构建流程](../deploy/build.md)准备整套制品。启用该版本后，仪表盘应显示 `1.0.0` 与 Web 提交的前 12 位。在隔离回放实例中运行 `tests/e2e-smoke.sh local --expect-release "$FERTILE_ROOT/current"` 会先核对版本和完整 Web 提交号，匹配后才提交测试任务。该冒烟需要可用的回测样本和管理令牌。

## 验证固定提交

从已提交的总仓组合开始检查。普通集成保留契约来源和实际导出内容校验。准备版本时还须用 `scripts/contract-diff.sh --check-pins` 核对精确来源。

~~~sh
git submodule update --init --recursive
scripts/check-submodules.sh
scripts/contract-diff.sh --check-integration-pins
scripts/contract-diff.sh --check
scripts/release.sh --dry-run
~~~

`scripts/check-submodules.sh` 核实各 gitlink 位于对应远端 main 的历史中，并检查嵌套 Nautilus 及各工作树。无需追到分支最新提交。公开仓库可直接用 HTTPS 取回。正式发布时，Web 的 Finance 来源和前端的 Web 来源都必须与总仓指针精确匹配。通过各消费仓的生成脚本更新来源，见[契约检查](../contracts/README.md)。

研究工具的静态清单见 [release_identity.py](../scripts/release_identity.py) 的 `LEGACY_RESEARCH_MODULES` 与 `RESEARCH_MODULES`。核对整包身份后，逐项比对同一检出的源码，包括日线和事件计算包、隔离入口、搜索代码、事件净收益模块 `domain/event_returns.py` 以及 v4 研究快照、策略授权、Colab 调度器与统一 Agent SDK 模块。检查器不执行候选中的 Python。在干净递归检出中运行 `python3 -I -B tests/research_launcher_test.py`，按 Finance 实际生成的日线及七个事件模板工作包复核清单和源码。另运行 `python3 -I -B tests/release_gate_test.py`、`python3 -I -B tests/drive_format_migration_test.py -v` 与 `python3 -I -B scripts/release-manifest.py check-drive-format .`，核验发布清单已显式锁定直接前驱版本及制品摘要、离线相邻转换器摘要和完整迁移/加密恢复/回滚验证，缺少任一项即拒绝放行。若有不符，停用相关角色，按锁定来源重建同版整包，保留[历史、控制与账本](../deploy/research-service.md#专用冷备恢复和回退)，禁止从其他版本单独补文件。

## 告警与回测组件升级

将 `finance-collector` 和同一制品内的 `python/fertile_finance/collector_store.py` 一起升级或回退。新版采集器以 `--managed` 启动目录写入进程。整组正常停机时，由采集器排空缓冲、接收写入确认并关闭管道。检查 `finance-state/collector/status.json` 中的 `state` 为 `stopped`、`buffered` 为零。异常断电后先核对目录和回补水位，待本次订阅的心跳发布成功，再核对采集器就绪和 Web 市场摘要。集成 CI 在九标的隔离回放与数据库恢复演练结束后，单独停止采集器，检查终态和缓冲，并从目录逐一核对每个标的从起点至最终写入水位的所有时间戳。

锁定 Web 提交时同步核对 [部署清单](../deploy/service.yaml) 的 `migration_head`（当前终点 `20261228000000`）。集成 CI 在编译前用 `"$FERTILE_ROOT/tools/supervisor/bin/python" -B tests/web-database.py --check-migrations` 比对锁定源码的正向迁移终点。制品启动演练还会用 PostgreSQL 验证实际迁移台账、旧库升级和恢复。

从 Web `ca3c148` 升级至 `b8eb0fc` 时，新增[迁移 20261228000000](https://github.com/viramoon/web/blob/b8eb0fcd6b1f3f0d0294569d9dc9981ae025b72b/migrations/20261228000000_openai_usage.sql)。升级前暂停外部日历和宏观取证请求并保存数据库快照。迁移新增按 UTC 日记录 API 用量的 `app.openai_daily_usage` 和视图 `app.openai_usage_30d`，保留旧月预算表但不折算历史用量。恢复请求前先核对供应商额度、运行角色和用量视图。回退须保留新增用量和审计记录，按 [Web 回退说明](https://github.com/viramoon/web/blob/b8eb0fcd6b1f3f0d0294569d9dc9981ae025b72b/docs/macro-evidence.md#离线验证与回退)操作。

迁移会将日历中的 `budget_exhausted` 改为 `failed`，解除旧月限触发的等待。只要发生该改写、用量表已有记录或其他业务数据发生变化，就禁止用旧备份自动恢复，须保留两版数据并隔离对账。[本地回放的隔离数据库回退](../deploy/installation.md#本地回放的隔离数据库回退)还须逐项匹配已核准的 SQLx 迁移历史和校验和。

三源升级前停止旧 IBKR 股票补录和分钟跟随。交易端先核对未决订单和持仓。原账本保留原来源，不能用新产品填补历史数据。启动后先以游客核对旧系统、行情和回测接口被拒绝，再由持有者核对公开范围、[采集许可与收数](../ops/market-sources.md)和双通道的目标账户。回退到仍有匿名接口的旧版本前先关闭公网入口。

从 web `2f874dd` 升级至 `ca3c148` 新增迁移 `20261226010000`，用 `app.macro_evidence` 记录宏观取证尝试与候选。日历和取证共用既有 `app.market_calendar_budget`。升级前停止两类外部请求，备份并核对当月预留总额。

从 web `94ffd06` 升级至 `6b57a5f` 新增一项追加式审计迁移 `20261226000000`（建立只追加的 `app.subaccount_execution_audit` 表、索引与禁止修改删除触发器）。从 web `5c45707` 升级至 `0b19f9d` 没有新增 PostgreSQL 迁移；若从更早的 `507e494` 升级，还包含下方三项历史迁移。凡涉及新增迁移的升级均按[整栈升级和回退流程](../ops/ruler-runbook.md#从升级前快照回滚并切回新版)安排维护窗口，先保存迁移前备份，再顺序执行 `web migrate`。

1. 清点待发、静默及在途投递，暂停 notifier，排空并停止旧写入进程。核对回测队列、运行中尝试及本地存储。保存迁移前 PostgreSQL 与授权数据根的同一恢复点，并在隔离目标演练恢复。使用实时权利金告警时，新旧键无法从旧记录互相推导。选择过去一个 `lookback_seconds` 窗口无触发的时段切换，降低旧观察重复发信的风险。
2. 以新版 `web migrate` 按顺序应用迁移。`20261212001000` 增加告警变更序号、提交时更新的计数器和索引，`20261212001100` 补齐活跃周期起点及静默状态函数。独立写入角色需能读写 `app.alert_change_clock`、读取告警 ID 并更新 `app.alert_events.change_sequence`。备份范围包括计数器表。`20261213000000` 为 `app.notification_outbox` 的已抑制记录建立局部索引。`20261226000000` 创建子账户执行审计表 `app.subaccount_execution_audit` 并向运行角色授予 `SELECT, INSERT`。`20261226010000` 建立取证表，保留原有月度预留。`20261228000000` 新增每日用量表和近 30 天用量视图。普通建索引会阻塞写入，按表规模预留停写时间和磁盘空间，核对 SQLx 台账和索引有效性后再启动服务。
3. 用同一版本的后端、worker 和静态资源核对管理端依赖检查、回测提交与重试、分页、期权续读、行情缺口处理、告警确认后的事件推送、静默与恢复。finance API 与 worker 首次打开不完整的 SQLite 队列时在同一事务中补齐对象，完整队列只读检查，不需要转换 WAL 文件。核对 outbox 后再恢复投递。新加入的独立模拟执行与双通道监督功能默认不自动启动任何委托。
4. 如需回退，将迁移前备份恢复到独立的 `data-paper-rollback-<sha>` 和 `web_rollback_<sha>`，仅让旧版访问这对恢复目标。保留新版数据及投递台账供对账，禁止旧服务连接新版写过的数据库。保存取证尝试、私有候选和每日用量，对照供应商账单核实备份后的费用与未决请求。旧版依赖月度预留时，还须确认当月累计预留不低于停机前。核对授权仍然有效后，方可恢复付费请求。

### 行情投影与推送验收

使用本次构建的 Python 环境和同一制品内的 finance API、采集器与投影脚本。投影使用锁文件指定的 APSW 和 Linux `/proc/self/fd`，沿用 SQLite v1 索引和原有 WAL 格式。在隔离数据根上核对提交水位、分区枚举和最新修订，再停止写者并重开已有索引。读端可在同目录内切换普通文件快照。恢复时先停写，按同一恢复点还原索引、分区和授权 WAL，核对水位后再启动写者。

按[WebSocket 入口核对](../ops/ruler-runbook.md#websocket-入口核对)验证静止行情、失联回收和重连。使用同一版本静态资源核对成交标记与时间区间，普通报价更新后确认标记仍对应原来的成交。

在有成交标记的历史 K 线上选择一根非末柱，保持仪表盘打开超过 60 秒，等行情目录完成复验。保持标的、周期、授权和历史内容不变，确认时间滑块仍指向该柱、成交读数不变、回测详情没有重复请求。检查旧盘口订阅关闭、新订阅从快照重放并接收后续报价。再在隔离环境切换标的或撤销授权，确认原有图表与成交标记均已清除。

投影和通知进程仍默认关闭，按运行配置单独启用。邮件回执复核只处理原投递尝试，恢复前仍须核对在途记录和外部投递结果。

## 发布预览与正式记录

在含有完整历史和发布 tag 的 checkout 运行 `scripts/release.sh --dry-run`。登录 `gh` 的账号需要能够读取三个子仓库的提交、PR 和关联 issue。预览读取 HEAD:VERSION、三个 gitlink 和最近可达的系统版本标签，列出新增提交关联的目标为本仓库 main 的 PR、合并状态和 GitHub 记录的关闭 issue。首次发布使用各锁定提交的全部祖先。

每批查询最多 40 个提交或 PR，按 GitHub 返回的独立游标逐页读取，每页最多 100 条。按 PR 编号排序，同一个 issue 在一个 PR 下只显示一次，保留 GitHub 的返回顺序。单次 GitHub 请求超过 45 秒、返回部分错误、对象缺失或游标循环时，命令以非零状态退出。所有仓库查询完成后才写入标准输出。重定向到新文件时先检查退出状态，确认成功再替换已有预览。离线回归可运行 `python3 -B tests/release_preview_test.py`。

在获准的同一 [bumpversion 分支](#普通集成与版本准备)上依次完成以下步骤，禁止拆成多个 PR。

1. 如需更新正式组合，先提交已合入的子仓指针、从代码导出的契约快照、经审查的双模式 Wheel 锁及必要的配套改动。沿用原锁时跳过该提交。两种情况均须[核对固定提交](#验证固定提交)、精确契约来源、双模式 Wheel 和集成结果。
2. 提高并提交根目录的 `VERSION`。文件只含一行 `X.Y.Z` 数字版本，必须高于合并基准版本和上一版标签。
3. 使用锁定的 Python 和已登录的 gh 生成、检查并提交 `RELEASES.md`。若版本标签已属于另一提交，停止并核对版本，禁止手改历史记录或移动旧标签。

~~~sh
scripts/release.sh --write
scripts/release.sh --check
git diff --check
git add RELEASES.md
git commit -m "生成本版组件与关联变更记录"
~~~

生成器汇总已合入各子仓 main 的 PR 和 GitHub 记录的关闭 issue，比较基线仍为上一版真实标签。若其后有已合入主线但未打标签的版本记录，生成器沿第一父提交历史核对版本递增、三仓指针和原有条目。还须从 GitHub 确认该提交为总仓 main 的 PR 合入提交，且远端确无相应标签。通过后原样保留这些记录，不创建标签。若仅本地缺少已有的远端标签，须先取回标签。

所有查询成功后才替换文件。脚本不会创建标签或上传制品。发布 PR 的 CI 会离线核对版本、三个 gitlink 与精确契约来源。合入后，先复核合入提交的树和集成结果。只有另外获得标签授权并通过相应门禁后，才能对总仓的合入提交创建不可移动的附注标签。检出该标签时仍可用 `scripts/release.sh --check` 复核本版记录。

回退时切回上一版总仓标签及对应的整套制品。含新增迁移的发布，先将迁移前备份恢复到 `data-paper-rollback-<sha>` 和 `web_rollback_<sha>`，在这对目标上运行旧发布。见 [Ruler 回退步骤](../ops/ruler-runbook.md#从升级前快照回滚并切回新版)。
