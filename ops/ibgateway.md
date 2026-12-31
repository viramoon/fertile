# IB Gateway 安装与恢复

普通 systemd 服务器可使用[主机配置页](host-setup.md)保存账户、选择只读网关并确认登录。原有行情网关的只读约束覆盖两种账户模式。Paper 模拟委托和 Live 真实委托各用独立会话，禁止将行情网关改成可写。

新生产机在[双通道与停单](host-setup.md#双通道与执行账本的许可核对)保存后自动只读接入，分别按提示完成二次验证。选择一个行情通道复用相应连接。下文单账户示例只用于已有单通道部署，避免与双通道同时启动。

以下安装和恢复步骤由运维在已授权的私有部署中执行。使用运行账户，从 fertile 仓库根目录或部署中的 `current/fertile` 操作。先按 [bootstrap](../deploy/bootstrap.md) 安装系统库并确定持久根。supervisord 管理本机 Gateway。普通服务器的 systemd 核心服务由运维另行管理 Gateway，见 [部署指南](../deploy/linux-server.md)。

```sh
. "${FERTILE_ROOT:?先设置实例的持久根}/env.sh"
scripts/install-ibgateway.sh
scripts/install-ibgateway.sh
scripts/install-ibgateway.sh --verify-only
```

每次安装都打印两个归档的 SHA256 检查结果，重复运行复用同一版本的安装。离线机器先把经过批准的固定原始包放入 `cache/downloads/ibgateway/`，再运行 `scripts/install-ibgateway.sh --offline`。从仅支持 paper 的版本升级时，在停止旧 Gateway 后重新运行安装器，使用缓存也可更新支持两个端口的监听限制库。缓存校验失败时先隔离损坏包，再重新获取。已有同版本目录缺少安装校验标记时，停止服务、备份目录并人工核对后重新安装。

## Paper 登录

用 `install -d -m 700 "$FERTILE_ROOT/secrets"` 建立私有目录。在 `umask 077` 的会话中，用本地编辑器填写 `$FERTILE_ROOT/secrets/ibkr.env`，设 `IB_ACCOUNT_MODE=paper` 并填写 `IBKR_USERNAME` 和 `IBKR_PASSWORD`。需要限定单个 paper 账户时，填写以 `DU` 开头的 `IB_ALLOWED_ACCOUNT`。已有实例可继续使用仅含两项登录凭据的 `secrets/ibkr-paper.env`。新文件存在时优先使用。

凭据文件须是运行账户所有的 0600 普通文件。等号右侧按字面读取，值无需 shell 引号或 `export`。凭据、完整账号与实际数据留在私有部署。按 [Ruler 重启检查](ruler-runbook.md#重启与外部入口) 启动服务，再核对 Gateway。

```sh
scripts/fertile status --json
scripts/ibgateway.sh status
scripts/ib-check.sh
```

首次登录或周期性重新认证时，账户持有人在 IBKR 的受信设备确认 paper 的 2FA。需要核对界面时，通过受控的本地图形会话查看 `:87`（Xauthority 位于 `run/ibgateway/Xauthority`）。在 Gateway API 设置中确认本机回环、Read-Only API 和端口 `4002`。

## Live 登录

1. 在同一 IBKR 个人账户下建立仅供程序使用的第二用户名，为该用户名开通单独的获批行情订阅和只读权限，并激活手机 IB Key。确认唯一允许被查询的 Robot 账户。IBC 遇到会话冲突时保留既有会话，运维核对会话归属后再协调恢复。
2. 使用 [IBKR 空值模板](../deploy/ibkr.env.example) 在私有 `secrets/` 目录创建 0600 的 `ibkr.env`，由运行账户持有。设 `IB_ACCOUNT_MODE=live`，填入 `IB_ALLOWED_ACCOUNT`（`^U[0-9]+$`）和专用 `IBKR_USERNAME`、`IBKR_PASSWORD`。已有 paper 文件可留作私下回退。切换前停下原 collector、Gateway 和 Xvfb，确保同一实例只有一个 Gateway 会话。
3. 在 `config/runtime.env` 保留 `FERTILE_MARKET_SOURCE=ib`。清除已有 `IB_GATEWAY_ADDRESS` 覆盖以采用默认 `127.0.0.1:4001`，或显式设置相同地址。按 [Ruler 重启检查](ruler-runbook.md#重启与外部入口) 恢复服务并在手机确认登录。用上节的三条状态命令确认 Gateway `ready`、服务器时间有效，且本机仅监听对应的回环端口。API 和 X11 保持为本机私有入口。

### 每周二次验证与每日重启

live 登录令牌在每周日 **01:00 America/New_York** 失效，按当地夏令时切换。Gateway 识别 IBC 验证提示后，`scripts/ibgateway.sh status` 和 `scripts/ib-check.sh` 报告 `waiting_for_2fa` 及固定码 `ib_key_confirmation_required`。live 的 IBC 确认窗口为 180 秒，等待期间保留登录次数预算。账户持有人在窗口内通过手机 IB Key 确认，随后核对状态恢复 `ready`。超时并且本次登录已结束时，先由运维与账户持有人协调，再执行一次 `scripts/ibgateway.sh reset` 授权下一次登录。若重置返回 `already_running`，等本次登录结束再处理。持续等待时保持人工处理，避免反复重置或重启造成锁号。

周日时间用于安排人工值守。确认 live 会话已失效且没有出现新的验证提示时，先协调账户持有人，再停止 collector 和 Gateway，确认旧 Gateway 已退出。按 [Ruler 重启检查](ruler-runbook.md#重启与外部入口) 重新启动一次，等待新的手机确认。如状态已停在 `needs_attention` 或超时后的 `waiting_for_2fa`，在启动前用 `reset` 授权一次新登录。

每日自动重启默认 **23:45 UTC**。在 `config/runtime.env` 设置 `IB_GATEWAY_AUTO_RESTART_TIME` 可覆盖，使用 `HH:MM` 24 小时制 UTC 时间。IBC 使用已有会话令牌完成每日重启。重启期间 collector 可能暂时未就绪，重启结束后再次检查 Gateway 和行情恢复。

## 故障与演练

`startup` 表示已尝试启动。`ready` 表示成功完成账户和时间握手。paper 普通登录失败按 5 秒、20 秒退避，三次未成功后进入 `needs_attention`。live 当次登录失败后进入 `needs_attention` 并报告 `live_login_failed`，待人工核查后才重新启动。主管重启沿用已记录的状态。缺少凭据时先处理 `needs_credentials`。查看 `logs/ibgateway/events.jsonl` 中的脱敏原因和 `run/ibgateway/state.json`，仅在核准恢复后执行 `scripts/ibgateway.sh reset`，按 [Ruler 重启检查](ruler-runbook.md#重启与外部入口) 恢复服务，再运行 `scripts/ib-check.sh`。

| 固定错误码 | 排查 |
| --- | --- |
| `invalid_account_mode` | 核对 `ibkr.env` 中的 `paper` 或 `live`。 |
| `missing_allowed_account`、`invalid_allowed_account` | 核对文件选择和白名单的单账户格式。live 必填。 |
| `invalid_account_identity` | 账户身份核对失败。由获授权人员私下核对专用用户名与白名单账户的关联。 |
| `invalid_gateway_address`、`invalid_gateway_port`、`unsafe_listener` | 核对地址配置和本机监听。paper 使用 `127.0.0.1:4002`，live 使用 `127.0.0.1:4001`。 |
| `invalid_restart_time` | 核对 `IB_GATEWAY_AUTO_RESTART_TIME` 的 `HH:MM` 格式和取值。 |
| `invalid_readonly_api` | 检查安装及生成的 IBC 设置，恢复强制只读配置后再核准启动。 |
| `ib_key_confirmation_required` | 依据 [每周二次验证与每日重启](#每周二次验证与每日重启) 处理。 |

守护进程会重新读取预算。状态为 `orphaned_gateway_group` 时，核对运行用户的 IBC/JVM 进程组及两个 IBKR API 端口的持有者，只清理确认属于旧部署的组。使用 `ss -ltn '( sport = :4002 or sport = :4001 )'` 检查两种模式的监听端口。直启调试时先停主管对应服务，启动依次运行 `scripts/ibgateway.sh xvfb`、`scripts/ibgateway.sh run`，停止时反序。

真实 paper 演练在账户持有人可确认 2FA 时进行。先记录 UTC 时间，确认 `ib-check.sh` 提供正的 server time 与 DU 前缀。从下面命令确认 **本次 Gateway 的 Java PID**，保留 IBC/Xvfb/主管。核对后向该 PID 发送 `kill -9`。每 3 秒执行一次 `ib-check.sh`，记录首个成功 UTC、恢复秒数和 DU 前缀，验收上限为 180 秒。超过时记录实际结果，核实 2FA、日志与重试预算。隔离环境的无凭据保护、绑定和离线安装测试不能替代此演练。

```sh
pgrep -u "$(id -u)" -f 'ibcalpha\.ibc\.IbcGateway'
scripts/ib-check.sh
# 确认进程后在 shell 中置入核准的 PID
date -u
start=$(date +%s)
kill -9 "$gateway_java_pid"
while ! scripts/ib-check.sh; do
  if [ "$(($(date +%s) - start))" -ge 180 ]; then echo '恢复超时'; break; fi
  sleep 3
done
echo "elapsed_seconds=$(($(date +%s) - start))"
```

## 回滚到 paper

1. 进入维护窗口，停止 live collector、Gateway 和 Xvfb，确认 `4001` 已释放。保留私有 live 凭据和认证状态供运维检查。
2. 在 `secrets/ibkr.env` 恢复 paper 凭据，设置 `IB_ACCOUNT_MODE=paper`，移除 live 白名单或换成获授权的 `DU` 账户。如使用旧纸面文件，先将 `ibkr.env` 移出识别路径，再核对 `secrets/ibkr-paper.env` 的属主及 0600 权限。将显式地址恢复为 `127.0.0.1:4002`，或者省略该覆盖。核对纸面行情目标和数据路径后再启动。
3. 按 [Ruler 重启检查](ruler-runbook.md#重启与外部入口) 恢复受管服务。需要清除先前等待状态或已耗尽预算时，确认纸面配置后执行一次 `scripts/ibgateway.sh reset`。确认 paper Gateway `ready`、本机只有 `4002` 在监听、探针成功并且 collector 已恢复。
