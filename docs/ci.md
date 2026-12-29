# 日常 CI 与版本验收

> **治理切换**　下文的版本与手动验收流程适用于未启用候选路由的仓库。按 [ADR-0225](adr/ADR-0225-release-candidates.md) 完成保护、隔离和迁移并将 `FERTILE_CANDIDATES` 设为 `enabled` 后，升版 PR 只做轻量校验和锁验证。完整生产检查随受保护的候选 SHA 执行，所有者一次审批后按[候选发布手册](candidate-delivery.md)创建附注标签并签名发布。生产部署仍需单独授权。

[Cross-repository integration](../.github/workflows/integration.yml) 的 `plan` 打印该提交应执行的作业，`Fertile checks` 按清单汇总。先确认最新提交与目标分支，再查必检是否成功。普通 PR、普通主线推送及新增文件都不会自动触发三组件构建、整机演练或双系统安装。没有定时全量任务。

## 总仓触发范围

| 事件 | 实际检查 |
| --- | --- |
| PR 打开、重新打开、提交更新、修改目标分支 | 校验事件父提交和正式锁，运行文档、链接、Skill 元数据、PR 说明、制品范围及数据防护。非纯说明改动加静态检查、单测和相关专项。 |
| 仅编辑标题、正文或转为可评审 | 仍核对事件、锁和基础项，结果显示为 `PR metadata`，不能替代代码检查。 |
| 普通 `main` 或 `ha-runthrough` 推送 | 比较推送前后的完整 Git 树，核对正式锁、文档和数据防护，按同一轻量规则选择代码检查。 |
| 获准的 `issue-<正整数>-bumpversion` PR | 通过版本范围核验后，运行基础项、所有专项、开发环境安装、系统守护、备份恢复、三组件集成、契约及客户端重生成。 |
| 版本合入 `main` | 运行日常检查。另由[生产发布验收](../.github/workflows/release-validation.yml)复核版本差异并在最终提交上执行候选和 Ubuntu、Debian 两次全新源码安装。无需再跑一次 PR 的跨仓集成。 |
| 手动复验 | 显式运行集成可同时运行全部专项、跨仓集成及生产演练。`run_t7` 额外启用集成环境中的 T7。生产验收始终含完整 T7。也可单独手动运行生产验收。 |

日常代码检查包含 Ruff、Pyright、契约快照、分类器、锁校验、发布门禁、研究、主机配置和进程管理的离线测试。涉及主机、研究或调度状态时，`status` 只取锁定的 Finance 源码，运行状态、合成闭环和通道测试。巡检与网关改动分别增加 `healthwatch`、`gateway` 离线检查。新增工作流、新脚本、混合改动和未映射文件至少执行代码检查。改名同时检查新旧路径，删除取旧路径，文件模式也参与比较。缺少基准、分类错误或正式锁越界时阻断通过。

只改一个输入也应在 PR 和主线推送的 `Selected checks` 中看到相应专项。例如以下变更都保留文档、数据防护和静态检查。

| 变更示例 | 额外作业 | 核对内容 |
| --- | --- | --- |
| `deploy/healthwatch.yaml`、`deploy/service.yaml`、巡检依赖或备份调度、账户、期权历史、Paper 测试入口 | `healthwatch` | 默认参数、备份命令和离线业务测试 |
| `deploy/ibgateway/` 下的文件、`deploy/ibkr.env.example`、`scripts/ibkr_config.py`、`deploy/toolchain.env` | `gateway` | 网关只读配置、回环限制编译和 Java 包装器 |
| `tests/production_test.py`、`tests/host_research_test.py` | `status` | 使用锁定的 Finance 源码复查调度与主机状态 |

维护专项时，在[分类器](../scripts/ci_impact.py)的 `WORKFLOW_TESTS` 登记工作流直接运行的测试，在 `GROUPS` 登记额外输入。[路由测试](../tests/ci_impact_test.py)读取集成作业和复用工作流，双向比对直接测试入口，并检查命令中写明的脚本和配置是否选中对应作业。测试内部读取的配置、辅助脚本等依赖仍需显式登记。

## 版本准备

候选构建前，在已递归检出、包含历史标签与提交的总仓运行 `bash tests/build-legacy.sh --check-inputs`，几秒内即可核对升级演练所需的旧环境。该命令只读本地 Git 对象和依赖文件，不申请主机或重编译。旧版 `v1.0.0` 与新版必须使用相同的工具链、Nautilus 提交和原有依赖记录，包括构建组、来源、版本和文件摘要。新版应用可新增独立的固定版本依赖。既有包有改动或缺失时立即停止，不能用新版锁覆盖历史锁。

完整演练仍使用旧版自身的锁构建。根据旧环境实际安装的包，逐项核对离线候选中的文件名、版本和 SHA-256。隔离主机只在临时解包目录中筛出这一组 Wheel，再安装旧版并验证依赖。新版保留全部研究和采集依赖。离线安装、升级、异常恢复与回滚仍须单独通过。演练用的旧版包不会随候选发布。

[打包版期权采集验收](../tests/option_history_test.py)在临时目录规划一条历史任务。缺少主机采样时应保持排队，尝试次数为零，本机模拟终端收不到请求。随后用[主机采样器](../scripts/production_backfill.py)写入短期有效的合成余量，核对同一任务确实收到拒绝、重试后落库，并从 Web 读取结果。该测试不连接外部行情服务。排查时应同时看 `attempted` 和 `failures`，失败计数为空也可能表示任务尚未执行。

普通 PR 保持 Finance、Web、Frontend 三个 gitlink、两份正式 OpenAPI、双模式 Wheel 锁、VERSION 和 RELEASES.md 原样。新版子仓在独立检出中联测，记录候选完整 SHA、依赖、结果和启用条件。只有获得版本准备授权后，才可以从同仓版本分支向 main 提交版本 PR。按[正式锁校验](../scripts/check_bumpversion.py)递增 VERSION 并生成 RELEASES.md，保留既有历史，允许组件指针不变。Web 迁移终点和 Finance 的 Nautilus 字段须与对应指针联动。业务改动单独提交。

准备版本时先在各子仓运行完整验证，核对实际运行的 `head_sha` 与拟锁定版本。对尚未包含新工作流的历史提交，按该提交已有的完整验收记录核实。普通提交的快速检查不能替代完整验证。

| 仓库 | 日常核对 | 版本准备时的手动入口 |
| --- | --- | --- |
| Finance | `Finance CI summary` | [完整验证](https://github.com/viramoon/finance/actions/workflows/full.yml)和[独立双模式 Wheel](https://github.com/viramoon/finance/actions/workflows/nautilus-wheel.yml)，复用时核对精确来源与制品摘要 |
| Web | `Web CI` | [服务、数据库和客户端](https://github.com/viramoon/web/actions/workflows/service.yml) |
| Frontend | `check` 和文档检查 | [完整构建和浏览器](https://github.com/viramoon/frontend/actions/workflows/frontend.yml) |
| Agent | 文档、Skill 元数据、历史和数据防护单测 | 没有独立重型验收 |

版本 PR 的跨仓集成在安装好的隔离环境内测试 gitlink 对应的 Finance。支持决策时钟时运行 `tests/research_candidate.py` 复核迟到数据、报价与输出证据。具备三源模块时运行 `tests/market_candidate.py` 核对双副本、开发与留出分区。均使用本地合成数据。旧版模块不存在时沿用原有集成演练。

发布前按[发版手册](release.md)核对独立生产验收。只有独立生产工作流的 main 推送或 main 手动完整验收可作为证据。PR 结果和集成演练制品不能用于正式提升。打标签、签名、发布与部署分别核准。

## 必检和回退

汇总拒绝重复的计划项。普通集成须包含文档和数据防护作业，手动全量集成按专用清单核验。生产验收汇总要求计划同时包含候选和两项安装，空计划无法通过。计划内的作业失败、被取消、被跳过或缺失均阻断通过。只有明确排除的作业应为 skipped。两项安装各自保留名称，环境与守护复用工作流还检查末步输出。新提交只取消同仓、同工作流、同 PR 的过期代码运行。手动重跑与非 PR 运行按运行编号隔离。

[发布校验](../scripts/release_approval.py)独立要求 `plan`、`candidate`、`source-install (debian)`、`source-install (ubuntu)`、`Production checks` 各成功一次。API 总数和返回条数都必须是五，提交、运行号及尝试号须逐项一致。缺失、重复、改名、多余、超时或混用记录均阻断提升。先核对工作流及清单，再对获准的提交重跑全部作业。增删或改名时同步更新独立清单与[发布测试](../tests/release_gate_test.py)。

迁移分支保护前，用文档与代码 PR 核对上下文和失败场景。复用工作流可能给作业名加前缀，先确认旧必检有兼容汇总，再切换到稳定汇总。按需运行的任务和元数据汇总不适合作为所有提交必检。回退通过独立 PR 恢复触发器、测试与文档，保留锁校验、数据保护和生产证据要求。

## 验证和测量

在有 PyYAML 的 Python 3.12 环境执行。路由测试在临时 Git 仓库回放普通提交、删除、改名、分支来源、版本 PR、最终主线、部分版本变更和手动复验。

```bash
python3 -I -B tests/ci_impact_test.py
python3 -I -B tests/bumpversion_test.py
python3 -B tests/data_policy_workflows_test.py
python3 -I -B tests/release_gate_test.py
actionlint .github/workflows/*.yml
```

日常检查目标为 5 到 10 分钟。按仓库与事件分别记录首个作业等待时间、首次执行到最后一项必检结束的时间、累计 runner 分钟、取消次数和端到端中位数及 P95。按运行编号和尝试去重，跳过的作业不计执行时间。路径回放只能说明任务选择，实际耗时以远端记录为准。
