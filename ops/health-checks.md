# 服务健康检查

从源码根运行 `scripts/fertile status --json`，记录部署提交、UTC 时间、进程 PID 与下面的业务探测。状态命令识别当前持久根的已安装 systemd 实例，其他环境从 supervisord 取进程状态。HTTP 状态为 200 表示对应探测通过，503 要结合响应里的 checks 定位。[普通服务器部署指南](../deploy/linux-server.md)

两种管理器的每个 HTTP 探针限时 2 秒。连接、响应头与成功响应正文共用同一单调时钟期限。读取超时、正文超过 256 KiB、未收齐声明的字节或协议错误时，状态码记为 0。检查对应服务日志和本地端口，核对探针耗时及响应大小。分段发送不会重置时限。热升级接近就绪等待期限时只使用剩余时间。访问清单中的本机端点时忽略环境代理，拒绝跟随重定向。

`scripts/fertile status --json` 从控制端脚本所在的检出或发布目录读取 `VERSION`，仅请求清单中配置的探针 URL，发送 `fertile-supervision/<VERSION>` User-Agent，在报告中保留首跳 HTTP 状态码。运行目录中的服务启动器副本直接执行 `_exec`，版本读取留在控制端状态检查阶段。`tests/chaos-restart.sh` 的独立存活探针发送 `fertile-supervisor-drill/<VERSION>`，同样以配置的 URL 的首跳结果为准，遇到 3xx 会报告失败。

supervisord 模式下，本机控制套接字的每次查询限时 3 秒，重读配置限时 10 秒，同步启动限时 30 秒，同步停止为最长 120 秒清单宽限加 5 秒。以上是单次调用的上限。整栈停止还会等待原守护进程实际退出，最多 35 秒，并确认没有替代实例。管理请求在响应丢失后不会自动重发。

若控制套接字失联但 PID 文件仍对应本实例，或 PID 和进程列表的基础查询遭拒、超时、返回异常，状态命令会失败。此时不能据此判断服务已停。先核对 `run/supervisord.pid`、守护进程命令行中的配置路径、`logs/supervisord.log` 与服务状态。管理请求超时也可能已执行，应先核对实际结果和换版日志，再按[运行手册](ruler-runbook.md)处理。不要在状态未明时重复启动、切版或恢复数据。

supervisord 重载时，控制器会在替换配置前把 `run/services.json` 标为 `candidate`。所有活动进程组与重读配置的差异清空，且守护器身份、各组工作目录、启动命令和启动文件摘要均核对通过后，控制器才原子发布已确认计划并允许 Web 迁移。服务启动与业务就绪仍需各自核查。日常 `status` 只读查询，核对管理器的 PID、启动时间、系统启动标识与服务计划，探测结束时再次核对归属。确认失败时可能返回 `UNCONFIRMED`，保留实际进程状态，服务版本和部署来源为空。处理步骤见[重载中断](ruler-runbook.md#supervisord-重载中断)。

正常采样比基础查询多一次配置列表和一次 PID 查询，另需读取本地启动文件。重载会多做一次配置重读以确认实际应用结果。每次 RPC 各有期限，整条命令的耗时包含各次调用及业务探针。可在隔离的监管 Python 环境运行 `python -B tests/supervisor_reload_test.py`，使用本机临时目录验证重载失败、控制进程中断与重试。

systemd 模式的 PostgreSQL unit 启动时等待 Unix socket 通过 `pg_isready`。状态命令读取 systemd 的服务 PID，并请求与 supervisord 相同的 HTTP live 和 ready 端点。受管生产机通过 `sudo fertile doctor` 与 `sudo fertile status`（含 `--json` 中的 `local_access` 与 `public_access`）分别报告本机回环健康（`127.0.0.1:8090` 与 `127.0.0.1:8091` 仅回环监听）和公网 HTTPS 入口状态（`local_only`、`ready`、`rolled_back` 含最近一次脱敏失败原因与重试命令、或 `degraded`），详见[选择生产机访问方式](../deploy/installation.md#选择生产机访问方式)。核心五项的 systemd 安装未配置 healthwatch unit，连续采样由需要该功能的环境另行安排。

| 服务 | 存活检查 | 就绪或业务检查 |
| --- | --- | --- |
| postgres | 守护器进程状态和 pg_isready | Unix socket 连接数据库 web，读取 app.schema_info |
| finance-api | 8081 /healthz/live | 8081 /healthz/ready 检查数据根可读，/api/v1/market/status 提供独立的行情摘要 |
| finance-collector | 8082 /healthz/live | 8082 /healthz/ready 要求数据源、补数、catalog 写入和各标的新鲜度通过 |
| finance-backtest-worker | 受管 worker PID | 经 web 提交带幂等键的回测，轮询同一 ID 到 succeeded |
| web | 8090 /healthz/live | /healthz/ready 检查数据库、静态首页和 finance；默认 finance 中断返回 degraded，/api/v1/system/status 提供分项结果 |
| frontend | web 的首页及带摘要的 assets | 浏览器深链刷新成功，读取状态与示例回测 |
| 公网 HTTPS（受管生产机显式启用或外部网关） | `fertile-https.service` 状态或外部 HTTPS origin | `sudo fertile status --json`（`public_access`）与 `sudo fertile doctor` 核验首页、游客能力与管理页未登录状态，或巡检探测 `https://<your-origin>/healthz/ready`，与本机回环结果分别记录 |
| ib-gateway | 选定模式的本机回环监听检查，paper 4002 或 live 4001 | `finance-ib probe` 完成握手、取时间并验证账户模式和白名单。账户信息脱敏 |

```sh
curl -fsS http://127.0.0.1:8081/healthz/ready
curl -sS -w ' HTTP %{http_code}\n' http://127.0.0.1:8082/healthz/ready
curl -fsS http://127.0.0.1:8090/api/v1/system/status
curl -fsS http://127.0.0.1:8090/api/v1/backtests/sample
```

Gateway 缺凭据时先处理 `needs_credentials`。`scripts/fertile status --json`、`scripts/ibgateway.sh status` 和 `scripts/ib-check.sh` 可报告 live 的 `waiting_for_2fa` 和错误码 `ib_key_confirmation_required`。巡检的 `service:ib-gateway:ib-key` 检查在等待时显示失败，`detail` 为 `waiting_for_2fa (ib_key_confirmation_required)`，`code` 为 `ib_key_confirmation_required`。验证通过后复查就绪。行情陈旧时核对数据源、交易时段、最后 bar、水位和补数日志。网页可用与 collector 就绪分别记录。[Gateway 运维](ibgateway.md)

巡检进程把采样写入 `logs/healthwatch/samples.jsonl`，故障和恢复写入 `logs/alerts/alerts.jsonl`。核对同一服务先出现故障、随后恢复，并保留起止时间。备份年龄从已完成且有校验清单的快照读取。本机用于本地压力测试，部署复验使用 `tests/e2e-smoke.sh local --paper-only`，公网巡检记录为跳过。未来生产服务器由运维显式启用后，公网 `/healthz/ready` 与本机 web 就绪分别采样。详见 [巡检与告警](monitoring.md)。
