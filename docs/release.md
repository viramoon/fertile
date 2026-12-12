# fertile 发版与集成规则

只有 fertile 对外带版本。总仓库 gitlink、同一次构建的静态文件和两个后端产物共同决定一次部署。发布部署与回滚由 Maas · Ruler 按已验证的 fertile tag 操作。集成联调使用明确提交，当前版本维持 0.0.0。

## 验证固定提交

先将子仓库提交合并到各自的远端 main，再更新总仓的三个 gitlink。fertile 按子仓库 main 验证锁定提交。

~~~sh
git submodule update --init --recursive
scripts/check-submodules.sh
scripts/contract-diff.sh
scripts/release.sh --dry-run
~~~

默认运行 `scripts/check-submodules.sh` 会从 GitHub 查询各 main，验证锁定的提交属于该分支历史。脚本也会检查嵌套 Nautilus checkout 与子模块工作树。托管 CI 的集成作业仍要求提供 Actions secret `FERTILE_SUBMODULES_TOKEN`，最小权限为四仓库 Contents 只读。CI 使用同一权限补取本地缺失的契约来源提交，供[契约检查](../contracts/README.md)核对。

## 告警与回测组件升级

锁定 Web 提交时同步核对 [部署清单](../deploy/service.yaml) 的 `migration_head`。集成 CI 在编译前用 `"$FERTILE_ROOT/tools/supervisor/bin/python" -B tests/web-database.py --check-migrations` 比对锁定源码的正向迁移终点。制品启动演练还会用 PostgreSQL 验证实际迁移台账、旧库升级和恢复。

从 web `507e494` 升级至 `97c8282` 包含两项新增迁移。按[整栈升级和回退流程](../ops/ruler-runbook.md#从升级前快照回滚并切回新版)安排维护窗口。

1. 清点待发、静默及在途投递，暂停 notifier，排空并停止旧写入进程。核对回测队列、运行中尝试及本地存储。保存迁移前 PostgreSQL 与授权数据根的同一恢复点，并在隔离目标演练恢复。使用实时权利金告警时，新旧键无法从旧记录互相推导。选择过去一个 `lookback_seconds` 窗口无触发的时段切换，降低旧观察重复发信的风险。
2. 以新版 `web migrate` 依次应用 `20261212001000` 和 `20261212001100`。前者增加告警变更序号、提交时更新的计数器和索引，后者补齐活跃周期起点及静默状态函数。独立写入角色需能读写 `app.alert_change_clock`、读取告警 ID 并更新 `app.alert_events.change_sequence`。备份范围包括计数器表。
3. 用同一版本的后端、worker 和静态资源核对管理端依赖检查、回测提交与重试、分页、告警确认后的事件推送、静默与恢复。核对 outbox 后再恢复投递。新加入的独立模拟执行功能不属于本轮自动启动服务。
4. 如需回退，将迁移前备份恢复到独立的 `data-paper-rollback-<sha>` 和 `web_rollback_<sha>`，仅让旧版访问这对恢复目标。保留新版数据及投递台账供对账，禁止旧服务连接新版写过的数据库。

## 发布预览

在含有完整历史和发布 tag 的 checkout 运行 dry-run，并确保 `gh` 已登录 GitHub。预览读取 HEAD:VERSION、三个 gitlink 和最近可达的系统版本标签，查询三个公开子仓库，列出新增提交关联的目标为 main 的 PR、合并状态和 GitHub 记录的关闭 issue。首次发布使用各锁定提交的全部祖先。标准输出可重定向到审阅文件；查询失败会以非零退出。

正式发布另行授权。发布变更需在同一 PR 固定 VERSION、指针和脚本生成的 RELEASES.md，经集成验证再创建不可移动的系统标签 vX.Y.Z 和子模块内部标签 fertile-vX.Y.Z。当前命令仅接受 --dry-run。含新增迁移的发布，回退时将迁移前备份恢复到 `data-paper-rollback-<sha>` 和 `web_rollback_<sha>`，在这对目标上运行旧发布。[Ruler 回退步骤](../ops/ruler-runbook.md#从升级前快照回滚并切回新版)
