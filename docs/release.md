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

## 发布预览

在含有完整历史和发布 tag 的 checkout 运行 `scripts/release.sh --dry-run`。登录 `gh` 的账号需要能够读取三个子仓库的提交、PR 和关联 issue。预览读取 HEAD:VERSION、三个 gitlink 和最近可达的系统版本标签，列出新增提交关联的目标为本仓库 main 的 PR、合并状态和 GitHub 记录的关闭 issue。首次发布使用各锁定提交的全部祖先。

每批查询最多 40 个提交或 PR，按 GitHub 返回的独立游标逐页读取，每页最多 100 条。按 PR 编号排序，同一个 issue 在一个 PR 下只显示一次，保留 GitHub 的返回顺序。单次 GitHub 请求超过 45 秒、返回部分错误、对象缺失或游标循环时，命令以非零状态退出。所有仓库查询完成后才写入标准输出。重定向到新文件时先检查退出状态，确认成功再替换已有预览。离线回归可运行 `python3 -B tests/release_preview_test.py`。

正式发布另行授权。发布变更需在同一 PR 固定 VERSION、指针和脚本生成的 RELEASES.md，经集成验证再创建不可移动的系统标签 vX.Y.Z 和子模块内部标签 fertile-vX.Y.Z。当前命令仅接受 --dry-run。含新增迁移的发布，回退时将迁移前备份恢复到 `data-paper-rollback-<sha>` 和 `web_rollback_<sha>`，在这对目标上运行旧发布。[Ruler 回退步骤](../ops/ruler-runbook.md#从升级前快照回滚并切回新版)
