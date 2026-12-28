# 研究训练的本机演练和受管准入

研究员可用单机 CPU 调试受限计划并打包可复算的候选。生产机持有者另行核准数据、身份、程序和额度，才能申请托管算力。此扩展要求 Finance 提供 `fertile_finance.runtime.research.neural_shard`。先核对实际安装版本。旧 gitlink 缺少该模块时保持阻断，原有 `approved-column.v1` 列求和路径保留。

## 从研究工作区交接

日常取数、对照和复盘见[开发研究和交接](research-workflow.md#开发研究和交接)。已批准单机演练时，研究员明确登记 `venue="simulated_colab"` 并提交计划摘要，操作者在隔离的演练根目录复核后执行下面的命令。研究端仍用 `ws.test_neural(plan.key)` 取回结果。重复调用复用已核验的回执。`local_worker` 可直接本机计算，无需中转。

```sh
"$FERTILE_ROOT/current/fertile/scripts/strategy-lab-python" -I -B \
  -m fertile_finance.runtime.unified --root "$PRIVATE_SIMULATION_ROOT" \
  simulate-neural "$INTENT_SHA256" --confirm-local-simulation
```

下节包括直接检查底层 v4 合成计划的操作。开发登记给出的标识与 v4 计划号不能混用。

## 没有托管服务时

在安装了相应 Finance 版本的开发机，使用工作树外的私有根目录。操作者先查验来源、开发区、固定版本、研究用途、可见时刻、授权期限和缺口。数据只允许放在 `dev/`。对本机演练，使用已批准的开发快照和 `local_worker` CPU 计划。本机推演程序不调用 Colab、Drive、账户或交易服务。

从 Finance 源码根目录可直接执行合成演示。执行第二行前，控制端须已按 [Finance 训练说明](https://github.com/viramoon/finance/blob/main/docs/hosted-neural.md) 调用 `neural_sim.make_plan` 并核对计划，再用 `neural_sim.approve(root, plan, confirm_local_simulation=True)` 单独授权演练。

```bash
PYTHONPATH=python python3 -B tests/neural_sim_demo.py
PYTHONPATH=python python3 -B -m fertile_finance.runtime.research.neural_sim \
  --root "$PRIVATE_SIMULATION_ROOT" --plan "$PLAN_SHA256"
```

保留 `in/plans/`、`approvals/`、`state/` 和 `out/simulation/computations/`，可跨进程复查。结果须同时核对 `simulated=true`、`status=simulation_complete`、`model_sha256` 和回执。首次运行确实训练，每个分片有独立的本机子进程。成功重放时 `sessions_started=0`。失败、低于预期或 `meets_threshold=false` 的结果照实记录。验证窗参与选参，后续评估策略必须使用更新且未观察的数据。演练结果不能作为托管执行、费用或交易授权的证据，不得把演练文件搬至正式结果目录。

## 生产机托管前的独立核对

1. 持有者按[研究调度](managed-research.md)和[准入与计量](research-acceptance.md)完成安装核对。保持停派，核对专用身份、三个相互隔离的目录、主机服务、健康门禁与余额。核验实际数据协议允许派生特征、跨设备、第三方托管、持久化权重与交付。不可从本机用途推断许可。
2. 研究员提交规范 `research.v4` 计划，执行场所必须是 `hosted_colab`。控制端核对 `plan.key`、`request_id`、版本、标的、训练及验证首尾和数据截止时间。只支持 `deep_learning_factor`，同一固定版本的 `dataset_bars` 兼作 universe 和唯一数据源，记录精确标的。矩阵为 `time_major`、`decimal_exact`、精确复核，输入维度为 5。采用 `mlp_tabular_v1` 和 `canonical_json_weights`，每个隐藏层宽度一个试验，最多 8 个试验、4 个并行分片。主指标是最小化 `validation_huber_loss`。输入为收盘价派生特征，可输出 `forecast_return`、`volatility` 和 `drawdown`。详见 Finance 说明的参数、单位和预算。禁止手改本机批准文件来切换场所。
3. 维护者核对独立的软件来源、锁定版本和受审代码，匹配 [程序绑定](../scripts/research_managed.py) 的固定字段。使用私有目录 `$FERTILE_ROOT/secrets/research-dispatcher-grants/`（0700），每个文件名为 `<plan.key>.program`（0600）。内容为下表所列的单个 JSON 对象，必须完整且无额外字段。不要把它放到 Drive 或计划内。路径与授权内容仅由主机管理员控制。
4. 管理员在[准入账本](../scripts/research_control.py)单独发布本次许可。按主机验收流程登记 `action=publish`、`protocol=research.v4`、`id=request_id`、`sha256=plan.key`、符合审批的 `limit` 和 UTC 秒 `expires`。核查 Finance 侧仍有适用的独立策略许可或逐计划许可。GPU 另需对应权限。并行度、预算、数据用途和有效期任一条件不足都要停止。禁止从来件自动生成费用或使用许可。
5. 经核准的发布者只将规范计划放到 `research-in/plans/<plan.key>.json`，由持有者从主机配置页启用隔离调度。[生产调度器](../scripts/production_research_dispatcher.py)只读收件与开发区，受限写入 `research-out`，不接受任意工作代码，也不派到旧研究节点。启用服务与付费授权彼此独立。

| 审批文件字段 | 独立核验来源 |
| --- | --- |
| `schema` | 固定 `approved-neural.v1` |
| `plan` | 规范计划字节的 SHA-256，即 `plan.key` |
| `input` | 精确的 `plan.dataset_refs[0].canonical_uri` |
| `manifest_sha256` | 经复核的开发数据清单的 `manifest_digest` 去掉 `sha256:` 前缀 |
| `worker_sha256` | 受审 Finance 版本的 `sha256(neural_shard.worker_bytes()).hexdigest()` |
| `probe_sha256` | 同版本的 `sha256(neural_shard.probe_bytes()).hexdigest()` |
| `route_sha256` | [hosted_route](../scripts/research_admission.py) 依次传入经核验的 Colab 账户摘要及 research-in、research-dev、research-out 根 ID |
| `metadata` | 空数组。该程序不接受其他输入 |

## 怎样确认结果和回收

- 每个会话先运行已锁定的设备探针。CPU 依赖标准库。GPU 还需要与分配档位相符的设备、兼容的预装 PyTorch、足够的显存及可用 CUDA。控制器要求的预装依赖也须满足。预检失败立即结束，不能向训练环境传入样本。允许的设备降级以计划和调度器决定为准。
- 每次启动、上传、执行和模型交付都受准入及撤权检查。远端只接收固定程序、标准化训练样本与受限参数。验证数据留在主机。CPU 会完整复算每份权重、验证损失、样本数与选优次序。模型和回执逐一写后读回。
- 在 `research-out/computations/<program.key>/` 下复核 `reports/<plan.key>.json`、`shards/` 与 `models/<sha256>.json`。核对 `purpose=neural_training`、`simulated=false`、所有分片和尝试凭据、源清单以及 `training.model_sha256`。控制端按 `neural_shard.read_model(runtime, plan, outcome)` 回读，核对本机的释放与核验凭证。必须取得受管入口最终的 `computation_verified`。孤立模型或远端报告不能自行证明成功。该状态也不代表验证损失达标或策略已可用。
- [研究索引](../scripts/research_index.py)分别记录程序摘要、输入、引擎、模拟标记及核验状态。不能把本机 `local_cpu`、校验任务或普通完成状态记为已核验的托管计算。
- 服务中断、模型不一致或撤权后，先核对本机日志、远端存活会话和实际费用。派单停止仍允许回收。已启动但没有可信释放凭证的代次不可重派。核验失败后即使确认全部会话已释放，费用仍须等独立计量再结算。`released` 单独不表示有可用模型。实际账单存在滞后，估算 CU 不能当作收费凭证。

在带锁定子模块和测试依赖的总仓运行 `python3 -I -B tests/research_neural_test.py`、`python3 -I -B tests/research_managed_test.py` 和 `python3 -I -B tests/research_index_test.py`。这些测试均使用隔离替身，不申请计算资源。
