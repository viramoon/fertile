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

将 `finance-collector` 和同一制品内的 `python/fertile_finance/collector_store.py` 一起升级或回退。新版采集器以 `--managed` 启动目录写入进程。整组正常停机时，由采集器排空缓冲、接收写入确认并关闭管道。检查 `finance-state/collector/status.json` 中的 `state` 为 `stopped`、`buffered` 为零。异常断电后先核对目录和回补水位，待本次订阅的心跳发布成功，再核对采集器就绪和 Web 市场摘要。集成 CI 在九标的隔离回放与数据库恢复演练结束后，单独停止采集器，检查终态和缓冲，并从目录逐一核对每个标的从起点至最终写入水位的所有时间戳。

锁定 Web 提交时同步核对 [部署清单](../deploy/service.yaml) 的 `migration_head`。集成 CI 在编译前用 `"$FERTILE_ROOT/tools/supervisor/bin/python" -B tests/web-database.py --check-migrations` 比对锁定源码的正向迁移终点。制品启动演练还会用 PostgreSQL 验证实际迁移台账、旧库升级和恢复。

从 web `5c45707` 升级至 `0b19f9d` 没有新增 PostgreSQL 迁移。若从 `507e494` 升级，仍需下列三项迁移。按[整栈升级和回退流程](../ops/ruler-runbook.md#从升级前快照回滚并切回新版)安排维护窗口。已应用前两项的数据库只需补齐第三项，保留原有迁移台账及校验和。

1. 清点待发、静默及在途投递，暂停 notifier，排空并停止旧写入进程。核对回测队列、运行中尝试及本地存储。保存迁移前 PostgreSQL 与授权数据根的同一恢复点，并在隔离目标演练恢复。使用实时权利金告警时，新旧键无法从旧记录互相推导。选择过去一个 `lookback_seconds` 窗口无触发的时段切换，降低旧观察重复发信的风险。
2. 以新版 `web migrate` 按顺序应用迁移。`20261212001000` 增加告警变更序号、提交时更新的计数器和索引，`20261212001100` 补齐活跃周期起点及静默状态函数。独立写入角色需能读写 `app.alert_change_clock`、读取告警 ID 并更新 `app.alert_events.change_sequence`。备份范围包括计数器表。`20261213000000` 为 `app.notification_outbox` 的已抑制记录建立局部索引。普通建索引会阻塞写入，按表规模预留停写时间和磁盘空间，核对 SQLx 台账和索引有效性后再启动服务。
3. 用同一版本的后端、worker 和静态资源核对管理端依赖检查、回测提交与重试、分页、期权续读、行情缺口处理、告警确认后的事件推送、静默与恢复。finance API 与 worker 首次打开不完整的 SQLite 队列时在同一事务中补齐对象，完整队列只读检查，不需要转换 WAL 文件。核对 outbox 后再恢复投递。新加入的独立模拟执行功能不属于本轮自动启动服务。
4. 如需回退，将迁移前备份恢复到独立的 `data-paper-rollback-<sha>` 和 `web_rollback_<sha>`，仅让旧版访问这对恢复目标。保留新版数据及投递台账供对账，禁止旧服务连接新版写过的数据库。

### 行情投影与推送验收

使用本次构建的 Python 环境和同一制品内的 finance API、采集器与投影脚本。投影使用锁文件指定的 APSW 和 Linux `/proc/self/fd`，沿用 SQLite v1 索引和原有 WAL 格式。在隔离数据根上核对提交水位、分区枚举和最新修订，再停止写者并重开已有索引。读端可在同目录内切换普通文件快照。恢复时先停写，按同一恢复点还原索引、分区和授权 WAL，核对水位后再启动写者。

按[WebSocket 入口核对](../ops/ruler-runbook.md#websocket-入口核对)验证静止行情、失联回收和重连。使用同一版本静态资源核对成交标记与时间区间，普通报价更新后确认标记仍对应原来的成交。

在有成交标记的历史 K 线上选择一根非末柱，保持仪表盘打开超过 60 秒，等行情目录完成复验。保持标的、周期、授权和历史内容不变，确认时间滑块仍指向该柱、成交读数不变、回测详情没有重复请求。检查旧盘口订阅关闭、新订阅从快照重放并接收后续报价。再在隔离环境切换标的或撤销授权，确认原有图表与成交标记均已清除。

投影和通知进程仍默认关闭，按运行配置单独启用。邮件回执复核只处理原投递尝试，恢复前仍须核对在途记录和外部投递结果。

## 发布预览

在含有完整历史和发布 tag 的 checkout 运行 `scripts/release.sh --dry-run`。登录 `gh` 的账号需要能够读取三个子仓库的提交、PR 和关联 issue。预览读取 HEAD:VERSION、三个 gitlink 和最近可达的系统版本标签，列出新增提交关联的目标为本仓库 main 的 PR、合并状态和 GitHub 记录的关闭 issue。首次发布使用各锁定提交的全部祖先。

每批查询最多 40 个提交或 PR，按 GitHub 返回的独立游标逐页读取，每页最多 100 条。按 PR 编号排序，同一个 issue 在一个 PR 下只显示一次，保留 GitHub 的返回顺序。单次 GitHub 请求超过 45 秒、返回部分错误、对象缺失或游标循环时，命令以非零状态退出。所有仓库查询完成后才写入标准输出。重定向到新文件时先检查退出状态，确认成功再替换已有预览。离线回归可运行 `python3 -B tests/release_preview_test.py`。

正式发布另行授权。发布变更需在同一 PR 固定 VERSION、指针和脚本生成的 RELEASES.md，经集成验证再创建不可移动的系统标签 vX.Y.Z 和子模块内部标签 fertile-vX.Y.Z。当前命令仅接受 --dry-run。含新增迁移的发布，回退时将迁移前备份恢复到 `data-paper-rollback-<sha>` 和 `web_rollback_<sha>`，在这对目标上运行旧发布。[Ruler 回退步骤](../ops/ruler-runbook.md#从升级前快照回滚并切回新版)
