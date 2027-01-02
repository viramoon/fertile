# 部署与校验命令

行情范围与许可见[品种清单手册](../ops/market-contracts.md)。主机按生产配置调度 production_intent.py 与 production_listings.py。production_approvals.py 校验持有者导入，production_contracts.py 仅从双份归档投影。它们都不提供交易账户连接或命令执行接口。

[统一安装器](../install.sh)按 `production` 或 `research` 选择角色。[生产机](production_service.py)接入[配置与策略控制](../ops/host-setup.md)，由 Finance 保管持久进度。[旧研究机](admin_research.py)用[离线运行时](node_runtime.py)启动原有研究服务。用 `python -I -B tests/production_test.py` 和 `python -I -B tests/node_install_test.py` 验证角色隔离、恢复和升级。运行 `python -I -B tests/host_setup_test.py -v` 验证认证、恢复与子进程，需安装静态检查依赖与 rclone。两种 SDK 离线检查和 systemd 演练分别在 `tests/release-business.sh` 与 `tests/production-guest.sh` 中执行。

## 生产部署

总仓 [install.sh](../install.sh) 使用 `fertile_admin.py` 处理显式请求，`admin_host.py` 管理系统权限和锁，`admin_access.py` 执行只读 UFW/DNS 预检、管理受管 HTTPS 入口与脱敏公网状态诊断，`install_runtime.py` 在普通账户中准备运行时与备份，`admin_transaction.py` 记录切换和恢复阶段。受管服务器调用 `/usr/local/bin/fertile`（`sudo fertile doctor` 与 `sudo fertile status [--json]` 区分本机回环健康与公网 HTTPS 入口状态）。仓库内的 `scripts/fertile` 继续服务于开发、云盒子和手工管理的部署，两个入口共用实例布局及服务定义。见[安装、迁移与回滚](../deploy/installation.md)。

[构建说明](../deploy/build.md)覆盖 `approved_wheels.py` 和版本化清单。`validate-candidate.sh` 由只读凭据隔离的测试环境运行，`release_bundle.py` 收集离线依赖、许可与对应源码，`verify_candidate.py` 逐项校验实际上传目录。[候选压测](../docs/observation.md)期间，`release_observe.py` 连续四小时记录系统状态，[回放进程](release_stress.py)在候选包内以 60 倍速处理十天合成报价，`release_approval.py` 核对发布决策。具体边界见[发版规则](../docs/release.md)。

## Python 静态检查

使用 `./scripts/dev.sh check-scripts` 或 `python -B scripts/check_python_static.py`。安装时使用 [开发检查依赖](requirements-python-static.txt) 和 [开发环境说明](../docs/dev-environment.md#在开发机运行分仓检查)。

[Ruff 配置](ruff.toml) 检查语法、未定义名称和未使用的局部变量，并定义 Python 3.12 格式。 [Pyright 配置](pyrightconfig.json) 对此目录采用 basic 诊断并检查不可到达代码。尚未处理的格式和类型诊断记录在 [静态检查基线](python-static-baseline.json)。类型诊断集中于字典、XML-RPC 和可空值的推断。

格式检查先运行整个目录，只接受与基线字节完全相同的未格式化文件。Pyright 的存量匹配依据文件、诊断规则、表达式所在行、诊断文本和出现次数。新增诊断、修改后仍未格式化的文件或检查器运行错误都会使作业失败。修复存量时从基线删除已消失的条目。工具版本与分析依赖在开发检查依赖清单维护。

## 开发入口自测

在总仓根目录运行 `python3 -B tests/dev_setup_test.py -v`。测试在临时目录创建本地 Git 子模块，使用替身模拟安装和编译，检查分仓范围、重复执行、错误传播、开发分支保护与只读诊断。直接执行脚本的参数转发和失败汇总用例在本地与 CI 中始终运行。系统包选择另用 `bash tests/bootstrap-packages.sh` 验证。

已检出 finance 时，可用 `bash tests/colab-setup.sh` 在临时目录验证真实下载、重复安装和离线研究。测试不会连接 Google。Colab CLI 的直接依赖在 [requirements-colab.in](requirements-colab.in) 中指定。更新时须核对 finance 对 CLI 的精确版本要求，用总仓锁定的 uv 按 [requirements-colab.txt](requirements-colab.txt) 文件头的命令重新生成哈希，提交两份文件。更新 uv 或 rclone 发布包时同步核对 [colab-tools.sh](colab-tools.sh) 中的 SHA-256。

受管生产机从任意目录使用 `sudo fertile upgrade --dry-run` 核对目标、签名进度、组件差异、停服范围及 Drive 远端格式转换预演；新机或独立排查可使用 `sudo fertile drive-migrate --dry-run`（或 `python3 -B scripts/drive_migration.py dry-run`）只读检查远端目录、`.parquet`/`.json` 活动与冷分区格式、`catalog-manifest.v1.json` 目录元数据、转换链与暂存空间，并支持 `--execute`、`--recover`、`--rollback-check`、`--rollback`。[控制器交接](controller_handoff.py)保留进程和两把锁，核对受信目标及恢复协议。[受管热升级](admin_upgrade.py)计算计划并核对进程、租约和采集进度，同时在正式升级与恢复中协调 Drive 远端转换与持久化切换日志。[Drive 格式迁移引擎](drive_migration.py)维护真实 `v1.1.1` 前驱锁定、相邻逐版转换链、既有 `fertile/` 基线导入、新机分阶段预检与 `pending_unlock` 全局写入封锁、解锁真升级、持久化切换日志与回滚保护，并与 [release-manifest.py](release-manifest.py)（`check-drive-format`）、[host_setup.py](host_setup.py) 及 [host_migration.py](host_migration.py) 协同。默认仅做可验证的热升级。原手动接口继续用于未接管的部署。使用 `python3 -IB tests/controller_handoff_test.py`、`python3 -IB tests/admin_upgrade_test.py` 与 `python3 -IB tests/drive_format_migration_test.py -v` 回归控制器、计划与 Drive 格式迁移，双系统整机交接在完整候选验收执行。

## 命令索引

| 命令 | 输入与结果 |
| --- | --- |
| scripts/dev.sh doctor [all\|finance\|frontend\|colab] | 离线诊断开发依赖、检出版本、权限和可用资源。可选的 Colab 环境单独检查。缺失项返回非零。 |
| scripts/dev.sh setup、setup-finance、setup-frontend | 按需初始化子模块和安装[全栈、回测研究或前端依赖](../docs/dev-environment.md#安装开发依赖)。安装后按输出提示加载开发环境。 |
| scripts/dev.sh setup-colab | 单独准备 [Colab 研究控制端](../docs/dev-environment.md#colab-研究控制端)，生成 `colab-env.sh`。不登录 Google 或申请运行时。 |
| scripts/dev.sh setup-research-node | 仅供识别旧节点依赖，安装交易日历、研究计算环境与 rclone。通过 `doctor research-node` 离线诊断。 |
| [scripts/research_signal_export.py](research_signal_export.py) | 在获准的巡检身份下[导出开发机准入信号](../deploy/research-service.md#在共用开发机接入现有巡检)，只提供组可读的最小观测，拒绝交易负载、过期或未授权的来源。 |
| [scripts/observations.py](observations.py) | [生产运行摘要](../ops/observations.md)的本机采样、故障定位、独立同步与回执。 |
| [scripts/research_service.py](research_service.py) | [旧实例的研究模式](../deploy/research-service.md)。按原 `--mode research` 或 `--role` 核对已有目录，不重复初始化。按目录启停、诊断、核对状态与冷恢复。使用 [tests/research_service_acceptance.py](../tests/research_service_acceptance.py) 验收已集成的同版构建。 |
| [scripts/research.py](research.py) | 先查[研究任务入口](../docs/research-workflow.md#研究任务入口)。支持本地登记、报告读取和隔离演练。原有节点按[历史任务说明](../docs/distributed-research.md)核对角色。 |
| [tests/research_acceptance.py](../tests/research_acceptance.py) | 使用当前锁定的构建产物，核对 Web、独立节点、命令行和合成报告。可加 `--browser` 验收同源页面。 |
| scripts/dev.sh build | 在开发实例执行 `scripts/fertile build`，支持 `--ref` 和 `--stage-only`。 |
| scripts/bootstrap-box.sh | 按 deploy/toolchain.env 安装持久工具和 PostgreSQL。重新执行可恢复系统包。`--system-packages` 输出当前发行版的 apt 包名。`--frontend` 只安装 Node.js 和 pnpm，生成独立的 `frontend-env.sh`。 |
| scripts/check-toolchain.sh | 检查版本与可执行文件的安装前缀。 |
| scripts/setup-supervisor.sh | 将锁定的 PyYAML 和 Supervisor 安装到 `$FERTILE_ROOT/tools/supervisor`，供 `scripts/healthwatch` 和 `scripts/fertile` 的 Python 控制端使用。详情见 [控制端 Python 依赖](../deploy/linux-server.md#控制端-python-依赖)。 |
| scripts/fertile build [--ref SHA] | 从指定总仓提交的 gitlink 构建 finance、web、前端，校验产物并原子切换 current。 |
| scripts/fertile build --stage-only [--ref SHA] | 复用构建与制品校验，将下一发布保存在 `releases/` 待选择。 |
| scripts/fertile container | 以 tini 管理前台 supervisord，作为容器入口加载同一进程清单。 |
| scripts/fertile up / ensure / down | supervisord 依序启动、恢复、逆序优雅停止服务。已有实例的启动与恢复经 [Ruler 重启检查](../ops/ruler-runbook.md#重启与外部入口) 选择版本和目标。 |
| scripts/fertile install-systemd --root PATH --user USER --group GROUP | 管理员为选定发布安装核心服务 unit，启用 `fertile.target` 开机启动。 |
| scripts/fertile uninstall-systemd --root PATH | 管理员停止并停用该实例的 `fertile.target`，移除本仓库安装的 unit。 |
| scripts/fertile verify-systemd | 渲染并静态检查样例 unit。若有 systemd-analyze 则执行 verify。 |
| scripts/fertile status --json | 读取已安装 systemd 实例或 supervisord 的进程状态，以及 HTTP live / ready 结果。 |
| scripts/fertile restart SERVICE / logs SERVICE | 操作当前实例所属守护器，分别重启服务或读取近 100 行日志。systemd 模式日志来自 journal。 |
| scripts/fertile hot-upgrade SERVICE SHA --hook PATH | 验证兼容性，完成指定进程的候选就绪或停写交接，记录服务发布指针。`--migrate` 供隔离演练，`--rollback` 仅用于无新增迁移且新版未写过旧版目标库的兼容回退。[热回退条件](../deploy/hot-upgrade.md#升级与兼容回退) |
| scripts/fertile hot-upgrade-status [--json] / hot-upgrade-reconcile ID --hook PATH | 读取热升级事务或在核对实际进程、租约和发布指针后确认中断结果。详见[热升级与本机接口](../deploy/hot-upgrade.md)。 |
| `finance-api check-market-radar` | 在选定 API 的同一运行环境内离线检查[市场雷达](../docs/configuration.md#市场雷达)配置、来源和已有目录。由托管启动与升级预检调用。 |
| scripts/fertile data-root | 输出当前环境与 `config/runtime.env` 解析出的 finance 数据根。 |
| scripts/paper-report | 在同一发布和数据根只读核对最近 1 至 60 天的巡检、雷达、决策与模拟委托，默认 30 天。支持 text、html 和 json。见 [Paper 试跑](../ops/paper-trial.md)。 |
| scripts/healthwatch | 采样本机健康状态、记录告警并调度备份。未来生产服务器可通过 `FERTILE_PUBLIC_ORIGIN` 或巡检覆盖文件显式启用 HTTPS 就绪探测。详见 [巡检与告警](../ops/monitoring.md)。 |
| scripts/fertile rollback SHA | 校验既有版本并切换，重新加载受影响服务。共享目标仅适用于无新增迁移、数据兼容且新版未写过目标库的回退。 |
| scripts/fertile rollback --switch-only SHA | supervisor 已停时，校验既有版本并切换 `current`。含新增迁移的发布先恢复迁移前备份至 `data-paper-rollback-<sha>` 和 `web_rollback_<sha>`，随后用这一对目标运行旧发布。[隔离恢复流程](../ops/ruler-runbook.md#从升级前快照回滚并切回新版) |
| scripts/backup.sh | 将活动库、队列、catalog 和公开配置备份到持久目录。 |
| python3 scripts/backup_remote.py full / hourly | 用 age recipient 公钥加密独立日全量或基于已验证父点的小时增量，经 rclone 上传。 |
| python3 scripts/backup_remote.py status [--cached] | 分别报告依赖本机发布记录的恢复水位和独立可信副本覆盖的整盘恢复水位。`--cached` 使用上次远端观测并复核对应副本记录。 |
| python3 scripts/backup_remote.py restore POINT --identity PATH --target-data-root DATA --target-database NAME | `POINT` 使用确切点 ID 或 `latest`，`--identity` 指向运行根、工作树和所有备份输入目录外的一次性私钥文件。正式恢复要求所选链匹配可信发布记录。也可改传 `--snapshot-to PATH` 解包独立快照。缺少可信发布记录时，解包结果仅供隔离检查。 |
| python3 scripts/backup_remote.py prune | 在有近期成功恢复凭据时按日、周和父链规则清理远端。详见 [异地备份](../ops/backup.md#私人-google-drive-加密备份)。 |
| scripts/restore.sh SNAPSHOT --target-data-root PATH --target-database NAME | 校验快照并恢复到显式目标。`--dry-run` 只读校验，在指定目标时也检查占用。`--overwrite` 在正式恢复时允许覆盖，在 dry-run 时警告非空目标的处理方式。`--target-research-root` 单独指定研究 catalog。参见 [备份操作](../ops/backup.md)。 |
| scripts/check-submodules.sh [--ref BRANCH] | 检查三个 gitlink、干净的递归工作树、远端分支上已推送的提交，默认 main。 |
| `python3 -I -B scripts/check_bumpversion.py --event "$GITHUB_EVENT_PATH"` | 在 PR 的合并检出中核对基准与合并树。普通 PR 保留正式锁和版本记录。获准准备版本时，按 [bumpversion 规则](../docs/release.md#普通集成与版本准备)检查同仓分支、目标、版本递增、配套记录与改动范围。 |
| scripts/contract-diff.sh --check-integration-pins / --check-pins | 前者核对集成来源和快照，须配合完整导出检查。版本 PR 还须通过后者的精确来源校验。 |
| scripts/contract-diff.sh | 从两个生产者代码导出 OpenAPI，校验 finance 流契约，并重跑两端客户端生成检查。 |
| scripts/release.sh --dry-run | 从 Git 和 GitHub 读取版本、包含的提交与 PR、关闭 issue，向标准输出写入预览。 |
| scripts/release.sh --write | 仅在获准的同一版本 PR 内使用。先提交必要的锁定变更并验证集成，再提交递增的 VERSION，最后运行此命令生成 RELEASES.md。 |
| scripts/release.sh --check | 复核发布记录与 GitHub 合入记录、版本及精确契约来源，保持文件不变。 |

服务使用 [部署清单](../deploy/service.yaml)。systemd 的安装和切换步骤见 [普通服务器部署指南](../deploy/linux-server.md)，压测盒子操作、备份与故障处理见 [Ruler 手册](../ops/ruler-runbook.md)，系统版本规则见 [发版文档](../docs/release.md)。

`data-guard.py` 提供 Git 索引、push 记录、CI 提交范围、私有目录和公开报告检查。钩子安装与共享规则见 [四仓数据发布政策](../docs/data-policy.md)。

接口不变的祖先升级需通过实际导出内容的比较。T3a 的 W6 锁定 finance `fc5e153`，U6 锁定 web `6e5fd80`。契约检查核对两个生产者的导出及下游客户端。[契约验证流程](../contracts/README.md#验证)

本机压力测试与部署复验使用 `tests/e2e-smoke.sh local --paper-only`，其中覆盖根路径 `/NOTICE` 和第三方许可证路径。手工核对响应与静态制品的方法见 [第三方许可证复验](../ops/ruler-runbook.md#第三方许可证复验)。公网巡检按默认配置跳过。

## 本机历史验收

官方四窗口验收使用 finance 的一次性入口 `fertile_finance.isolated_historical_job`。它从独立数据根和研究根启动专用 API 与 worker，并向空闲的环回端口提交。`tests/e2e-smoke.sh local` 的研究回测模式、`/backtests` 页面上的提交和经 8090 的 POST 都会写入现网队列，冒烟脚本还会先提交示例回测。[隔离验收官方四窗口历史作业](../ops/ruler-runbook.md#6-隔离验收官方四窗口历史作业)

本机验收期间禁止修改 `runtime.env` 或 `env.sh`、重指 live API 或 worker、重启 live 服务，以及对 `data-paper` 或现网库 `web` 执行正式恢复。禁止运行 `scripts/fertile up`、`ensure`、`ensure-up`、`down` 或 `rollback`，这些命令会管理现网服务，并可能拉起 healthwatch 或调用 `ensure`。
