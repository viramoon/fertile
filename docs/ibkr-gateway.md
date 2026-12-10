# IBKR 只读 Gateway

fertile 使用原生 IB Gateway 10.50.1g、IBC 3.24.2 和 Xvfb 接入已授权的 IBKR 只读行情。账户模式默认为 `paper`，可显式选择 `live`。supervisord 只在使用 `ib` 行情源时管理 `xvfb` 与 `ib-gateway`。Replay 可独立运行。配置、二次验证、故障处理和回退步骤见 [操作手册](../ops/ibgateway.md)。

## 安装和持久化

版本和两个 SHA256 固定在 [toolchain.env](../deploy/toolchain.env)。[安装器](../scripts/install-ibgateway.sh) 下载指定版本的 gnzsnz/ib-gateway-docker 安装包归档与 IbcAlpha 的 IBC zip，逐个校验后先在同一文件系统解包，再安装到持久根的 `tools/ibgateway/<版本>` 及 `tools/ibc/<版本>`。Gateway 使用安装包自带的 JRE。持久根、Xvfb、X11、字体及 AWT 依赖见 [bootstrap](../deploy/bootstrap.md)。

Jts 设置和 IB 自身保存的认证状态按模式保存在 `data/ibgateway`（paper）和 `data/ibgateway-live`（live）。限次重试与进程身份位于 `run/ibgateway`，脱敏事件位于 `logs/ibgateway/events.jsonl`。以上状态由运行用户拥有。用于 IBC 的 0600 配置仅在启动与运行期间存在。应排除整个凭据目录、两种模式的 IB 登录状态及运行时配置的备份和上传。

## 访问边界

每个实例使用一种账户模式。`$FERTILE_ROOT/secrets/ibkr.env` 保存登录凭据、`IB_ACCOUNT_MODE` 和单个 `IB_ALLOWED_ACCOUNT`。文件须为运行账户所有的 0600 普通文件。已有 paper 实例可继续使用只含用户名和密码的 `secrets/ibkr-paper.env`。live 必须使用新文件和同一 IBKR 账户下专为程序开设的第二用户名，由运维为该用户名单独开通已授权的行情订阅和只读权限。账户白名单填写唯一允许查询的 Robot 账户。完整键表见 [配置规范](configuration.md#ibkr-账户模式)。

启动器根据模式生成 IBC 配置及 `--mode`，强制 `ReadOnlyApi=yes`。IBC 的 `ExistingSessionDetectedAction=secondary` 保留已有会话。live 发生冲突时由运维私下核对会话归属。IBC 命令服务关闭，`BindAddress` 属于该命令服务。Xvfb 使用本地 Unix socket 和私有 Xauthority cookie。

安装器使用系统 C 编译器构建 [Linux 监听限制](../deploy/ibgateway/loopback.c)。`LD_PRELOAD` 只在 IBC/JVM 的启动环境中限制 Gateway API 绑定，允许当前模式的 IPv4 回环端口，paper 为 `127.0.0.1:4002`，live 为 `127.0.0.1:4001`。启动器在提交凭据前验证本机绑定和生成的只读配置。健康检查也检查内核 IPv4/IPv6 监听表。另一模式的端口、非回环监听或验证失败会触发拒绝。API 和 X11 均仅供本机使用。

`ib-check.sh` 调用同一部署中的 `finance-ib probe`，传入选定模式和账户白名单。探针验证服务器时间和 managed accounts，账户校验失败时以非零退出。它输出的 `managed_accounts` 使用账户类型前缀和末三位脱敏，较短的标识省略末三位。Gateway 的日志和健康输出使用固定错误码。受管 live Gateway 每次启动 JVM 时核对同一份只读配置，等 IBC 确认只读选项生效后才运行探针。IBKR 协议握手本身无法可靠报告该设置。

## 方案选择

| 方案 | 恢复和部署特点 |
| --- | --- |
| 原生 Gateway + IBC | 使用持久 JRE、私有 Xvfb 和同一套 supervisor。IBC 每日自动重启，live 每周重新验证由账户持有人确认。 |
| 仅原生 Gateway | 安装相同，登录与重启后的确认依赖人工。 |
| 容器 Gateway | 需要容器引擎、固定镜像与另行管理的持久挂载、端口映射。 |

fertile 管理第一种。Nautilus v1.231.0 的 nautilus-ibapi 10.45.1 提供客户端协议库。开发和 CI 使用合成 fixture 与本地替身核对两种模式。[固定 Gateway 安装包](https://github.com/gnzsnz/ib-gateway-docker/releases/tag/ibgateway-stable%4010.50.1g) · [IBC 3.24.2](https://github.com/IbcAlpha/IBC/releases/tag/3.24.2)
