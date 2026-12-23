# fertile 系统架构

fertile 是金融看板 + 自动交易系统的总仓库，负责初始化、集成、监控、运维与发布。finance、web、frontend 通过 submodule 绑定精确 commit；agent 是独立流程知识库，不是 submodule。

```text
本机浏览器 → web（axum，API + frontend 静态文件）→ HTTP → finance api
              ↓                                           ↕（持久化状态）
        PostgreSQL app / blog                   worker / collector → 回放或只读 IB Gateway
                                                     ↕
                                              Nautilus Parquet catalog
研究 / 回测（Rust + Python / PyO3）← 历史 catalog

agent → 通用 skill / prompt / 工作流分发（不是业务服务部署）
fertile deploy/ → 服务拓扑与环境配置；fertile tag → 部署与回滚单位
```

finance 以 NautilusTrader 为依赖、不 fork；Rust 内核和 Python 接口承担交易 / 回测基础，我们写策略、做市商 adapter、配置、进程入口、运维和研究。行情存 Parquet，不额外起时序数据库。collector 与 trader 分进程，api 独立，web 故障不影响交易，finance 不依赖 Tunnel。

可选的[市场雷达](configuration.md#市场雷达)由 finance-api 单进程持有。输入包括已许可的本机历史 OHLCV、Theta Terminal 的期权逐笔与 OI，以及 IBKR 动态分配的底层行情。独立的私有 SQLite 保留告警和补录状态。网页通过 web 查询，浏览器不持有供应商凭据。配置、启停、预检与热升级遵循[单写入边界](adr/ADR-003-market-radar.md)。

web 使用 axum + sqlx + PostgreSQL，业务与博客 schema 归 web；调用 finance 的 HTTP API。frontend 为 React + TypeScript + Vite SPA，按功能组织，只调用 web，静态产物由 web 托管。finance 的 API 和 collector 独立运行，worker 从队列执行回测；trader 留给后续交易阶段。

OpenAPI 从 finance / web 代码导出（utoipa），快照在 [contracts](../contracts/README.md)，生成客户端禁止手改；实时消息另外定义。所有交易数值使用精确类型，不能用浮点传输 / 计算造成精度损失。

当前云电脑用于本地压力测试，使用 paper，部署复验与巡检均走本地。8090 为 web、8081 为 finance API、8082 为 collector、4002 为本机只读 paper Gateway。环境 profile 与运行模式独立，路径配置化，工具版本固定在 `deploy/toolchain.env`。未来生产服务器的公网入口、冒烟和巡检由运维按该服务器的 HTTPS origin 显式启用。迁移边界与网络证据见 [ADR-001](adr/ADR-001-cloud-box-network-constraints.md)。

## 分布式研究

[研究工作台](https://github.com/viramoon/frontend/blob/65e672fb55d601d357ebeadf6c5a499b105ed764/src/features/research/README.md#分布式研究计划)通过受保护的 Web 接口访问 Finance 收件箱。Agent 与本地工具使用同一编译器。获准的同步端发布不可变依赖和清单，空缓存节点只需兼容的计算环境、相应数据许可和交换访问。工作节点本地决定领取，任务不依赖收件箱进程在线。共享进度由事件和核验过的结果重建。

[研究工具](distributed-research.md)与既有回测队列、单机控制端、Paper 和实际执行授权分开。导出报告是复核材料，不能启动交易。总仓提供单次命令和默认关闭的[分角色本地调度](../deploy/research-service.md)。独立评价者生成最终回执后复核，发布者按同修订证据回写主收件箱。节点之间不共享本地数据库。
