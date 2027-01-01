# 受管矩阵程序

本页说明生产机受管入口如何接受 Finance 的 `approved-matrix.v1` 矩阵程序。该程序覆盖 research.v4 的 `factor_mining`、`factor_correlation` 和 `factor_combination_search` 三类 `hosted_colab` 计划。程序本身、GPU 精确整数运算和 CPU 复算规则见 [Finance 受管 GPU 程序](https://github.com/viramoon/finance/blob/main/docs/managed-gpu-programs.md)。

> 当前状态：入口绑定、结果核验、失败回收、研究索引和单轮摘要均已用隔离替身验证。尚未在真实 Colab GPU 上运行，也没有实际回执、耗时或费用对比。总仓锁定的 Finance 版本缺少 `matrix_compute` 模块，这时审批文件会停在 `program_required`。只有在后续获准发版更新 Finance 锁之后，生产机才能真正派发此程序。普通改动不会移动 gitlink。

## 审批文件

审批文件的存放位置、权限、准入账本和启用步骤与[神经训练](hosted-neural.md#生产机托管前的独立核对)相同。文件必须是单个 JSON 对象，字段齐全且没有多余字段。

| 审批文件字段 | 独立核验来源 |
| --- | --- |
| `schema` | 固定为 `approved-matrix.v1` |
| `plan` | 规范计划字节的 SHA-256，即 `plan.key`。计划场所必须是 `hosted_colab`，任务必须是上述三类之一 |
| `inputs` | 按计划顺序列出全部 `dataset_refs` 和 `factor_refs` 的 `canonical_uri`，不多不少，顺序也不能变 |
| `worker_sha256` | 受审 Finance 版本 `matrix_worker.py` 字节的 SHA-256 |
| `route_sha256` | [hosted_route](../scripts/research_admission.py)：依次传入已核验的 Colab 账户摘要，以及 research-in、research-dev、research-out 的根 ID |
| `metadata` | 计划中不经开发快照提供的 Envelope 对象数组，例如标的集合。入口会逐项对照计划核对 |

[受管入口](../scripts/research_managed.py)只会调用 `MatrixProgram.from_plan(plan, worker_sha256)`。回看期、窗口、因子列表、分片数和复核比例全部从已审计划推导，审批文件不能改变其中任何一项。出现以下情况时入口拒绝，记为 `program_mismatch`，并且不会导入 Finance 程序：

- 字段、输入、路由、计划、场所或任务不符；
- Finance 因输入种类、请求量、时点泄漏或程序版本拒绝该计划。

## 结果采信与回收

- 报告须满足：`purpose=matrix_compute`；`total_units` 为空；`matrix.task` 等于计划任务；`matrix.items` 非空；全部分片和尝试凭据与报告一致。另须逐字节读回 `research-out/computations/<program.key>/reports/<plan.key>.json`。
- 这些条件任一不满足，都不采信结果。神经训练失败时的处理同样适用于这里：控制端独立确认服务端和本机已停止全部会话后记 `released`，预留额度保留到独立计量结算。仍有存活会话时保持 `started`，不可重派。
- [研究索引](../scripts/research_index.py)接受 `compute_type=matrix_compute` 回执。只有远端引擎、非模拟、成功、带程序摘要且确认释放的尝试，才能标记为已核验计算。
- 单轮摘要 `scope` 中，只有矩阵计算时记 `managed_matrix`，与列计算或神经训练同时出现时记 `managed_mixed`。
- `computation_verified` 只说明运算结果经过精确复核，不代表因子有效，也不代表策略可用或获准交易。

在带锁定子模块和测试依赖的总仓运行 `python3 -I -B tests/research_managed_test.py -v`。测试用替身模块代替 Finance 程序，不申请计算资源。
