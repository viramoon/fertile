# 单机安装、升级与回滚

使用动态参考合约前按[配套版本与迁移步骤](../ops/market-contracts.md)核验发布。仅合入源码不变更生产锁。缺少对应的 Finance 目录、Web 操作和前端时，先保持该功能关闭。

适用于普通 systemd 主机。开发机、非 root 研究目录和云盒子继续使用 [dev.sh](../docs/dev-environment.md)、[bootstrap](bootstrap.md) 及原有 [scripts/fertile](../scripts/README.md)。每台机器只安装一个角色，旧实例先读[升级与接管](#升级故障恢复和回滚)。源码中的版本号和[发布记录](../RELEASES.md)可能先于安装包更新。请在 [GitHub Releases](https://github.com/viramoon/fertile/releases) 确认目标正式版已发布，再按[首次信任](#首次信任和取得单个安装器)核实独立安装脚本，再在生产机执行安装。未发布时只在隔离机验收。

~~~bash
sudo bash install.sh production
~~~

**生产机**只部署一台。安装器启用数据库、Web、Finance、配置服务及开机自启。生产机管理密钥只在受信终端初次生成时显示；云主机网页控制台可能无法选中复制密钥且中文提示可能乱码，请使用 macOS 终端或 Windows Terminal 通过 SSH 安全复制并保存到离线密码管理器，避免截图、在线 OCR 和终端日志泄露。非交互安装或遗失密钥时，可在 SSH 终端执行 `sudo fertile setup --rotate` 重新生成（轮换会停用当前主机配置会话及子进程、重启 Web、使旧登录会话失效，并清除信号自启选择）。在已验证公网 HTTPS 入口的配套版本中，先通过「首页 → 管理 → 生产机管理密钥」登录，再进入「数据链路与运维 → 接口设置 → 管理生产机 → 连接与凭据」连接第三方账户、配置许可和历史盘或恢复加密快照，请勿混淆生产机管理密钥与第三方凭据（详见[生产机配置](../ops/host-setup.md#通过同站-https-操作)）。重新打开页面即可核对配置和进度。无需下载证券目录、购买历史种子或逐个启动进程。网关需要人工确认时按提示完成 2FA。

**旧常驻研究机**的安装命令为 `sudo ./install.sh research`，会启动服务。新课题按[研究任务入口](../docs/research-workflow.md#研究任务入口)核对版本，不安装此角色。安装器校验相同发布凭证，只展开离线运行时和研究依赖。无需 Web、数据库服务、券商和行情密钥。旧实例的 `sudo fertile setup` 用于导入研究专用 Drive 配置和本机已批准的任务目录。缺少其中一项时服务保持等待。每次只执行一项本机获准的任务。见[授权与接收结果](research-service.md)。

两种角色都支持 `sudo fertile status --json`、`sudo fertile doctor`、启停、升级和回滚。生产机的 `doctor` 与 `status`（含 `--json` 的 `local_access` 与 `public_access`）分别展示本机回环服务健康（`127.0.0.1:8090` 与 `127.0.0.1:8091`）和公网 HTTPS 入口状态。同角色重复安装保留配置及进度，角色冲突会拒绝。已登记生产机如需切换版本，请使用 `sudo fertile upgrade`。重装会阻止隐式停机升版。安装失败先检查网络和磁盘，再用原命令重试。

受管 PostgreSQL 自动创建 Web 角色并通过本机 Unix socket 验证系统身份，无需填写数据库密码。需要邮件时，在同站「连接与凭据」[录入和测试 SMTP](../ops/host-setup.md#smtp-邮件)。业务投递进程默认关闭。

## 选择生产机访问方式

首次运行 `sudo ./install.sh production` 时，交互终端询问一次，回车选仅本机。下面三个参数互斥，均可跳过询问，适用于签名包和指定提交的源码安装。指定版本、源码、目录或入口时跳过提问。无人值守及 `--dry-run` 不提问。省略选项时新机仅本机可用，重装或升级保留已有入口。预演只展示计划并做预检，不申请证书。

| 安装命令 | 使用条件和结果 |
| --- | --- |
| `sudo ./install.sh production --local-only` | 不需要域名，先通过本机 8091 初始化和采集。 |
| `sudo ./install.sh production --domain dashboard.example.com` | 先把公网 DNS 的 A 和所有 AAAA 记录指向本机（或已正确回源的合法代理/NAT），放行并转发入站 TCP 80/443。安装器检查公网解析、本机端口、只读核验 UFW 默认入站策略与有效规则及现有 Caddy，使用系统软件包自动签发、续期并将 HTTP 重定向至 HTTPS。 |
| `sudo ./install.sh production --public-origin https://dashboard.example.com` | 复用 [已有反代](linux-server.md#5-可选-https-反代与公网验证) 或隧道。可用带匹配受信证书的 IP 和非默认端口。域名无需直接解析到本机。只填浏览器来源，不能附带路径、凭据或查询。 |

装好后可以单独切换，先用 `--dry-run` 查看实际 Web 上游和预检结果。以下命令按需任选一个。

```bash
sudo fertile access --domain dashboard.example.com
sudo fertile access --public-origin https://dashboard.example.com:8443
sudo fertile access --local-only
```

来源写入实例的 `config/runtime.env`。变更时只重启 Web，浏览器需重新登录，无需重编译或轮换 Token，采集和账本保留，本机 `8090` 与 `8091` 始终仅监听回环地址 `127.0.0.1`。自动模式在空白机屏蔽软件包默认的 `caddy.service`，使用独立的 `fertile-https.service`、`/usr/local/lib/fertile/state/Caddyfile` 和持久证书目录 `/var/lib/fertile-https`，仅将 Caddy 运行期告警与错误输出到系统 journal（不开启站点 HTTP 访问日志，不记录请求头或凭据），并兼容旧版受管 `Caddyfile`。不要手改受管站点。切回本机时会关闭受管代理并删除公开来源。已有网关或隧道仍由持有者负责，务必自行撤掉公网转发。

首次带 `--domain` 安装及 `sudo fertile access --domain` 重试时，安装器只读执行 `ufw status verbose` 检查 UFW 是否启用、默认入站策略以及 IPv4/IPv6 的 TCP 80/443 有效规则（支持 `80/tcp`、`443/tcp`、`80,443/tcp`、`Nginx Full` / `WWW Full` 等常见配置）。若发现 UFW 已启用、默认拒绝/阻止入站且明确未放行 TCP 80 或 443（例如仅放行 SSH `22/tcp`），会立即终止公网入口切换并提示执行 `sudo ufw allow 80/tcp` 与 `sudo ufw allow 443/tcp`，同时提醒核对云厂商安全组/云防火墙和公网 DNS，避免无效等待 180 秒。若未安装 `ufw`、权限不足或存在按网段/网卡/自定义应用的复杂规则，安装器如实说明检查限制并继续后续验证，绝不误报或擅自修改系统防火墙。

入口验证使用系统信任库，不携带任何 Token，按阶段依次显示准备进度、超时上限（自动签发模式上限 180 秒，外部来源模式上限 10 秒，本机回环就绪上限 45 秒）及周期性等待探测状态，依次核验首页 `/`**（200）**、游客能力 `/api/v1/me/capabilities`**（200）**与未登录管理页 `/manage/production/`**（401）**。验证失败时自动回滚公网入口与受管站点，保留原有有效配置和本机服务，并在 `/usr/local/lib/fertile/state/public-access.json` 记录脱敏诊断：

- **分阶段错误分类**：明确区分 UFW 预检阻断（`ufw_blocked`）、TCP 连接超时（`connection_timeout`）、连接被拒绝/重置（`connection_refused`）、TLS 握手或证书校验/签发失败（`tls_handshake`）、公网代理返回 `HTTP 502`（`http_502`）、其他非预期 HTTP 状态码（`http_status`）及游客接口响应不符（`capability_mismatch`），展示失败路径、状态码、脱敏 Caddy 摘要、回滚结果、当前生效访问方式及原地重试命令。
- **DNS 与代理排查**：当本机健康且端口已放行但公网探测失败（如外部代理返回 `HTTP 502`）时，输出本机当前解析结果并提示对比本机与外部公共/权威 DNS 解析，核查域名 NS 切换缓存、旧 DNS 区同名 Cloudflare Tunnel 残留记录及 CDN/反向代理回源配置。合法 CDN 或外部代理配置受支持，解析到代理地址本身不会被判为错误。
- **状态核验与成功引导**：`sudo fertile doctor` 与 `sudo fertile status`（含 `--json`）区分本机回环健康与公网 HTTPS 状态（`local_only`、`ready`、`rolled_back` 含最近脱敏失败原因与重试命令、或 `degraded`）。验证成功后，命令行会明确提示先通过「首页 → 管理 → 生产机管理密钥」登录，再进入「数据链路与运维 → 接口设置 → 管理生产机 → 连接与凭据」配置第三方连接与凭据。最后用浏览器按[同站登录步骤](../ops/host-setup.md#通过同站-https-操作)确认保存、回读和退出。

### 系统更新占用软件包锁

新机开机后 `unattended-upgrades` 常会持有 dpkg 或 apt 锁。安装器引导、系统依赖和 Caddy 安装遇到锁冲突时，会显示占用进程和最长等待时间，同一次依赖安装的索引更新与安装合计最多等待 600 秒，锁释放后自动继续。只有 apt 以退出码 100 报告锁冲突时才等待，其他失败（包括缺少软件包、无 root 权限或 dpkg 需要修复）立即停止并保留原始错误。安装器不会删除锁文件、结束进程或停用系统更新，也请不要手动这样做。

超时发生在依赖预检或引导阶段时，等系统更新结束后重新执行原命令。发生在配置 HTTPS 时，本机服务、数据、配置和管理密钥保持不变，输出会分行说明本机服务与公网入口各自的状态，并给出原地恢复命令，例如 `sudo fertile access --domain dashboard.example.com`，之后运行 `sudo fertile doctor`。重试不需要重装或重置管理密钥。中断后重试会识别安装器自己写入的 `fertile-https.service` 和屏蔽的 `caddy.service`，不会误判为已有 Caddy。

提示默认使用中文。显式选择 `C`、`POSIX` 或其他非 UTF-8 区域设置，或在 `TERM=linux`（如云控制台）、`TERM=dumb` 下运行时，密钥安全提示、等待进度、超时、诊断状态和入口恢复提示均自动改为 ASCII 英文，避免乱码。

## 发布状态与最低条件

源码版本见 [VERSION](../VERSION)。`v1.0.0` 的标签和旧清单保持原样，未提供签名的 GitHub Release。候选以完整提交、验收运行、release_id 及摘要识别。本文中 `TAG` 仅指已正式发布、获准部署的签名版本。仅有标签、版本号或候选时，默认安装安全停止。可对照下文选择已审核且已推送的源码，或在隔离主机上演练独立签名的候选。

| 项目 | 预编译 | 显式源码安装 |
| --- | --- | --- |
| 主机 | Debian 12 或 Ubuntu 24.04，x86_64，systemd，Bash，管理员可运行 apt | 同左，还需允许访问递归子模块和工具链源 |
| 安装检查下限 | 2 CPU、2400 MiB RAM、6 GiB 可用空间 | 2 CPU、13500 MiB RAM、持久根和 `/opt` 所在文件系统各检查 40 GiB 可用 |
| 网络 | 首次依赖使用发行版镜像，签名制品使用 GitHub、Sigstore 与 HTTPS CA | GitHub、Rust、Python/uv、LLVM、Node/pnpm、npm、PostgreSQL 等锁定来源 |
| 运行 | 安装前无需 Git、Rust 和 Node。离线轮子在目标机建立 Python 环境 | 锁定 Rust、Clang/lld、Python、uv、Node、pnpm 和 PostgreSQL，首次独立构建两种 Wheel |

升级另需至少两倍当前 data、config 与 secrets 文件总量的空间，另留增长和归档余量。资源门槛用于预检，不能代替对实际数据量的容量规划。其他系统、架构、同机多实例、跨 PostgreSQL 主版本升级、外置数据库/数据挂载和活跃交易不在一键维护范围。

## 安装入口

首次执行的安装器自身必须来自已核对的总仓提交，或已经独立验签的 Release。仓库里的 `install.sh` 需要旁边的 `scripts/` 和 `deploy/`，正式发布的同名文件内置控制器，可单独复制。不要把网络返回内容直接交给 root shell。先看帮助和预检。

~~~bash
./install.sh --help
sudo ./install.sh production --dry-run
# 仅供已有研究机离线预检
sudo ./install.sh research --dry-run
~~~

系统缺少 Python 时仅显示引导提示，正式运行由 apt 补齐 Python 和 HTTPS 证书。已有 Python 时，上述预检只查本机平台、资源、端口和缺失包，此步不查询线上版本，不创建服务或切换指针。要核对线上目标，额外指定 `--version "$TAG"` 或 `--from-source --commit "$(git rev-parse HEAD)"`。预检通过 GitHub API 确认正式资产齐全或源码包含构建清单。在线预检不下载完整制品，安装时须逐项验签。指定离线候选时，预检会在临时目录读取实际文件并校验签名和摘要。升级与回退预检另查当前进程、迁移记录、维护条件及备份空间，回退还要复核旧版身份与迁移兼容性。

### 首次信任和取得单个安装器

在非特权终端操作。需要系统信任的 Bash、CA 证书、curl 和 sha256sum。先从独立可信渠道取得所有者已验证的发布标签和安装脚本 SHA-256，例如在受控验证机上由发布管理员核对 Sigstore 工作流身份与签名，再通过已认证的部署清单分发两个值。不能从同一下载地址抄取摘要作为首次信任。缺少独立依据时停止，不授予 root 权限。

在 Bash 中设置 `TAG` 和 `INSTALL_SHA256` 为上述真实值，以下命令只下载一个文件到新目录。网络或校验失败均会停止。最后一行按指定版本安装。若要选择最新稳定版，验证成功后将最后一行改为 `sudo bash install.sh production`。

~~~bash
(
  set -eu
  umask 077
  [[ ${TAG:?} =~ ^v(0|[1-9][0-9]*)\.(0|[1-9][0-9]*)\.(0|[1-9][0-9]*)$ ]]
  [[ ${INSTALL_SHA256:?} =~ ^[0-9a-f]{64}$ ]]
  dir=$(mktemp -d)
  cd "$dir"
  curl --disable -fsSL --proto '=https' --proto-redir '=https' \
    "https://github.com/viramoon/fertile/releases/download/$TAG/install.sh" -o install.sh
  printf '%s  install.sh\n' "$INSTALL_SHA256" | sha256sum --check --strict -
  sudo bash install.sh production --version "$TAG"
)
~~~

### 使用已发布制品

正式安装和升级先核对公开、非预发布的 GitHub Release、精确版本和完整资产。控制器自动获取并按固定摘要校验 cosign，用 `https://token.actions.githubusercontent.com` 和 `https://github.com/viramoon/fertile/.github/workflows/release.yml@refs/tags/$TAG` 验证 `SHA256SUMS.sigstore.json` 对 `SHA256SUMS` 的签名。逐一检查索引中的五份文件，包括发布说明与 Nautilus 源码，校验平台、提交、回放和控制器后才暂存。首台生产机无需另行安装 cosign。

可追加 `--root /srv/fertile-replay`。若省略版本，显式执行安装时只选择 GitHub Latest 稳定发布。安装器在受保护的临时目录使用固定摘要的 cosign 再次验证索引，下载本平台包、清单和控制器并核对摘要。下载失败保留原实例，网络恢复后重跑原命令。没有匹配的签名制品时直接停止，源码模式须明确选择。

验签机需要通过 HTTPS 刷新 Sigstore 的 TUF 信任元数据。必须经过代理时，由管理员为安装进程配置受信的 `HTTPS_PROXY` 与 `NO_PROXY`（或小写变量）。验证器仅继承这些路由设置，使用临时的独立缓存和系统信任库。不要在命令或日志中包含代理凭据。apt 和源码构建所需的网络访问要另外检查。无法刷新时先修复网络，禁止跳过身份、签发方或摘要核验。

### 正式离线包

将同一正式 Release 的七份文件原样放到空目录，包括 `SHA256SUMS`、`SHA256SUMS.sigstore.json`、`manifest.json`、`install.sh`、`RELEASE-NOTES.md`、`nautilus-source.tar.zst` 及 `fertile-$TAG-linux-amd64.tar.zst`。在受信联网机先核对已公开的稳定发布和七份资产。离线机无法在线确认发布是否已撤销。安装器从包名识别版本，要求绝对路径、root 所有且组和其他用户不可写，逐级检查父目录，拒绝链接、混入演练公钥、额外文件和版本冲突。

离线机预装系统依赖，另由管理员在受保护的 `/etc/fertile/` 部署通过 Sigstore TUF 核验且仍有效的 `sigstore-trusted-root.json`，以及 `cosign-linux-amd64`。核对[控制器锁定的版本和摘要](../scripts/release_control.py)。这些信任材料独立于发行目录。离线验签用 `--offline --trusted-root`，不回退到网络或演练密钥。断网安装请选择仅本机入口。自动签发证书、外部数据源及网关下载另需联网。

~~~bash
sudo bash install.sh production --package-dir /srv/fertile-release
sudo fertile upgrade --package-dir /srv/fertile-release
~~~

### 源码构建

以下各行是独立选项。默认或指定正式标签时，从该正式发布验证控制器及源码提交，核对远端附注标签后按完整 SHA 拉取。显式 SHA 可在首个签名发布前用于隔离验收，须事先审核远端提交。此模式使用独立信任的安装器或已登记的控制器，远端源码中的控制器文件必须和它逐一匹配。控制器发生变化时，先按下文独立批准其摘要，或迁移至匹配的可信控制器。不得从服务账户的构建目录选择 root 入口。

~~~bash
sudo bash install.sh production --from-source
sudo bash install.sh production --from-source --version "$TAG"
sudo bash install.sh production --from-source --commit "$SHA"
~~~

安装器在 `/opt/fertile-src/build` 创建临时 checkout，按指定 tag 或 40 位小写提交检出，检查总仓与所有嵌套 gitlink。临时 checkout 用后清理。工具和缓存依锁定输入隔离，编译使用普通账户。只有本机 release 与 ci-pr 的独立回放均通过固定预期、逐项相等且交付清单与 release 摘要相符，才允许切换。历史标签没有格式 2 的控制脚本，不能用它补造新式签名包。

#### 无正式资产时的源码信任

在受信验证机上先独立审核 `viramoon/fertile` 已推送的完整提交及其控制器。以下命令从审核过的 Git 对象生成隔离验收用的单文件安装器，不带工作区改动。仅在完成审核后运行。请在验证机的总仓中设置 `SHA` 为该 40 位提交号。

~~~bash
(
  set -euo pipefail
  [[ ${SHA:?} =~ ^[0-9a-f]{40}$ ]]
  dir=$(mktemp -d)
  git archive "$SHA" install.sh scripts deploy | tar -x -C "$dir"
  cd "$dir"
  python3 -IB - <<'PY'
from pathlib import Path
import sys
sys.path.insert(0, str(Path.cwd() / "scripts"))
from release_control import controller_id, installer
print("controller SHA-256", controller_id(Path.cwd()))
Path("install.sh").write_bytes(installer(Path.cwd()))
PY
  sha256sum install.sh
  printf '已审核的隔离安装器 %s/install.sh\n' "$dir"
)
~~~

在独立渠道分发安装器摘要和特定提交的控制器摘要，二者不可混用。新机验证安装器摘要后可直接用 `sudo bash install.sh production --from-source --commit "$SHA"`。已登记实例可在任意目录用 `sudo fertile upgrade --from-source --commit "$SHA"`。与当前受信控制器一致时，无需额外准备。否则由管理员把已批准的控制器摘要单独作为一行写入 `/etc/fertile/source-controllers/$SHA.sha256`，文件与父目录均由 root 所有且组和其他用户不可写。此时程序只从对应提交取得固定文件，核对完整控制器摘要和协议后使用。缺少审批、文件不全、协议不兼容、未能取得已推送的源码或不支持当前清单格式时停止。不得把未经审核的提交号或同源摘要直接作为执行 root 代码的授权。

### 隔离候选

生产授权前仅在无真实数据的实验主机演练。CI 在校验同一验收目录之后生成一次性 Ed25519 密钥，用 `openssl pkeyutl -sign -rawin` 签署 `SHA256SUMS` 为 `SHA256SUMS.sig`。私钥不得进入包，公钥单独放在全路径均由 root 控制的目录。不得从待验证目录取信任根。若已独立验证候选和来源，使用与签名目录相符的版本及完整 SHA。

~~~bash
sudo ./install.sh production --root /var/lib/fertile --version "$VERSION_TAG" --commit "$SHA" \
  --candidate-dir /opt/drill/candidate --trust-key /root/drill.pub
~~~

此入口只供演练。相同版本号的候选依提交区分。独立签名验证、审批与回放观察见[发布流程](../docs/release.md)。

## 首次启动和日常操作

以下端口、数据库和回放检查仅用于生产机。研究机只需检查 `fertile-research.service`，用 `sudo fertile logs research` 看运行记录。

root 只管理依赖、账户、系统状态、签名验证、控制器交接和 unit。专用无特权用户和同名组 `fertile` 负责编译、解包应用、数据库与业务进程。无需给运行账户 sudo。首次默认 `stable`、`replay`，策略同步关闭。PostgreSQL 走本地 Unix socket，Web、Finance API、collector 默认监听本地 8090、8081、8082。8080 保留。就绪检查核对进程、实际可执行文件、Web 版本与提交、SQLx 迁移历史、数据库、Finance 熔断和新鲜的非空回放行情。受管生产机由服务用户从本机受保护的 `secrets/web.env` 读取当前凭据，直连环回 Web 检查上述详情，不经过代理或重定向。缺少有效凭据时检查失败，不能开放游客接口代替核验。目标 unit 提前 active 时仍会等待，最长约 12 分钟。

| 位置 | 用途 |
| --- | --- |
| `/var/lib/fertile/releases/<sha>`、`current` | 各版本完整目录与原子指针，历史目录用于回滚 |
| `config/runtime.env`、`secrets/` | 非敏感配置与受限凭据，重装保留 |
| `data/`、`backups/` | PostgreSQL、回放、任务及研究数据与停写快照 |
| `data/research/research-v2/` | 默认部署为运行账户新建 0700 的本机研究根和专用收件箱，保留已有目录或自定义挂载。共享只读目录须单独准备可写收件箱，见[存储约定](README.md) |
| `tools/`、`cache/`、`logs/`、`run/` | 按版本隔离的运行工具、缓存、日志和锁 |
| `/usr/local/bin/fertile`、`/usr/local/lib/fertile/` | 管理入口、按内容部署的控制器和受保护的安装记录 |

无需进入源码工作区或加载 env.sh。启动后在本机访问 `http://127.0.0.1:8090/`，远程使用受控 SSH 转发。仅在维护窗口执行影响可用性的命令。

~~~bash
sudo fertile version
sudo fertile status --json
sudo fertile doctor
sudo fertile logs web
sudo fertile stop
sudo fertile start
sudo fertile restart
~~~

生产角色已包括原 `--setup --with-gateway` 能力，按锁定摘要异步安装只读 IB Gateway 和 Theta Terminal，首次下载失败不阻塞 Web。安装不授予策略、Paper 或 Live 权限。旧命令不带角色时仍沿用原组件选择逻辑，未明确启用配置页的旧实例不会自动生成管理令牌。手动管理令牌见[账户与管理令牌](linux-server.md#2-配置行情与管理令牌)。

[旧 `colab-task.v1` 调度](../ops/host-setup.md#配置-drive-研究任务)另行授权，默认关闭。安装器不会登录 Colab。单独核对原任务目录、研究账号明文授权与云端预算后，才可让锁定的 Finance 协调器处理已下发任务。升级、迁机或回退前，先核实协调进程已停、活动会话归零并单独保全研究控制账本。旧版控制器可能拒绝新增配置字段，回退须使用获准的兼容配置副本并核对历史密钥及账本，不得用空配置覆盖原件。

停机升级快照覆盖本机完整数据树。升级与回退对 `data/research/drive-colab` 已有目录加独占锁，锁冲突时停止维护。已登记安装还会锁定并核对 `data/research-dispatcher/admission-v1`，详见[研究任务回退](../docs/research-acceptance.md)。自动回退会核对这些目录与停机副本，任何内容差异，包括 SQLite 日志变化，都须先人工对账，避免回退覆盖新认领或回收记录。[通用备份](../ops/backup.md)另外排除整个协调目录。

以下限制指更换主服务的回放行情源，独立采集不要求更换行情源。

切换至已授权的只读 IBKR 前必须退出自动维护路径，依照 [Gateway 运维](../ops/ibgateway.md) 核对账户、权限、端口和白名单。交易或执行有未完成任务时先按 [Paper 安全流程](../ops/paper-trial.md) 停机对账。自动升级、自动启停和本流程的 doctor 只覆盖受控 replay 基线，其他配置按[手动 runbook](../ops/ruler-runbook.md)操作。

## 升级、故障恢复和回滚

受管旧安装按生产机识别。停写并备份后，使用新安装器的 `production` 命令补齐配置页和客户端。已有手动采集进程先沿用原配置，接管同一账本前先停旧写入端。核对本地数据根、许可标识、历史盘和凭据，勿为已有归档新建密钥。升级后检查覆盖区间、采集进度、任务和历史回执。未确认停机对账时不要切换。原非 root 研究节点沿用原运行方式，先备份原私有目录和任务，再核对原授权与运行身份。禁止让两个进程使用同一工作目录。受管研究机升级仅切换程序和匹配的运行版本，保留 worker 下的策略、许可、缓存与进度。

### 已登记实例的操作

在任意目录运行。检查和预演可先执行，升级命令按需选择一个。发布不会主动更新生产机。

~~~bash
sudo fertile version
sudo fertile check-update
sudo fertile upgrade --dry-run
sudo fertile upgrade
sudo fertile upgrade --hot
sudo fertile upgrade --maintenance
sudo fertile upgrade --version "$TAG"
sudo fertile upgrade --from-source
sudo fertile upgrade --from-source --commit "$SHA"
sudo fertile upgrade --package-dir /srv/fertile-release
sudo fertile drive-migrate --dry-run
sudo fertile drive-migrate --execute
sudo fertile drive-migrate --recover
sudo fertile drive-migrate --rollback-check
sudo fertile upgrade-status
sudo fertile doctor
sudo fertile status --json
~~~

`check-update` 查询线上发布及资产，不下载或验签应用。在线升级预演在临时目录核对签名、清单及控制器，不解包应用，不修改实例。离线预演核对全部文件摘要。源码指定 SHA 时，源码构建和组件差异待验证。根据可用证据查看目标、组件、迁移、磁盘、停服范围、采集和回退条件，同时以只读方式列出 Drive 远端格式转换链、受影响对象、需重写数据量、暂存空间、凭据来源、热切换条件及回退条件（零远端写入、不请求私钥、不打印原始数据）。执行会重新取证，需固定目标时显式传版本。

**Drive 远端逐版转换与新机直装绑定旧盘**：

- **版本与前驱锁定**：发布清单显式锁定真实直接前驱版本（如 `v1.1.1` 提交 `e933e0aadd091e07e98278c2a5100c8bbe570e6d`）及制品与转换器摘要，独立记录应用版本、远端目录布局版本、六个数据集（`universe` / `history` / `options` / `macro` / `fundamentals` / `research`）格式版本与三轴配置版本（`layout_version` / `envelope_version` / `payload_version`）。补丁版本格式未变时按校验摘要复用原对象；跨版按相邻转换链（`A → B → C`）逐步执行，缺环、未知来源、远端版本更新或同目录混存未声明格式时立即停止并报告所需版本，禁止猜格式或跳步。
- 前驱的 `artifact_sha256` 取自 [v1.1.1 正式发布](https://github.com/viramoon/fertile/releases/tag/v1.1.1) 的 `SHA256SUMS` 中 `fertile-v1.1.1-linux-amd64.tar.zst` 一行。核对校验文件的摘要与附注标签一致，再单独核对提交、子模块、文件摘要和格式。发布前检查会拒绝摘要不符、前驱重复和字段缺失的清单。
- **首次接入既有 `fertile/` 基线与真实分区扫描**：对无 `manifest.json` 的存量目录扫描全部文件，读取 `.parquet` 魔数与 Footer/Schema（覆盖不同列结构的活动分区与冷分区）及 `.json` 分区，同时明确区分 `data/universe/catalog-manifest.v1.json`、`data/universe/snapshots/*.json`、`data/universe/definitions.csv`、`data/universe/*.sqlite` 等目录元数据与索引、`config/*.csv` 配置清单、`registry/releases/*` 研究与策略发布登记目录及历史恢复点；遇未知扩展名、损坏 Parquet 或未声明对象立即阻断，绝不按空集放行。转换时自动补齐根清单、暂存区与版本化配置目录，绝不对根目录执行删除远端独有文件的镜像同步；重复执行严格幂等。
- **隔离暂存、立即配置同步与持久化切换日志**：受管升级入口（`admin_upgrade.py` 与 `sudo fertile drive-migrate --execute` / `--recover`）严格核验本机受保护业务配置、凭据文件、普通配置及已绑定 age 公钥与远端已提交修订和摘要一致（绝不以修订非空替代本机完整性）；缺少字段或修订不一致时立即阻断并保留旧版清单，等待持有人在受信环境解锁。完整同修订时默认自动装配公钥配置回调（无需私钥），从当前已提交基线在 `.fertile-staging/<batch_id>/` 隔离生成目标格式并分批落盘断点，校验清单、行数、时间范围、稳定标识、精确数值语义、Parquet 数据页与列结构、引用关系、SHA-256 及新版只读回读；每个相邻步骤生成并校验候选配置后立即上传至候选位置并强制回读确认，提交根 `manifest.json` 前强制回读验证远端配置已达目标版本且摘要一致（缺回调或回读未确认一律 fail-closed 阻断）。切换前暂停写者、验证单写与基线未被并发改写、追平增量及最终配置修订，经持久化切换日志协调远端与本机提交（含远端提交与本机切换之间中断的幂等恢复）；崩溃重启按日志幂等完成或撤销，新读者绝不见半转换目录。
- **新机直装最新版绑定旧格式或同格式 Drive 与待接管期全局写入封锁**：安装器准备离线迁移工具与本机恢复入口，不要求私钥即可正常结束。新机导入 rclone 后先调用独立远端迁移入口只读预检（`sudo fertile drive-migrate --dry-run` 或本机管理页 `drive-migration-preflight`），不依赖旧实例；**无论跨版本还是同格式，预检均优先核验活动写者标记**，检测到旧机活动写者时进入 `preview_only_old_writer_active`（只读预览、零远端写入）。待接管期间 `host_setup.py` 全局拦截所有业务配置写入与后台自动重试同步（返回 `migration_unlock_required`，保证零远端写入）。持有人在「备份与恢复」预览并确认 `age-unlock-apply` 时，**`confirm_takeover_isolated` 缺省、非布尔或为 `false` 一律按拒绝处理**（绝不视为同意），且跨版本解锁迁移与同格式直接恢复两条路径在提交前均重新实时核验远端修订与活动写者（含预览后新出现的活动写者）；任一条件不满足即拒绝并维持只读与零远端写入。校验通过后执行同一套相邻链（`A → B → C`）发布根 `manifest.json`（若存在 v1.1.1 旧 `crypt` 历史目录则协调独立暂存迁移校验后再切换，不误判明文），将状态推进至 `completed` 并分开回报 `files_restored`、`format_migration` 与 `business_effective`，保持 `#308` 交易授权默认关闭；失败时回滚保留旧远端状态并维持写入封锁。
- **回滚保护**：切换提交时在根清单与切换日志持久化受管目录（`data/`、`config/`、`backups/`、`research/`）全量对象基线快照（`post_switch_baseline_objects`）。`sudo fertile drive-migrate --rollback-check` 与正式回滚前均扫描真实远端受管目录树并逐项比对基线，尚无新增、修改或删除对象时才允许安全回退到旧程序与旧清单（`--rollback`）；一旦检测到任何新增历史分区/文件、修改或删除对象、新增配置修订或凭据撤销记录（即使未显式登记写入日志）且无法证明无损反向转换，系统保留新数据并阻止直接回滚，转隔离恢复与对账。历史恢复点独立登记、按需解锁逐版转换，不批量改写；回滚窗口结束且恢复能力验证通过后才清理未引用旧对象。

默认升级和 `--hot` 均禁止退化为整栈停机。缺少依赖摘要、涉及写入端变更或有迁移时停止，先核对[热升级边界](hot-upgrade.md)。使用 `upgrade-status` 区分 current、下次启动选定版本和实际进程，未确认的版本保持未知。采集水位与缺口只证明核验过的来源和时间段。无法证明连续性时先保护现场。

`--maintenance` 显式允许整栈停机，采集会暂停。先在外部保留经验证的灾备副本。全局操作锁与实例控制锁拒绝并发，签名、摘要、平台、服务身份与 PostgreSQL 迁移校验不通过时不切换。HTTP 写入口暂停后最多等待 90 秒排空排队和执行中的回测。超时恢复入口，不主动重投任务。随后停止整组服务，校验停机后的 `data`、`config`、`secrets` 拷贝并保存在 `backups/upgrade-<id>`，原子更新 current，重装与该提交对应的 unit，启动并验证后才记录成功。快照含机密，须限制访问与保留周期。

### 控制器交接与一次性迁移

已登记但没有交接能力的生产机，先核对现有实例及安装根，使用独立验证的新脚本执行一次迁移。旧事务须先使用原控制器恢复。仅更换管理入口和独立恢复入口，保留旧控制器、应用、配置和业务数据，不重启服务。没有登记记录的 v1.0.0 见[接管流程](#现有-v100-接管)。

~~~bash
sudo bash install.sh production --migrate-controller --dry-run
sudo bash install.sh production --migrate-controller
sudo fertile doctor
~~~

升级时，原控制器验证目标来源、文件清单、摘要、交接协议和恢复协议，完整暂存后把受保护的 `state/controller-handoff.json` 落盘。原进程通过 `execve` 交给受信目标控制器，保留 PID 和两把锁。新控制器复核登记的根、提交和文件，再制定并执行切换方案。旧控制器按摘要保留在 `/usr/local/lib/fertile/controllers/`。若交接中断，先运行 `sudo fertile upgrade-status`，再运行 `sudo fertile recover`。管理入口损坏时可单独运行 `sudo fertile-recover`。恢复只处理原事务，不会接着发起新升级。若校验仍失败，请保留事务和两个版本，按下文执行隔离恢复。

新版回测工作进程与[备份恢复工具](../ops/backup.md)只按同一提交整包切换。启用前核对实际执行的 `scripts/backup.py` 已在 `writer_locks` 检查 `lease-*.lock` 和 `publishing-*.lock`，确认独立备份任务也已切到同版工具。禁止单换 worker 或用旧工具恢复新队列。降级先关闭接单，用新版本核对队列并排空任务，确认所有工作进程和子进程退出、执行锁已释放，再切回旧整包。停机或对账不完整时保持新工具并暂停降级。本项不需要数据库迁移。

在线排空允许空闲的工作进程常驻。即使任务已结束且租约清零，子进程仍可能持有执行锁。整栈停服后，控制器在复制或置换数据目录期间独占现有的 `worker.lock` 和两种执行锁。恢复中断后重试也会检查原快照、失败目录和暂存副本。发现占用时先核对事务阶段和进程，待残留进程退出并确认队列状态，再执行恢复。发现冲突路径、异常所有者或校验不符时保持停机并人工核查，禁止手删锁、覆盖原快照或手工改名。

只读排空若报告回测库有待回滚日志，先中止切换，停稳两棵队列的写入者及其子进程，关闭自动重连。保留原库、全部旁文件及最后可信副本，核实原卷、服务身份和锁。由原版本受管写入进程在隔离接单的条件下让 SQLite 完成恢复，再停稳并核验完整性、任务状态、租约和执行锁。重新执行只读排空，通过后才继续。恢复失败或账目不明时保持停机，不删除日志、不改写任务状态。

整栈维护会移动整个 `data`，即使当前只用回放，也要排空 `data/finance-state/backtests` 和 `data/replay/finance-state/backtests`。先停用并核实所有写入该主机的研究发布、评价和管理任务，包括独立用户计时器及使用外部协调目录的进程。按[研究服务备份与恢复](research-service.md)分别保留各角色的专用快照和最新外部检查点。目录锁和数据库写锁无法代替停服确认。

还要退出使用这两棵队列和默认收件箱的命令行、只读查看器、空闲连接池、监控及独立备份工具。关闭其自动重连，确认已停止全部服务、工作进程及持库的子进程。备份由独立进程保持这三处已有数据库的写事务，直至原件和副本索引复核、落盘和回执完成。备份失败不会切到新版本。不要用没有事务确认的临时拷贝替代最后可信快照。

迁移版本变更且新服务未通过检查时，整栈恢复在换树前还会核对两棵队列的 `jobs` 记录、幂等键、编号水位和租约。中断后续做会复查 `failed-data` 中保留的队列。仅创建空队列或整理 SQLite 日志不算新作业。迁移版本相同的普通升级不执行这次物理回写。

物理恢复只适用于受支持的 Linux 本地文件系统。要求进程间记录锁有效。遇到 WAL 库还需该服务用户能对自有文件使用 Linux 文件租约（`F_SETLEASE`）。这个检查仅用于 WAL 物理恢复。控制器在两次改名间持有记录锁，并在改名前后探测仍指向旧 inode 的空闲 WAL 连接。若提示 `WAL recovery requires Linux file leases`，请保持停服，核对实际挂载和系统能力。在原有权限下不能确认独占时改走人工恢复，禁止提权绕过、删日志或在线更换日志模式。

若提示 `database guard exited`、库仍在使用或改名中断，保持停服。原始校验依据是事务记录及对应的 `backups/upgrade-<id>/data`。第一次改名前，最新业务历史在运行目录 `data`。第一次改名后，这份历史保存在同一备份目录的 `failed-data`，待装副本在 `restore/data`。第二次改名后运行目录已有待验副本，仍须复核 `failed-data` 和已装副本。排除占用且确认没有新增业务后用同一事务执行 `sudo fertile recover`，由控制器复核原件、活动目录与暂存目录。校验或对账失败时不得自行选一份启动。

若提示 `backtest jobs changed`、`active backtest lease` 或队列仍有写入者，保持停服和暂停接单。保留原快照、事务、当前目录和已生成的 `failed-data`，不要反复重试、删除目录或重交原幂等键。先核实全部写入者已退出。若仅有锁占用且业务未变，释放后再执行 `sudo fertile recover`。若有新增、取消、执行结果或水位变化，在隔离副本逐项对账，确认最新终态、请求与幂等键对应关系并完成独立恢复后，方可恢复接单。

整栈停机快照包含默认研究收件箱，不能代替角色专用快照或检查点。恢复前按实际表结构和记录核对 `data/research/research-v2/requests.sqlite`，仅 SQLite 检查点整理不会改变判断。若出现 `research inbox changed`，保持停机，保留快照和原目录，逐项核对登记、控制修订、结果、交换见证及角色账本，以最新暂停、取消和降额为准。未完成对账及独立恢复前禁止覆盖收件箱、删除事务或重启调度。

~~~bash
sudo fertile recover
sudo fertile rollback --dry-run
sudo fertile rollback
sudo fertile doctor
~~~

中断后先查看 `/usr/local/lib/fertile/state/pending.json` 和日志，再用 `recover` 或重跑原命令。首次安装尚无管理命令时重跑同一安装器。恢复会优先处理原事务，恢复到旧版后须查清原因再重试目标。迁移失败后，只有确认业务数据未变才能自动恢复旧副本。发现新写入或无法核实时，保留两版数据和事务，停写并在隔离环境人工对账。不要删除未完成事务或通过手改 current 绕过校验。成功记录在同目录 `history.json`。

回退只从已登记的兼容目录选择，可用 `sudo fertile rollback --commit "$OLD_SHA"` 或 `sudo fertile rollback --version "$OLD_TAG"` 指定目标。不同提交使用同一版本号时优先用 SHA。若新版本已接受写入且数据库头或迁移校验与旧版不一致，禁止直接降级。先隔离恢复、对账和确认新写入的处置，见 [Ruler 回退](../ops/ruler-runbook.md#从升级前快照回滚并切回新版)。

回到 v1.0.0 前，先受保护地保存新版配置并停用资料阅读和外部日历。将 `WEB_RESEARCH_LIBRARY_FILE`、`WEB_OPENAI_CALENDAR_KEY_FILE`、`WEB_OPENAI_CALENDAR_MODEL`、`WEB_OPENAI_CALENDAR_RESERVE_MICROUSD`、`WEB_OPENAI_RATE_CARD`、`WEB_OPENAI_OTHER_RESERVED_MICROUSD` 从 `config/runtime.env` 整行移除，留空也不兼容。重新执行 `sudo fertile rollback --commit "$OLD_SHA" --dry-run`。预检、停服前和切换指针前均核对旧版允许的键名，拒绝时不会打印值或自动改写配置。先消除所有未知键并通过预检，再按同一目标回退。切回新版后重新核对授权和额度，再恢复相应配置。

### 本地回放的隔离数据库回退

v1.0.0 的迁移终点为 `20261213000000`。当前候选依次追加 `20261226000000` 子账户审计、`20261226010000` 宏观取证和 `20261228000000` OpenAI 每日用量。普通的 `rollback` 和 `rollback --dry-run` 都会拒绝直接降级。线上、外部库、共享集群或有业务写入的实例仍须走 [Ruler 隔离恢复](../ops/ruler-runbook.md#从升级前快照回滚并切回新版)。保留审计、取证、预算和用量记录，不修改 SQLx 台账，不用旧服务访问迁移后的库。

受管的 stable replay 可在**人工完成对账、确认没有外部写入者且获准恢复后**，使用以下隔离恢复流程。安装器只接受在 v1.0.0 上按顺序追加上述三项、仅前两项或仅第一项的已核准历史，逐项核对 SQLx 版本和校验和。

已应用每日用量迁移时，`app.openai_daily_usage` 必须整表为空，包括 30 天视图之外的日期。`app.openai_usage_30d` 即使没有请求也会列出 30 天。若迁移把 `app.market_calendar_external` 中的 `budget_exhausted` 改为 `failed`，即使用量表为空也会阻止自动恢复和下述回退。须保留原库和备份，在隔离副本中人工对账，不得改回字段或清表来通过检查。

1. 停用外部入口、可选写入进程及日历和宏观取证的外部请求。核对最后一次成功升级从 v1.0.0 直达当前提交，未发生其他事务。比对两份业务数据、角色、权限、队列及研究请求。不得把数据摘要当成完整的业务对账。
2. 由主机管理员在 `/usr/local/lib/fertile/state/` 以 root 独占的 0600 普通文件记录对账结果。文件名为 `reconciled-<升级事务 id>.json`，仅包含 `history.json` 最后一项中经人工核对的 `id`、`previous`、`target`、`backup` 和 `web_data` 五个字段的原值。只对该次升级有效，30 分钟后过期。安装器不会自动生成确认文件。
3. 先执行 `sudo fertile rollback --dry-run --commit "$OLD_SHA"`。只有预检通过且仍在维护窗口内，才按相同 SHA 执行已授权回退。服务在两把操作锁内重查迁移和业务摘要，保留本次停写备份，并在私有 Unix 套接字上分别启动新旧备份的临时只读副本核对数据。审计表必须为空且序列从未使用。若已应用取证迁移，`app.macro_evidence` 也必须为空，尚无候选的未决请求同样阻止恢复。日历、`app.market_calendar_budget` 和其余业务表、序列及大对象均须与升级前一致。若发现额外数据库、任何上述活动、数据不符或备份损坏，停止切换，转人工对账。
4. 校验成功后仅将升级前 PostgreSQL 备份的一份新副本切换到受管目录。原新版集群保留在 `backups/upgrade-<回退事务 id>/migrated-postgres`。研究收件箱和队列保留在原处。用 `sudo fertile doctor`、`sudo fertile status --json` 核对运行版本、迁移历史、研究请求和配置。中断时按上节恢复原事务，保留两个时点的备份。

## 现有 v1.0.0 接管

1. 保留旧标签 `953f5032a37ac2c108bd0d21737a8b66312855e4` 与旧 release、工具、环境文件及完整停写备份。旧版清单不证明 Wheel 优化级别，只作为已核对的回退目标。
2. 检查既有部署使用专用 `fertile` 账户、同名组、同一规范根和系统级 systemd，服务与目录均对应旧提交，`current` 指向本机 `releases/<sha>`。确认无热升级固定选择、外置存储、自定义采集器、额外写入者、挂单或待对账任务。不同用户、云盒子或外挂数据库先按原部署流程迁移到隔离实例，禁止直接递归更改权限。
3. 取得受信新版安装器，指定原 `--root` 按上文的正式版命令执行。首次接管会验证格式 1 和既有 gitlink、运行环境、迁移历史及服务。随后的更新只用 `sudo fertile upgrade`。在同版号的候选演练中始终写明 `--commit` 与独立信任根。
4. 用 `doctor`、业务历史、队列状态和本地 API 复核。旧版回退时指定完整旧 SHA。不要用旧二进制覆盖新目录。

## 常见故障

| 现象 | 处理 |
| --- | --- |
| `dpkg` 权限不足或无法创建持久根 | 由管理员执行统一入口。不要以 root 运行 build 或授予服务用户永久 sudo |
| `node: command not found`、工具链不完整 | 预编译路径不使用 Node。源码路径会引导工具链并加载该根 env.sh。手动实例先执行[引导检查](bootstrap.md) |
| cache 属于 root | 安装器仅将已识别的 root 缓存保留为 `cache.held-<id>` 并重建。符号链接、不明所有者、非空敏感目录须先审查，不使用 chmod 777 或递归 chown |
| 端口、磁盘或平台校验失败 | 检查监听进程、`config/runtime.env`、挂载点和备份空间，修复后再次预检 |
| 网络中断、验签或校验失败 | 查看版本、CA、下载来源与签名身份，从受信入口重试。不可跳过签名、改写清单或自动降级 |
| systemd active 但未就绪 | 查看 `sudo journalctl -u 'fertile-*'`，核对 PostgreSQL、迁移和首条行情。先恢复原事务再处理后续更新 |
