# 构建与本机版本切换

从总仓库执行 `scripts/fertile build --ref <fertile-commit>`。省略 --ref 时选取当前提交。运行账号需能读取指定提交及其三个子模块。已初始化的本地仓库可提供 Git 对象；缺失时按所选提交的 .gitmodules 地址取回。工具链由 [bootstrap](bootstrap.md) 安装。首次源码构建可能耗时较长，工具与下载缓存位于持久目录。

构建脚本在独立目录检出 finance、web、frontend 的 gitlink 和 finance 声明的 Nautilus 提交。finance 按其构建脚本检查工具版本、源码 wheel、SHA256 和本地原生扩展。Rust 二进制以 Cargo.release 和锁文件构建，前端使用冻结的 pnpm 锁文件。每个版本有独立的可移动 Python 运行环境；同一文件系统上的 uv 缓存通过硬链接复用包文件。运行中的版本不会引用下一次构建使用的可写 venv。

构建 v1.0.0 可用 `scripts/fertile build --ref v1.0.0 --stage-only`。脚本从所选总仓提交的 `VERSION` 读取一行 `主版本.次版本.修订号`，通过 `FERTILE_BUILD_VERSION` 在编译时传给 Web。切换到这个版本后，`/api/v1/system/status` 的 `web.version` 应为 `1.0.0`，`web.commit` 应与 `manifest.json` 的 `components.web` 一致。运行时设置同名环境变量不会改变已编译的身份。发布目录需要整套二进制、静态资源、原生 Python 包和配置。单独复制 Web 可执行文件无法完成部署。

## 选择原生扩展构建模式

总仓的 Rust 服务始终使用 `cargo build --release --locked`。Nautilus 原生扩展另有构建模式。默认的 `BUILD_MODE=ci-pr` 与集成 CI 一致，使用高精度源码 wheel。需要上游优化配置时，先在目标平台准备新的独立实例，首次构建该提交时运行以下命令。

~~~sh
BUILD_MODE=release scripts/fertile build --ref v1.0.0 --stage-only
~~~

原生扩展依赖处理器架构、Python ABI 和系统运行库。请在兼容的目标环境构建并复测，保留构建模式、日志和 `manifest.json`。同一实例的发布目录按总仓提交复用。已经构建过该提交时，即使更改 `BUILD_MODE`，再次运行也只会验证并复用现有完整目录。需要对比两种模式时使用不同的实例根目录，不要覆盖正在使用的制品。

## 缓存与制品

finance 的源码 wheel 缓存键包含 `uv.lock` 与构建脚本。缓存键变化且无可用缓存时，为源码构建预留时间。fertile 使用盒子 bootstrap 提供的工具链，发布 venv 按冻结锁文件安装服务所需依赖。

独立运行因子分析时，可使用 finance 的 `scripts/bootstrap-research.sh` 准备工具链。它生成的 `FINANCE_TOOLCHAIN_ENV` 用于选择 finance 构建工具链。源码构建完成后，按上游步骤在独立构建 venv 中同步 `research` 组的 SciPy 和 statsmodels，保留已安装的 Nautilus 源码 wheel。[finance 研究环境](https://github.com/viramoon/finance/blob/eb6596152db18b64c957a06754924daf77ce4687/python/README.md#研究环境)

`$FERTILE_ROOT/releases/<fertile-commit>/` 下包括 bin、finance（配置、队列 SQL、Python、真实上游 CSV 示例）、web/config、static、runtime/venv 和 fertile/scripts、fertile/deploy、fertile/VERSION。healthwatch 从发布目录的 VERSION 读取 HTTP User-Agent 版本。manifest.json 记录三个组件的 SHA、Nautilus 源码与 wheel 摘要，以及各目录的 SHA256。相同提交再次 build 时验证安装目录和 Python 原生包，确认通过后复用。日常数据、日志和密钥保存在版本目录之外。

可选 Rust 制品按所选子仓的 Cargo 目标清单加入发布目录。T3a 的 F4 CLI 为 `bin/finance-binance`，F13 配置策略求值器为 `bin/finance-strategy`。F13 的决策 launcher 随 finance 源码脚本打包为 `finance/scripts/finance-decision`。启用条件见 [运行时核对](../ops/ruler-runbook.md#v1-t3a-首批运行时核对)。

build 与 up、down、rollback 共用 `$FERTILE_ROOT/run/control.lock`。只有全部构建及核验通过后，才移动完整目录并以单次 rename 切换 current。失败保留原 current 和已经部署的版本。修复错误后用同一命令重试。若已有完整目录的摘要不同，build 停止。保留证据，按部署记录选择恢复流程。含新增迁移的发布先把迁移前备份恢复到 `data-paper-rollback-<sha>` 和 `web_rollback_<sha>`，再在其上运行旧发布。缺包的离线盒子需先恢复 Git、Cargo、uv 和 pnpm 缓存。遇到缓存不匹配时按 finance 源码构建流程补齐。构建不修改 VERSION、tag 或 RELEASES.md。[Ruler 回退步骤](../ops/ruler-runbook.md#从升级前快照回滚并切回新版)

单进程热升级先执行 `scripts/fertile build --stage-only --ref "$candidate"`。该模式完成相同的构建与摘要校验，将制品发布到 `releases/`，留待热升级逐个进程选择。`current` 继续指向整栈基准。[热升级与本机接口](hot-upgrade.md)

systemd unit 固定到安装时所选的发布。维护窗口内先停止 `fertile.target`，构建或选择目标发布后重新安装 unit，再启动并复验。[普通服务器部署指南](linux-server.md#systemd)

可在无网络的临时目录运行 `tests/build-atomicity.sh`。该测试制造两个并发的失败构建，确认原 current、已有版本和三个脏工作树均被保留。真实成功路径通过两次 build 验证，并比对 manifest.json 和 current 的目标。
