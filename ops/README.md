# 运维入口

Maas · Ruler 在总仓库固定提交下操作。本地压测盒子默认使用 `/home/box/fertile` 和 supervisord，例行巡检查看本机服务状态、依赖和业务端点。普通服务器的 `stable` 持久根默认为 `/var/lib/fertile`，由运维显式启用公网探测。

- [Ruler 手册](ruler-runbook.md)说明冷启动、生成样例、部署、停止、回滚与重启恢复。
- [主生产机配置](host-setup.md)说明本机管理、加密凭据恢复、策略运行、独立委托与停机对账。
- [宏观与公告调度](macro-schedule.md)说明逐源授权、事前证据、额度和回退。
- [离线研究与 Paper 回放](../docs/distributed-research.md)说明临时计算节点、故障对照、候选确认和回退。
- [普通服务器部署](../deploy/linux-server.md)说明 systemd 安装、看板与 HTTPS 反代。
- [健康检查](health-checks.md)列出各服务对应的 HTTP 探测和业务验证。
- [监控与告警](monitoring.md)说明状态迁移、备份年龄、公网与采样记录。
- [分钟历史与空洞图](minute-coverage.md)说明无种子初始化、按根补录与盘中分钟采集。
- [只读账户和诊断](accounts-diagnostics.md)说明账户接入、观察模式、巡检与独立加密日志归档。
- [生产运行摘要与故障定位](observations.md)说明可选的分时观测、独立授权、同步回执与合成链路。
- [备份与恢复](backup.md)给出本机快照与私人 Drive 加密备份的范围、轮转和隔离恢复步骤。
- [环境引导](../deploy/bootstrap.md)说明持久化工具链与系统依赖重建。
- [Gateway](../docs/ibkr-gateway.md)说明 paper 和 live 登录、只读 API 与人工处理条件。
