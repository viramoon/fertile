# 文档与知识放置规则

接手任务从[四仓模块地图](agent-map.md)开始。研究流程、合成验收与具体命令见[从资料到报告](research-workflow.md)，权限、数据字典、异常和交接清单见[研究运行与排错](research-operations.md)。公式、单位、预热和反例由 [Finance 数学索引](https://github.com/viramoon/finance/blob/main/docs/math-index.md)维护。

| 载体 | 保存什么 | 更新方式 |
| --- | --- | --- |
| issue | 需求原话、实现方案和验收标准，作为历史记录 | 方案改版不覆盖原文，以评论追加版本、变化和理由，例如 v2 |
| PR | 怎么实现、测试结果、开发中问题及解决过程 | 关联 `Closes #<号>`，按验收标准自检 |
| 仓库文档 | 当前事实（current truth）与明确标注的设计 | 行为发生变化时，在同一个 PR 更新对应文档 |
| ADR | 重大决策、背景、备选和后果 | `docs/adr/ADR-<编号>-<标题>.md`，使用 [模板](adr/TEMPLATE.md)，后续变更另记 ADR |

原始需求与历史讨论留在 issue，PR 说明实现过程，文档只保留当前结论；仓库之外不维护第二份文档。文档统一用中文。目录中的 README 说明职责与边界，不代表该模块已经实现。

`TBD` 必须紧跟待确认事项、确认依据或负责阶段，不能用空文件代替说明。deploy/service.yaml 和 deploy/services.yaml 给出运行清单。普通服务器按部署指南操作，云盒子按 Ruler 手册和各服务 RUNBOOK 部署。

## 文档检查与初始化历史

普通 PR 需填写 `Closes #<号>` 和测试结果。全仓必需文件、Markdown、相对链接、YAML 和制品上传检查持续执行。已单独审查的分批指针更新还须满足[精确的 gitlink 条件](../contracts/README.md#分批指针验收)。

`issue-<正整数>-init` 分支还要核对初始化范围。文档工作流要求 GitHub 事件中的完整基准 SHA 与合并检出的第一父提交一致。只检查本次变动，改名按删除和新增分别核对。允许普通非可执行的 `.md`、`.yaml`、`.yml` 文件和根目录的 `VERSION`、`.gitmodules`，拒绝符号链接和 gitlink。

[最初的初始化任务](https://github.com/viramoon/fertile/issues/1)按方案 v2 只建立中文文档、仓库结构与最小文档检查 CI。当时不写 Rust、Python、TypeScript、JavaScript 实现，不添加 Cargo.toml、package.json 或 pyproject 等构建配置。预留目录只放 README，未定项以 `TBD` 注明待填内容。RELEASES.md 只写说明，不生成发版条目和契约快照。

## 系统共同约定

| 仓库 | 在 fertile 系统中的职责 |
| --- | --- |
| [fertile](https://github.com/viramoon/fertile) | 金融看板 + 自动交易系统的总仓库；初始化、集成、监控、运维和发布 |
| [finance](https://github.com/viramoon/finance) | 主项目；基于 NautilusTrader 的策略、数据采集、交易、回测和 HTTP API |
| [web](https://github.com/viramoon/web) | axum 后端网关；调用 finance HTTP API，管理 PostgreSQL 业务与博客数据，托管前端静态文件 |
| [frontend](https://github.com/viramoon/frontend) | React + TypeScript + Vite 单页应用；只调用 web |
| [agent](https://github.com/viramoon/agent) | 独立的开发流程知识库；通用 skill、prompt、工作流、评估和复盘 |

fertile 以 git submodule 引入 finance、web、frontend；agent 是独立仓库，不是 submodule。常驻进程包括 finance-api、collector、回测 worker 和 web；frontend 构建产物由 web 托管，不单独起服务。

- **发布**由 fertile 统一管理。普通 PR 保持正式锁，候选组合在独立检出中验证。子仓先通过 PR 合入主线，只有获准的 `bumpversion` PR 才更新总仓指针、配套契约和 Wheel 锁，核对集成结果后在同一个 PR 中递增 `VERSION` 并生成 `RELEASES.md`。标签与正式发布须另外批准，仅总仓打标签。部署和回滚按总仓标签还原各组件。详见 [fertile 发版规则](release.md)。
- **部署**：服务部署以 [fertile deploy/](https://github.com/viramoon/fertile/tree/main/deploy) 为唯一准绳。agent 的 deploy-map.yaml 只管 skill / prompt / 工作流分发，涉及服务只引用 fertile。
- **契约**：finance、web 的 OpenAPI 从代码导出（Rust 侧用 utoipa），快照存放于 [fertile contracts/](https://github.com/viramoon/fertile/tree/main/contracts)，CI 比对差异；不手写契约，不手改生成客户端。web ↔ finance 走 HTTP，frontend 只调用 web。实际导出和再生检查使用 scripts/contract-diff.sh。
- **配置**：部署环境使用 `config/base.yaml` + `config/cloudbox.yaml` 或 `config/stable.yaml`，profile 与运行模式是两个独立维度。finance 的运行模式为 Backtest / Sandbox / Live。IBKR 只读账户模式默认 paper，live 需要显式配置专用用户名和账户白名单。[账户配置](configuration.md#ibkr-账户模式)
- **路径与恢复**：云盒子只有 `/home/box` 按持久处理。普通服务器 `stable` 默认使用 `/var/lib/fertile`。两种模式均可覆盖持久根，工具和服务状态从该根解析。云盒子环境约束见 [ADR-001](adr/ADR-001-cloud-box-network-constraints.md)。
- **健康**：finance、web 提供 `/healthz`，区分 `live`（进程存活）与 `ready`（关键依赖可用且数据新鲜）。web/frontend 故障不影响 finance 交易核心，finance 不依赖 Cloudflare Tunnel。

## 本仓库文档索引

- [系统架构](architecture.md)
- [稳定根、实际合约、清单迁移与逐笔核对](../ops/market-contracts.md)
- [分布式研究、Paper 回放与周报验收](distributed-research.md)
- [双机自动研究的部署、授权与恢复](../deploy/research-service.md)
- [研究任务认领、回退与四仓验收](research-acceptance.md)
- [受管矩阵程序的审批、采信与回收](hosted-matrix.md)
- [研究协议和预算决策](adr/ADR-0160-research-admission.md)
- [生产机 Drive 任务与分源历史调度](adr/ADR-009-production-drive.md)
- [本地调度与独立评价的决策](adr/ADR-008-research-service.md)
- [按角色运行研究工具的决策](adr/ADR-007-research-tools.md)
- [部署与迁移边界](deploy-topology.md)
- [CI 触发矩阵、检查迁移与测量](ci.md)
- [唯一发版规则](release.md)
- [环境与网络约束](adr/ADR-001-cloud-box-network-constraints.md)
- [唯一服务部署来源](../deploy/README.md)
- [聚合服务清单](../deploy/service.yaml)
- [普通服务器部署](../deploy/linux-server.md)
- [热升级与本机接口](../deploy/hot-upgrade.md)
- [重启重建](../deploy/bootstrap.md)
- [运维索引](../ops/README.md)
- [代码导出快照](../contracts/README.md)
- [v1 T3c（#60）第 3 批及此前跨仓集成与隔离验收](v1-integration.md)
- [部署与校验脚本](../scripts/README.md)
- [自动发布记录说明](../RELEASES.md)
- [当前版本](../VERSION)

- [开发环境与 CI 策略](dev-environment.md)
- [配置与密钥](configuration.md)
- [四仓数据发布政策与接入](data-policy.md)
- [Gateway 方案](ibkr-gateway.md)
