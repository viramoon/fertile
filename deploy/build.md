# 构建与本机版本切换

从总仓库执行 `scripts/fertile build --ref <fertile-commit>`。省略 --ref 时选取当前提交。运行账号需能读取指定提交及其三个子模块。已初始化的本地仓库可提供 Git 对象；缺失时按所选提交的 .gitmodules 地址取回。工具链由 [bootstrap](bootstrap.md) 安装。首次源码构建可能耗时较长，工具与下载缓存位于持久目录。

构建脚本在独立目录检出 finance、web、frontend 的 gitlink 和 finance 声明的 Nautilus 提交。finance 按其构建脚本检查工具版本、源码 wheel、SHA256 和本地原生扩展。Rust 二进制以 Cargo.release 和锁文件构建，前端使用冻结的 pnpm 锁文件。每个版本有独立的可移动 Python 运行环境；同一文件系统上的 uv 缓存通过硬链接复用包文件。运行中的版本不会引用下一次构建使用的可写 venv。

提供双角色安装的提交同时锁定 Finance 的 `research` 依赖组。验收会在离线环境加载 SciPy、statsmodels、回测引擎和宏观及期权历史读取模块。研究机只展开所需的模块、解释器、Wheel 和按[客户端清单](clients.sh)校验的 rclone。研究机源码构建只拉取 Finance 及其嵌套源码，沿用两种模式的回放对比，不构建生产服务和前端。

旧版 v1.0.0 目录采用清单格式 1，只用于历史识别和经核验的回滚，新版 stable 构建拒绝用它证明 release 身份。脚本从所选总仓提交的 `VERSION` 读取一行 `主版本.次版本.修订号`，通过 `FERTILE_BUILD_VERSION` 在编译时传给 Web。切换到这个版本后，`/api/v1/system/status` 的 `web.version` 应为 `1.0.0`，`web.commit` 应与 `manifest.json` 的 `components.web` 一致。运行时设置同名环境变量不会改变已编译的身份。发布目录需要整套二进制、静态资源、原生 Python 包和配置。单独复制 Web 可执行文件无法完成部署。

## 选择原生扩展构建模式

总仓的 Rust 服务一律使用 `cargo build --release --locked --bins`，Web 注入 VERSION，前端使用 `pnpm install --frozen-lockfile` 与 Vite 生产构建。Nautilus 独立选择模式。本地开发、普通 PR 和 cloudbox 默认 `ci-pr`，`FERTILE_PROFILE=stable` 强制 `release`。两者都要求 `HIGH_PRECISION=true`，拒绝非法模式、显式降精度与未审查的 Rust 编译覆盖。使用空闲的独立构建根并先加载该根的 `env.sh`。

~~~sh
FERTILE_PROFILE=stable BUILD_MODE=release HIGH_PRECISION=true scripts/fertile build --ref HEAD --stage-only
~~~

格式 2 复用前核对总仓与四个源码提交、模式、精度、编译参数、OS、架构、Python/ABI、工具链、锁文件、Wheel 和原生扩展摘要、服务与静态目录的内容。清单记录构建时间和来源，`release_id` 标识实际交付内容。同一根下保持 `releases/<commit>` 以兼容现有选择器，任一输入不匹配即停止。双模式对照使用两个根。禁止原地替换活动目录、跨模式复用或把旧格式补写成已验收的新格式。

双模式验收只共用锁定工具链。常规初始化和对照实例分别在自己的运行根中准备 `logs`、`run` 和 `data`。Supervisor 在已有的 `data` 下创建默认 `replay` 目录。显式配置的数据源不可用时仍拒绝启动。两个实例的数据库、行情目录、配置及发布指针保持独立。

## 独立 Wheel 的验收与复用

生产验收先核对总仓提交、递归 gitlink 和资源，在同一台临时宿主机按 `deploy/bootstrap.sha256` 和两仓 `toolchain.env` 准备审计工具，再在新建的空目录执行完整 `finance/scripts/nautilus-audit.sh`。上游查询和安全评估使用当次真实来源，包含稳定版和预发布观察、标签与 Git 对象、两个 Cargo 锁、撤回状态、RustSec 和冻结的 uv 依赖。上游限流、重定向、工具或脚本摘要漂移、报告缺失都中止验收。更换 Finance 审计脚本时须先复核调用、导入和凭据边界，同步更新 `tests/candidate_audit.py` 并在递归检出上运行 `python3 -ISB tests/candidate_audit_test.py`。

审计步骤只把只读授权交给锁定的 Finance 上游脚本访问 NautilusTrader 的 GitHub Releases 最新版和最近 30 条记录。Git、下载器、扫描器及构建容器均不继承这项授权。宿主机检查两份报告的核查时间，将八个公开报告文件的摘要与当前提交、运行号、尝试号一并计算 SHA256，释放临时工具后再次核对 30 GiB 可用空间。Ubuntu 24.04 构建容器只读挂载报告，在启动验收及打包前各复核一次摘要。打包仍独立核对实际锁文件、撤回覆盖和扫描结果。历史报告或另一次运行的结果不能替代本次验收。

两次查询都必须成功并返回完整、格式正确的响应。近期列表为空或没有合格预发布时，Finance 原始报告省略 `preview`，候选 `manifest.json` 的 `review.upstream.preview` 明确写为 `null`。若有匹配则保留完整快照。打包不修改八份原始报告。缺少锁定版或稳定版、原始报告显式给出空值或畸形预发布、查询或扫描不完整时均停止验收。

绑定和打包均按 Finance 的稳定版与预发布标签格式复核快照。选中的稳定版和预发布必须有合法的 RFC 3339 发布时间，含日期、时分秒和时区，保留原始字符串及小数精度。草稿和未选中的条目可以没有发布时间。锁定版本来自 Git 指针，无需发布时刻。

Finance 的 `nautilus-wheel.yml` 从未改写的 vendor gitlink 出发，使用锁定的 Rust、LLVM、Python 和 uv，分别在 Debian 12 生成两份 Wheel、实际 rustc/clang 参数、冷暖测量与回放证据。维护细节见 [Nautilus 治理](https://github.com/viramoon/finance/blob/main/docs/nautilus.md) 和 [构建实测](https://github.com/viramoon/finance/blob/main/docs/build.md)。上游巡检报告只触发评估，不改生产 pin。优先配置和上游修复，不维护隐性 vendor 修改。

总仓在 [Ubuntu 24.04 x86_64 构建器](../tests/production-host-builder.Dockerfile)编译服务和 PostgreSQL，构建前端并执行两种模式的业务比较。原生编译器使用 Debian 12 的头文件、启动对象和库作为 sysroot，避免引用高于 glibc 2.36 的符号。浏览器由前端锁定的 Playwright 提供。打包后核对服务和 PostgreSQL 的 ELF，离线依赖只接受通用或兼容该基线的 manylinux Wheel。同一包在 Ubuntu 24.04 和 Debian 12 上安装，两个系统都须通过。随后用原包在 [Ubuntu 24.04 执行四小时加速回放压测](../docs/observation.md)。

候选取用已经批准的 Wheel。消费前核对 Finance 提交、双模式报告、清单和文件摘要，调用 Finance 原验证器核对原件、编译记录、标签和扩展。生产者与构建机只允许发行版、系统版本、glibc、系统链接器和系统开发包存在预期差异。两端的源码、Python ABI、编译配置、Rust、LLVM 和锁文件必须匹配。清单的 `release.build_source.builder` 记录实际 Ubuntu 编译环境及 sysroot 的包版本，`release.target` 保留原生 Wheel 的 ABI 基线。重新使用候选目录还要匹配构建器。独立源码构建仍走 Finance 本机流程，不能用上述差异复用本地缓存。

Finance 合入后取得同一提交在 main 上成功的运行号 `RUN`。总仓检出目标 Finance 提交后，在有 Actions 读取权限的终端执行提案命令。外部目录必须为空。

~~~sh
review=$(mktemp -d)
python3 -I -B scripts/approved_wheels.py propose --run "$RUN" --directory "$review"
~~~

核对来源、run/attempt、五个 artifact ID 与归档摘要、两份 build_id、Wheel 和 manifest SHA256、独立预期与业务结果。经人工审查，仅在获准的 [bumpversion PR](../docs/release.md#普通集成与版本准备) 中提交生成的 `deploy/nautilus-wheel.json` 及对应的 gitlink 变更，不手改。提案只使用三个报告。提交后 `python3 -I -B scripts/approved_wheels.py fetch --directory "$review/actual"` 才会取回两份二进制并交叉核验。生产验收在宿主机下载，再在只读挂载上执行 `verify`。无权访问、过期、缺失或摘要漂移均停止。过期时在相同 main 提交重新验收、复审新摘要，更新锁同样须走版本 PR。即使 build_id 相同，也不把另一次编译的文件当成已验收字节。

若 Finance 只改了已有的 Rust 服务实现或说明文档，允许显式申请复用。把 `RUN` 和 `PRODUCER` 分别设为原已验收运行号和该次 Finance main 的完整提交 SHA。检出新的 Finance main 提交，保留原提交及其祖先历史，在外部目录生成新提案。

~~~sh
review=$(mktemp -d)
python3 -I -B scripts/approved_wheels.py propose --run "$RUN" --reuse-from "$PRODUCER" --directory "$review"
~~~

`finance` 必须精确匹配新 gitlink，`reuse.producer` 标识原始构建。脚本核对祖先关系和两个完整 Git 树。仅允许原有非可执行文件 `crates/*/src/**/*.rs` 及 `docs/**/*.md` 内容变化。新增、删除、改名、模式、子模块、补丁、测试基准、构建脚本、配置、工具链和依赖锁变化都需要重新走独立 Wheel 验收。浅克隆缺历史时补取完整的 Finance 历史，不能跳过核验。复核 `reuse.changed` 和 `reuse.unchanged_tree_sha256` 后提交提案。下载、容器内验收和发布前均重算绑定，并核对原始收据。新提交仍须重新构建服务，执行匹配两份原始 Wheel 的双模式回放、安装、升级及恢复。不得把更换构建字节记作复用。

生产包内含同一份 release Wheel 和已验证离线 Python 依赖，到目标机才创建 venv。升级复用对应包，回退从本机已登记旧目录取回原 Wheel 与运行时。集成验收的 `first startup` 时间从启动全新 Supervisor 实例开始，包含数据库初始化，直到 PostgreSQL、Finance API、collector、回测 worker 和 Web 全部运行且已有健康探针均为 200。引擎导入、回放及故障恢复另行计时。`--from-source` 明确走独立的本机构建和双模式验证，不具有官方签名制品的身份。库的对应源码、重编和替换见 [LGPL 说明](rebuild-nautilus.md)。

## 缓存与制品

服务编译在隔离的子进程里固定两条 `--remap-path-prefix`，将 Cargo 注册表和输出目录映射为相对路径 `cargo` 和 `target`。清单以占位符记录规则，避免写入构建机路径。候选打包后再检查实际二进制中的路径残留。验收与提升运行器用 binutils 的 `readelf` 检查每个服务的 x86_64 解释器、glibc 符号版本（最高 2.36）、动态库、不可执行栈、RELRO 和立即绑定。拒绝私有搜索路径和未经双平台确认的库。目标机不需要 binutils 来复验打包流程。不得从外部注入 `RUSTFLAGS`、`CARGO_ENCODED_RUSTFLAGS` 或 profile 覆盖。该规则只作用于 Fertile 的 Rust 服务，不会重编已验收的 Nautilus Wheel。

生产候选的 Ubuntu 24.04 构建器启用 `FERTILE_PORTABLE_POSTGRES=1`。PostgreSQL 工具通过相对的 ELF RUNPATH `$ORIGIN/../lib` 加载随包的 libpq。bootstrap 对新建和复用目录都检查实际链接标记，并在清空环境后启动客户端。这样在没有系统 libpq、没有加载 env.sh 的隔离进程中也可运行。发现旧便携缓存不符合条件时换新的构建根重试，保留运行实例和旧工具目录。

finance 的源码 wheel 缓存键包含 `uv.lock` 与构建脚本。缓存键变化且无可用缓存时，为源码构建预留时间。fertile 使用盒子 bootstrap 提供的工具链，发布 venv 按冻结锁文件安装服务所需依赖。

独立运行因子分析时，可使用 finance 的 `scripts/bootstrap-research.sh` 准备工具链。它生成的 `FINANCE_TOOLCHAIN_ENV` 用于选择 finance 构建工具链。源码构建完成后，按上游步骤在独立构建 venv 中同步 `research` 组的 SciPy 和 statsmodels，保留已安装的 Nautilus 源码 wheel。[finance 研究环境](https://github.com/viramoon/finance/blob/fb884f78814c2d2362ca8d9031cf48f31c73e371/python/README.md#研究环境)

`$FERTILE_ROOT/releases/<fertile-commit>/` 下包括 bin、finance（配置、队列 SQL、Python、两项回放入口及 9 条合成行情）、web/config、static、runtime/venv 和 fertile/scripts、fertile/deploy、fertile/VERSION。healthwatch 从发布目录的 VERSION 读取 HTTP User-Agent 版本。manifest.json 记录三个组件的 SHA、Nautilus 源码与 wheel 摘要，以及各目录的 SHA256。相同提交再次 build 时验证安装目录和 Python 原生包，确认通过后复用。日常数据、日志和密钥保存在版本目录之外。

带主机配置服务的发布包按所选 Finance 版本检查 IBKR 回报处理。若账户读取、Paper 网关或账户委托网关引用 `runtime/ibkr_reports.py`，清单校验会拒绝缺失、空文件或符号链接。请从同一提交重新打包完整的 Finance Python 目录。旧版网关自行处理回报，回退时按原版本核验。

可选 Rust 制品按所选子仓的 Cargo 目标清单加入发布目录。T3a 的 F4 CLI 为 `bin/finance-binance`，F13 配置策略求值器为 `bin/finance-strategy`。F13 的决策 launcher 随 finance 源码脚本打包为 `finance/scripts/finance-decision`。启用条件见 [运行时核对](../ops/ruler-runbook.md#v1-t3a-首批运行时核对)。

build 与 up、down、rollback 共用 `$FERTILE_ROOT/run/control.lock`。只有全部构建及核验通过后，才移动完整目录并以单次 rename 切换 current。失败保留原 current 和已经部署的版本。修复错误后用同一命令重试。若已有完整目录的摘要不同，build 停止。保留证据，按部署记录选择恢复流程。含新增迁移的发布先把迁移前备份恢复到 `data-paper-rollback-<sha>` 和 `web_rollback_<sha>`，再在其上运行旧发布。缺包的离线盒子需先恢复 Git、Cargo、uv 和 pnpm 缓存。遇到缓存不匹配时按 finance 源码构建流程补齐。构建不修改 VERSION、tag 或 RELEASES.md。[Ruler 回退步骤](../ops/ruler-runbook.md#从升级前快照回滚并切回新版)

单进程热升级先执行 `scripts/fertile build --stage-only --ref "$candidate"`。该模式完成相同的构建与摘要校验，将制品发布到 `releases/`，留待热升级逐个进程选择。`current` 继续指向整栈基准。[热升级与本机接口](hot-upgrade.md)

systemd unit 固定到安装时所选的发布。维护窗口内先停止 `fertile.target`，构建或选择目标发布后重新安装 unit，再启动并复验。[普通服务器部署指南](linux-server.md#systemd)

可在无网络的临时目录运行 `tests/build-atomicity.sh`。该测试制造两个并发的失败构建，确认原 current、已有版本和三个脏工作树均被保留。真实成功路径通过两次 build 验证，并比对 manifest.json 和 current 的目标。
