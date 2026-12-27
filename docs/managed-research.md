# 在主机配置页管理研究调度

生产机持有者在受控管理会话打开「研究调度」。当前版本使用[主机配置入口](../ops/host-setup.md)。配置、预检和启用都不会发布研究计划或启动旧任务。计算记录仍只读。

## 安装与准备

1. 在支持 systemd 私有挂载的生产机安装隔离单元和锁定的 Colab、rclone 工具。按[调度器配置](configuration.md#研究快照和生产机调度器)绑定专用 Colab CLI 身份。部署方只授予管理服务对 `fertile-finance-research-dispatcher.service` 所需的重启权限。管理页不提升权限，不启动其他单元。未授权时保持停派。显式的 `FERTILE_ENABLE_RESEARCH_DISPATCHER=0` 会阻止页面启用。
2. 准备专用的三段 rclone 文件。research-dev 与 research-in 只允许 drive.readonly，research-out 只允许 drive.file。每段包含独立根 ID、Drive 类型和 OAuth 凭据。核对目录与实际共享范围，尤其要避免上层继承或快捷方式暴露留出集。开发目录须匹配已配置的开发快照。策略、备份、历史任务、留出目录和交易凭据均须隔离。
3. 在页面填入已授权的 Colab 邮箱、预算、低余额阈值和并发数。可导入先前签发的 study-policy-grant.v1，也可沿用原有授权。许可按收发目录、有效期、v4 范围、并发数和 CU 额度核验。再次输入管理 Token 保存。外部登录、付费许可、每个计划和程序的授权仍单独核对。

## 预检、启停与恢复

保存时先在私有暂存目录调用锁定版解释器预检。通过后将专用配置写入 secrets 下的 research-dispatcher.json、research-dispatcher-rclone.conf 和可选的 research-dispatcher-policy.json，权限 0600。浏览器不保存或回显凭据。保存保持停派。预检只读本地配置，不登录 Google 或申请会话。

「启用隔离调度」要求重新验证管理 Token。服务重新读取只读挂载，核对本机授权和实际 Colab 身份。已保存、已请求、已应用和最近对账代表不同阶段。只有配置修订和最新回执一致才显示已应用。超过 300 秒、缺失或未来时间都不能证明调度有效。未绑定合规程序的锁定版只能报告阻断和回收。拿到计划不等同于获得资源或计算成功。

「停派并继续回收」将暂停标记持久保存在 data/research-dispatcher。调度器在轮询和逐个计划前核对标记，重启后仍保持停派。已派出任务须按原授权核验结果读回、会话释放、独立计量。状态丢失、回收失败或费用未知时先按[主机账本说明](research-acceptance.md)对账。未结清或仍有活动会话时，配置轮换与重新启用会被阻断。进程退出不证明远端已释放。

若启动请求被拒绝，核对 systemd 单元、服务权限及显式停用项。若一直未应用，核对最新配置、凭据轮换和隔离日志。无需开启旧版监听或常驻研究机。用 `python3 -I -B tests/host_research_test.py -v` 在含锁定 Finance 的开发检出上离线验证。
