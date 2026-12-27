# 按实际改动选择 CI

总仓 PR 的入口为 [Cross-repository integration](../.github/workflows/integration.yml)。先看 `plan` 打印的检查清单和 `Fertile checks` 汇总。每个 PR 单独执行文档、相对链接、Skill 元数据、关联 issue、制品范围和数据防护。分类器读取完整 Git 树，核对合并提交与事件的两个父提交。删除取旧路径，新增取新路径，改名同时取两端，混合改动合并各项检查。比较包括文件模式和 gitlink，无需获取子仓就能[核对正式锁](../scripts/check_bumpversion.py)。

只有明确获准准备版本，才可以从同仓 `issue-<正整数>-bumpversion` 向 main 发起版本 PR。须在同一个 PR 递增 VERSION 并生成 RELEASES.md，保留历史和精确组件来源。允许原指针不变。Web 迁移终点和 Finance 的 Nautilus 版本字段须和对应指针联动。业务实现单独提交。分支名、CI 结果都不授予打标签、发布或部署权限。普通 PR 保持三个 gitlink、两份正式 OpenAPI、双模式 Wheel 锁和两个发版记录原样。新版子仓只在独立检出联测，在 PR 中记录完整 SHA、依赖、结果及启用条件。

## 总仓作业去向

| 范围 | 触发的检查 |
| --- | --- |
| L0 普通非可执行说明、AGENTS.md、仅有 Markdown 的 Skill | 基础检查及汇总。保留文档中的工作流、回退和升级手册回归。修改标题、正文或转为可评审时使用独立的 `PR metadata` 汇总。变更目标分支须按新基准重算。 |
| L1 状态脚本或闭环测试 | `static` 跑 Ruff、Pyright 和门禁回归。`status` 只取锁定的 Finance 源码，跑调度器、账本与缺口状态测试和合成闭环。巡检与观察改动另选 `healthwatch`，含账户、通知、故障与 Paper 替身。 |
| L2 契约导出、来源检查、数据库及跨仓测试 | `integration` 核对公开提交、递归锁和契约来源，构建三个组件、重生成两套客户端，跑 Colab、研究节点、T3、F12、Paper、队列、WAL、迁移、回放和服务恢复。保留原有缓存校验和清理。涉及集成或生产的 `static` 同时跑交付、主机与节点回归。 |
| L3 开发环境、进程、网关和恢复 | `bootstrap` 保留开发诊断、Ubuntu 安装与 Debian 依赖检查。`supervisor` 保留失败切换、重启和原生 systemd 演练。`gateway` 保留离线 IB 校验。备份与诊断选 `recovery`，运行 PostgreSQL、Parquet、SQLite、加密远端及 WAL 恢复。网关、升级和备份路径加生产验收。 |
| L3 安装器、权限、交易风控、工作流、分类器和未映射输入 | 全量专项、集成及生产验收。特殊文件类型、空差异、无前序树的推送同样从严。事件不符、分类异常、结果缺失均阻断通过。 |
| L4 获准的版本 PR，含补丁 | 全量检查，精确来源及记录复核。调用[生产验收](../.github/workflows/release-validation.yml)，执行双模式 Wheel 校验、完整构建、T7、业务与浏览器验收、双系统安装、迁移、故障与回滚。 |
| L5 正式合入 | main 推送按 before 与 after 的净变化复验。独立的生产工作流对最终 SHA 判定范围。版本合入必跑候选和两项全新源码安装。 |

普通 main 推送的两个入口只由独立生产工作流调度整机验收。无关的生产作业按计划跳过，不能用于发布。手动运行集成可做全量复验，`run_t7` 额外启用集成环境中的 T7。生产验收始终含完整 T7。原有手动专项入口保留。`ha-runthrough` 保留集成与专项演练。

每天 UTC 02:37 检查 main。同一提交已有成功的夜间回归就不再启动重任务，失败可重跑。PR、夜间和手动集成的制品均不能用于正式提升。需要重新收集发布证据时，在最终 main 提交上整体重跑独立生产验收。遵循[发版手册](release.md)，按同一运行及尝试核验所有作业、候选包和摘要，另行核准发布。

## 分仓与合并检查

| 仓库 | 文档以外的选择 | 对应汇总或必查项 |
| --- | --- | --- |
| Fertile | 见上表和[分类器](../scripts/ci_impact.py) | `Fertile checks`。生产运行另看 `Production checks` |
| Finance | 独立 Python 单测、Rust API 及读流、源码与风控演练、构建输入的双模式 Wheel 和审计 | `Finance CI summary`，正式 Wheel 仍由独立工作流提供 |
| Web | 离线工具单测、服务与 PostgreSQL、按上游来源再生成客户端 | `Web CI` |
| Frontend | 静态与单测、核对 Web 来源和构建、界面及权限相关的浏览器回归 | `check` 和文档检查 |
| Agent | 沿用文档、Skill 元数据、历史及数据防护单测 | 文档检查和数据入仓防护 |

新提交只取消同仓同工作流同 PR 的旧代码运行。手动重跑和非 PR 运行按运行号隔离。汇总无条件执行，逐项比对预期结果。必跑项失败、被取消、被跳过或缺失均阻断。只有计划外作业预期为 skipped。操作系统安装分两个独立作业，保留原有作业名称，防止汇总掩盖任一安装缺失。

迁移必检前先用文档与代码 PR 核对上下文。复用工作流可能给原作业名加前缀。若原名已设必检，先保留同名的兼容汇总，待管理员验证新汇总同时覆盖成功和失败场景后再切换。不要把仅按需运行的子作业或只在编辑时出现的汇总设为所有提交必检。回滚经新 PR 恢复原触发器、配套测试及文档，保留正式锁检查、数据防护和同次验收要求，复核上下文后再移除新汇总。各仓可以独立回退，无需推进子模块或改版本。

## 回放和测量

在有 PyYAML 的 Python 3.12 环境执行。最后一行依次回放状态修复和补丁发版，输出可选作业。基础检查由 PR 事件另外加入。

```bash
python3 -I -B tests/ci_impact_test.py
python3 -I -B tests/bumpversion_test.py
python3 -B tests/data_policy_workflows_test.py
python3 -I -B tests/release_gate_test.py
actionlint .github/workflows/*.yml
PYTHONPATH=scripts python3 -B -c 'import ci_impact as c, subprocess as s; print([sorted(c.changed_checks(s.check_output(["git","rev-parse",rev+"^"],text=True).strip(),rev)) for rev in ("2ef414d","591c387")])'
```

按仓库、层级及事件分别统计。按运行号和尝试去重，取 Actions 运行元数据及 `attempts/<尝试号>/jobs` 的所有分页。一次 PR 样本从同一提交首个触发时间到最后一个必需检查结束。排队取首个作业开始减触发时间，执行窗口取结束减首次开始。记录成功样本数、排队及执行用时、端到端中位数和 P95。累计执行分钟为各实际运行作业耗时之和，包含并行时间。取消尝试单列次数和消耗，跳过不计。按缓存类型从恢复步骤或 `NATIVE_WHEEL_CACHE_HIT` 统计命中与查询次数，缺少日志时标记未知。只用同类实际样本比较，单次路径回放不能证明提速。
