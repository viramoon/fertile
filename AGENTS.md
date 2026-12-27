# 编码 agent 工作规范

开始工作先读本文件、关联 issue 的最新方案和评论，再按[四仓模块地图](docs/agent-map.md)、[研究流程](docs/research-workflow.md)和[数据字典与排错](docs/research-operations.md)定位调用者、权限及验证命令。issue #1 的「方案 v2」与下文的初始化范围仅适用于当时的初始化任务。

跨仓改动按当前 gitlink 核对 [Finance](https://github.com/viramoon/finance/blob/main/docs/agent-map.md)、[Web](https://github.com/viramoon/web/blob/main/docs/agent-map.md) 和[前端](https://github.com/viramoon/frontend/blob/main/docs/agent-map.md)的模块说明。数学工具先查 [Finance 数学索引](https://github.com/viramoon/finance/blob/main/docs/math-index.md)。

## 任务与交付

- 一个任务对应一个 issue；一个 agent 会话只做一个 issue，越界改动另开 issue。
- 分支命名为 `issue-<号>-<简述>`。禁止直接推送 `main`，所有变更必须走 PR，CI 必须通过后才能合并。
- 开发中测出的问题在本分支修复到测试通过，不另开 issue；issue 只记录需求和现网问题。
- PR 描述必须含 `Closes #<号>`、改动说明、测试结果以及开发中问题的解决过程。逐条核对 issue 的验收标准。
- 代码变更必须在同一个 PR 同步更新文档；仓库文档是当前事实（current truth），仓库之外不维护第二份文档。
- 方案改版以 issue 评论追加，写明改了什么、为什么，保留原文作为历史；重大决策使用 [ADR 模板](docs/adr/TEMPLATE.md)。

## 硬规则

- 不许为了让测试通过而削弱、删除、绕过或改写测试；修复导致失败的问题。
- 生成的文件（OpenAPI 快照、生成的客户端等）只能通过生成器或导出流程修改，禁止手改。
- 不做与本 issue 无关的顺手重构。
- finance、web 的价格、数量、金额等交易相关数值必须用精确类型（定点 / Decimal / 项目领域类型），不用浮点；跨接口传输也必须保留精度。
- 本仓库专属 Codex skill 放在 `.agents/skills/<名字>/SKILL.md`，元数据必含 `name` 和 `description`；通用 skill 在 [agent](https://github.com/viramoon/agent/tree/main/skills) 维护，不在各仓库复制。

## 历史初始化范围与日常校验

issue #1 只写中文文档和仓库组织结构，允许最小文档检查 CI；不写 Rust / Python / TypeScript / JavaScript 实现，不添加 Cargo.toml、package.json、pyproject 等构建配置。未来目录只放 README 说明，未定项写 `TBD` 并说明要填什么，不能把设计占位当成已运行的能力。

提交前检查必需文件、非空内容、相对链接、YAML 格式、文档一致性和 `git diff --check`；PR 上的文档检查必须通过。详细知识放置规则见 [docs/README.md](docs/README.md)。

## 开发与部署

系统入口仅推荐 `sudo ./install.sh production` 和 `sudo ./install.sh research`。生产机在本地 Web 配置，研究机只运行离线 worker，禁止把生产密钥、采集或委托入口带入节点。升级不得自动重置许可、账本和任务。

开发工作站使用 `./scripts/dev.sh setup`、`./scripts/dev.sh doctor`、`./scripts/dev.sh build` 和 `./scripts/dev.sh test`。也可单独执行 `check-frontend`、`check-web`、`check-finance`、`check-scripts`、`check-contracts`。验证当前工作树，不自动切换子模块。部署与开发环境分开，安装和迁移遵循[安装说明](deploy/installation.md)。

## 总仓库专属规则

- 普通 PR 按总仓已锁定的 Finance、Web 和 Frontend 验证。禁止顺带更新子模块指针、总仓 OpenAPI 快照、双模式 Wheel 锁、`VERSION` 或 `RELEASES.md`。不能为了通过 CI 把子模块切到最新主线。
- 需要新版子仓时，另用临时检出联测，在 PR 写明候选提交、依赖、验证结果和启用条件。保留原组合的检查。依赖未满足的功能保持关闭，无法兼容时等发版集成。
- 只有明确获准准备版本的 `issue-<号>-bumpversion` → `main` PR 可以更新正式锁。先合入子仓，固定已验收且位于对应主线历史的提交。指针、配套制品记录和版本变更在同一个 PR 送审，禁止夹带业务代码。见[决策与验证](docs/adr/ADR-0182-bumpversion.md)。
- 不许手改 RELEASES.md 的发版条目或 contracts/ 下的 OpenAPI 快照；只能通过发版脚本或代码导出流程更新。初始化只创建 RELEASES.md 的说明，不伪造条目或快照。
- 只有 fertile 对外带版本号。版本 PR 先按需更新指针、核对双模式 Wheel 和集成结果，再递增并提交 `VERSION`，最后提交脚本生成的 `RELEASES.md`。准备版本、打标签、发布和生产部署分别核准。发布 PR 的 CI 通过并合入后，只对获准的合入提交打 vX.Y.Z。子仓由 gitlink 锁定。Maas · Ruler 按 fertile tag 部署和回滚。详见[发版规则](docs/release.md)。
- 服务部署以本仓库 deploy/ 为唯一准绳；不创建 deploy/versions.yaml。子模块检查、契约比对和发版脚本的用法见 [脚本说明](scripts/README.md)。
