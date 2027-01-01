# 在研究侧恢复课题和多次计算

研究 Agent 在开发机将已核验的私有档案按修订顺序读入[索引工具](../scripts/research_index.py)。不把工作笔记放进生产队列。在仓库之外建立本人的本地专用 0700 目录，禁止共用或将活动的 SQLite 文件直接同步至 Drive。用本任务锁定的 Finance 和 Python 环境。缺少授权时仅核对已有材料。

```sh
python3 -I -B scripts/research_index.py --root "$PRIVATE" --record "$RECORD"
python3 -I -B scripts/research_index.py --root "$PRIVATE" --resume "$STUDY" \
  --published "$LOCAL_PLAN" --delivered "$READ_BACK_FROM_DRIVE" \
  --receipts "$EXECUTION_JSONL" --report "$READ_BACK_REPORT"
python3 -I -B scripts/research_index.py --root "$PRIVATE" --resume "$STUDY"
```

1. 每份 [私有课题修订](https://github.com/viramoon/agent/blob/main/workflows/research-journal.md) 的 tasks 可以为空。对 v4 计算把规范计划完整摘要填在 manifest_sha256。只保留课题号、修订链摘要和任务关联。相同名称或重投不能改变计算身份。旧记录只有引用而无 v4 证据时保留待核对，不臆测执行。
2. 各证据选项可省略或重复。published 只读本地登记的计划，delivered 只收已从授权收件箱读回的计划。用 Finance 的 StudyRequestV4 解析。不能凭本地发布推断已投递或认领。
3. 由获准的账本持有者用 Finance execution_receipts 导出 research-execution.v1 的逐行 JSON。Colab matrix_shard 的 manifest_sha256 是计划摘要，task_id 是计划和分片的联合摘要，attempt_id 还含会话身份。分片回执与会话凭据按尝试去重，保留证实的输出和释放状态。计数反映已观察到的分片及尝试。释放未知须另核对，缺少实际计量时不得把预估当账单。索引不调用调度、计量或扣费接口。
4. 按授权读回旧版 results 下的 research-v4-result.v1 或新版 computations 下的 dispatch-report.v1，逐份保留报告摘要。记录报告出现与完成机器核验、采信、结题分开。获知管理者已取消 B 后，用 `--cancelled "$PLAN_B_SHA"` 仅登记该计划的取消事实，不向 Drive 发送命令。取消不移除原结果。
5. 现有计划与回执已能按完整摘要关联，Drive 不改格式。换机时在获准端从原修订和回执重建。若遇修订分叉、同一尝试的输出冲突、未知计划或目录权限问题，整批拒绝并保留原索引。先核验来源。回退到旧工具不修改私有原档和生产记录。

执行 `python3 -I -B tests/research_index_test.py -v` 离线复验零计算、两次计算、重试、乱序和取消。只用合成数据。

兼容 Finance 旧版 matrix_shard 和新版 legacy、validation、column_sum、neural_training、matrix_compute 计量。分片文件本身不能证明实际执行。仅在已核实的会话账本回执同时确认非模拟、远端引擎、成功、程序、输入、产物和释放时保留其计算核验标记。新版程序首次读取旧索引会增加独立的证据表，既有数据保留。需要补录时重导入原回执。回退前保留完整副本供新版重新核对。
