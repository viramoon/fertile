"""Fertile 安装与维护。production 启用本机管理页，research 仅运行离线研究任务。"""

import argparse
import base64
from contextlib import ExitStack, contextmanager
import json
import os
from pathlib import Path
import platform
import shutil
import stat
import subprocess
import sys
import tempfile
import time
from urllib.error import HTTPError
from urllib.request import Request, urlopen

sys.path.insert(0, str(Path(__file__).resolve().parent))
import admin_access as access
import admin_host as host
import admin_transaction as trx
import controller_handoff as handoff
import release_control as protocol
from release_identity import COMMIT, DIGEST, digest, require

ROOT_RECORD = host.STATE / "installation.json"
SOURCE_PINS = Path("/etc/fertile/source-controllers")
VERSION = protocol.VERSION
READ_ONLY = ("check-update", "version", "status", "logs", "doctor", "upgrade-status")
INSTALL_PATHS = (
    "默认安装需要正式签名包，历史标签 v1.0.0 不提供签名包。"
    "隔离验收可在受信、已审核且已推送的总仓提交根目录运行 "
    'sudo ./install.sh --from-source --commit "$(git rev-parse HEAD)"。'
    "独立签名的离线候选须同时指定 --candidate-dir、--trust-key、--version 和 --commit。"
    "详见 deploy/installation.md。"
)


def parser():
    cli = argparse.ArgumentParser(prog="fertile", description=__doc__)
    commands = cli.add_subparsers(dest="action", required=True)
    for name in ("install", "upgrade", "rollback"):
        sub = commands.add_parser(name, epilog=INSTALL_PATHS if name == "install" else None)
        if name == "install":
            sub.add_argument(
                "role",
                nargs="?",
                choices=("production", "research"),
                help="生产机选 production，独立研究机选 research。省略角色保留旧版高级安装行为",
            )
            access.options(sub, required=False)
            sub.add_argument(
                "--migrate-controller",
                action="store_true",
                help="仅迁移已登记生产机的可信管理入口，不切服务",
            )
            sub.add_argument("--root", type=Path, help="默认 /var/lib/fertile")
            sub.add_argument(
                "--setup", action="store_true", help="仅主生产机。安装成功后初始化本机 Web 配置"
            )
            sub.add_argument(
                "--with-gateway",
                action="store_true",
                help="配合 --setup 安装只读 IB Gateway，暂不登录",
            )
        if name == "upgrade":
            mode = sub.add_mutually_exclusive_group()
            mode.add_argument("--hot", action="store_true", help="仅允许可证明安全的热升级（默认）")
            mode.add_argument(
                "--maintenance", action="store_true", help="显式允许通过安全检查后的停机维护"
            )
        sub.add_argument("--dry-run", action="store_true", help="只检查环境和目标")
        sub.add_argument("--version", help="GitHub Release 标签 vX.Y.Z")
        sub.add_argument("--commit", help="完整 40 位候选或回滚提交")
        if name != "rollback":
            sub.add_argument(
                "--from-source",
                action="store_true",
                help="拉取最新稳定版、指定正式 tag 或完整 SHA，在干净目录构建",
            )
            sub.add_argument(
                "--candidate-dir", type=Path, help="本地演练，必须配合 --trust-key 和 --commit"
            )
            sub.add_argument(
                "--package-dir", type=Path, help="受保护的绝对目录，包含完整正式签名包"
            )
            sub.add_argument("--trust-key", type=Path, help="独立配置的候选签名公钥")
    commands.add_parser("upgrade-status", help="查看已登记的组件、实际进程和未完成事务")
    for name in ("check-update", "version", "doctor", "start", "stop", "restart", "recover"):
        commands.add_parser(name)
    entry = commands.add_parser("access", help="切换生产机访问方式，保留采集和密钥")
    access.options(entry, required=True)
    entry.add_argument("--dry-run", action="store_true")
    setup = commands.add_parser("setup", help="生产机初始化本机 Web，研究机导入 Drive 配置")
    setup.add_argument("--drive-config", type=Path, help="研究机授权的 rclone 配置文件")
    setup.add_argument("--grants", type=Path, help="研究机已批准的任务授权目录")
    setup.add_argument("--grant-policy", type=Path, help="研究机一次性策略授权 JSON 文件")
    setup.add_argument("--revoke-policy", help="研究机撤销指定 policy_id 的策略授权")
    choice = setup.add_mutually_exclusive_group()
    choice.add_argument("--disable", action="store_true", help="停止管理页及其子进程，保留凭据")
    choice.add_argument("--rotate", action="store_true", help="轮换管理员令牌并重启 Web")
    choice.add_argument("--with-gateway", action="store_true", help="安装只读 IB Gateway，暂不登录")
    commands.add_parser("logs").add_argument(
        "service",
        choices=(*trx.CORE, "host-setup", "finance-research-dispatcher", "research"),
    )
    commands.add_parser("status").add_argument("--json", action="store_true")
    dm = commands.add_parser(
        "drive-migrate",
        help="独立执行 Drive 远端格式只读预演、逐版转换提交、断点续做或回滚检查",
    )
    dm_mode = dm.add_mutually_exclusive_group()
    dm_mode.add_argument("--dry-run", action="store_true", help="只读预演，零远端写入、不请求私钥")
    dm_mode.add_argument(
        "--execute",
        action="store_true",
        help="执行隔离暂存逐版转换、配置同步回读与持久化切换提交（支持断点续做与重复幂等）",
    )
    dm_mode.add_argument(
        "--recover",
        action="store_true",
        help="按持久化切换日志恢复中断的切流事务",
    )
    dm_mode.add_argument(
        "--rollback-check",
        action="store_true",
        help="只读检查切换后是否存在新增写入及是否允许直接回滚",
    )
    dm_mode.add_argument(
        "--rollback",
        action="store_true",
        help="在确认无新增写入时回滚至升级前清单（已有新写入则阻断）",
    )
    dm.add_argument("--rclone-config", type=Path, help="受保护的 rclone 配置文件路径")
    dm.add_argument("--local-remote", type=Path, help="本地模拟远端目录（rclone local 后端）")
    dm.add_argument("--remote-name", default="setup", help="rclone 远端段名，默认 setup")
    dm.add_argument(
        "--state-dir", type=Path, help="持久化进度与切换日志目录（默认取已安装主机的 secrets/）"
    )
    dm.add_argument("--host-id", default="", help="本次迁移写者标识")
    dm.add_argument(
        "--allow-empty-init", action="store_true", help="显式允许在空远端初始化根目录清单"
    )
    dm.add_argument("--maintenance", action="store_true", help="按维护窗口条件评估预演")
    return cli


def github(route):
    request = Request(
        f"https://api.github.com/repos/{protocol.REPOSITORY}/{route}",
        headers={"User-Agent": "fertile-update-check"},
    )
    try:
        with urlopen(request, timeout=30) as response:
            return json.loads(response.read(1024**2))
    except HTTPError as error:
        if error.code != 404:
            raise
        return None


def latest():
    item = github("releases/latest")
    if item is None:
        return None
    require(
        not item["prerelease"] and not item["draft"] and VERSION.fullmatch(item["tag_name"]),
        "expected a stable public release",
    )
    return item["tag_name"]


def check_remote(args, ref, *, binary_only=False):
    """An online dry run verifies availability, never grants permission to install."""
    if not binary_only and args.from_source:
        path = "scripts/release_identity.py"
        item = github(f"contents/{path}?ref={ref}")
        require(
            item and item["type"] == "file" and item["path"] == path and item["size"] > 0,
            "指定提交或标签不存在或没有可验证的构建清单",
        )
        return
    item = github("releases/tags/" + ref)
    if item is None or item["draft"] or item["prerelease"] or item["tag_name"] != ref:
        raise ValueError("没有这个正式 GitHub Release。" + INSTALL_PATHS)
    names = protocol.release_assets(ref) | {"SHA256SUMS", "SHA256SUMS.sigstore.json"}
    uploaded = {
        row["name"]
        for row in item["assets"]
        if row["state"] == "uploaded" and 0 < row["size"] < protocol.MAX_BYTES
    }
    require(
        names <= uploaded and len(item["assets"]) == len(uploaded),
        "正式制品缺失或大小不合法。" + INSTALL_PATHS,
    )


def local_file(folder, name, path):
    require(protocol.ASSET.fullmatch(name), "invalid local asset name")
    fd = os.open(folder / name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    with os.fdopen(fd, "rb") as stream:
        info = os.fstat(fd)
        require(
            stat.S_ISREG(info.st_mode) and info.st_size < protocol.MAX_BYTES, "invalid local asset"
        )
        with path.open("xb") as out:
            shutil.copyfileobj(stream, out, length=1024**2)


def offline_version(directory):
    require(
        directory.is_absolute() and directory.resolve() == directory, "正式包必须使用无链接绝对目录"
    )
    for component in [*reversed(directory.parents), directory]:
        host.trusted(component)
    names = {p.name for p in directory.iterdir()}
    versions = [
        n.removeprefix("fertile-").removesuffix("-linux-amd64.tar.zst")
        for n in names
        if n.startswith("fertile-") and n.endswith("-linux-amd64.tar.zst")
    ]
    require(len(versions) == 1 and VERSION.fullmatch(versions[0]), "需要一个精确版本的正式签名包")
    version = versions[0]
    require(
        names == protocol.release_assets(version) | {"SHA256SUMS", "SHA256SUMS.sigstore.json"},
        "正式离线包缺件或夹带额外文件",
    )
    for name in names:
        protocol.protected_file(directory / name)
    return version


def transfer(args, folder, *, controller_only=False):
    package = args.package_dir

    def acquire(asset, checksum=None):
        if args.candidate_dir or package:
            local_file(args.candidate_dir or package, asset, folder / asset)
        else:
            base = f"https://github.com/{protocol.REPOSITORY}/releases/download/{args.version}"
            protocol.fetch(f"{base}/{asset}", folder / asset, checksum)
        if checksum is not None:
            require(digest(folder / asset) == checksum, f"下载摘要错误 {asset}")

    acquire("SHA256SUMS")
    acquire("SHA256SUMS.sig" if args.candidate_dir else "SHA256SUMS.sigstore.json")
    sums = protocol.authenticate(folder, args.version, args.trust_key, offline=bool(package))
    require(set(sums) == protocol.release_assets(args.version), "签名索引遗漏制品或含未知制品")
    for name in ("manifest.json", "install.sh"):
        acquire(name, sums[name])
    if controller_only:
        metadata = json.loads((folder / "manifest.json").read_bytes())
        identity = metadata["release"]
        require(
            "v" + identity["fertile_version"] == args.version
            and COMMIT.fullmatch(identity["fertile"])
            and identity["fertile"] == identity["fertile_commit"]
            and metadata["asset"] == protocol.archive_name(args.version)
            and metadata["sha256"] == sums[metadata["asset"]],
            "签名源码与目标版本不匹配",
        )
        return metadata
    for name in (
        "RELEASE-NOTES.md",
        "nautilus-source.tar.zst",
        protocol.archive_name(args.version),
    ):
        acquire(name, sums[name])
    metadata = protocol.verify_release(folder, sums, args.version, args.commit)
    require(
        metadata["compressed_size"] == (folder / metadata["asset"]).stat().st_size,
        "制品长度与签名清单不符",
    )
    return metadata


def checked_controller(folder, metadata):
    control = host.deploy_control(folder / "install.sh", metadata["controller_sha256"])
    return handoff.verified(control.name)


def binary(folder, manifest):
    identity = manifest["release"]
    target = identity["fertile"]
    control = checked_controller(folder, manifest)
    # The receipt used by the service UID is immutable to that UID. Never
    # execute a file extracted by the service account as the system user.
    evidence = host.STATE / (identity["release_id"] + ".bundle.json")
    host.save(evidence, manifest)
    host.CONTROL_ROOT = control
    with (folder / manifest["asset"]).open("rb") as archive:
        host.helper("offline", evidence, stdin=archive)
    trx.register(identity, control)
    return target


def source(args, account):
    host.protected(host.SOURCE)
    path = host.SOURCE / "build"
    host.prepare_root(path, account)
    ref = args.commit or args.version
    host.user(
        "/bin/bash",
        host.CONTROL_ROOT / "scripts/source_install.sh",
        path,
        ref,
        "production",
        host.CONTROL_ROOT.name,
    )
    sha = host.user("cat", path / "result", capture=True)
    require(
        sha and COMMIT.fullmatch(sha) and (not args.commit or sha == args.commit),
        "source checkout mismatch",
    )
    release = trx.release(sha)
    identity = json.loads(host.user("cat", release / "manifest.json", capture=True))
    require(
        identity["format"] == 2
        and identity["fertile"] == sha
        and (not args.version or "v" + identity["fertile_version"] == args.version),
        "unverified source build",
    )
    acceptance = json.loads(
        host.user("cat", release / "runtime/source-acceptance.json", capture=True)
    )
    require(
        acceptance["fertile"] == sha
        and acceptance["finance"] == identity["finance_commit"]
        and acceptance["modes"]["release"]["manifest_sha256"]
        == identity["nautilus"]["manifest_sha256"]
        and acceptance["modes"]["ci-pr"]["sha256"] != identity["nautilus"]["sha256"]
        and acceptance["exact_match"] is True
        and acceptance["golden_match"] is True
        and acceptance["modes"]["release"]["sha256"] == identity["nautilus"]["sha256"],
        "source acceptance mismatch",
    )
    return trx.register(identity, host.CONTROL_ROOT)


def identifier(args):
    if args.version is not None:
        require(VERSION.fullmatch(args.version), "使用 vX.Y.Z 格式的正式标签")
    if args.commit is not None:
        require(COMMIT.fullmatch(args.commit), "提交必须是完整 40 位小写 SHA")
    if args.action == "rollback":
        return trx.rollback_target(args.version, args.commit)
    if args.package_dir:
        require(
            not (args.from_source or args.candidate_dir or args.trust_key or args.commit),
            "--package-dir 不能混用源码、提交或候选演练",
        )
        version = offline_version(args.package_dir)
        require(not args.version or args.version == version, "离线包版本与指定版本不符")
        require(version != "v1.0.0", "历史版本无正式签名包")
        args.version = version
    elif args.candidate_dir or args.trust_key:
        require(
            args.candidate_dir
            and args.trust_key
            and args.commit
            and args.version
            and not args.from_source
            and args.candidate_dir.resolve() == args.candidate_dir
            and not args.trust_key.resolve().is_relative_to(args.candidate_dir),
            "演练需要 --version --commit --candidate-dir 绝对目录及独立 --trust-key",
        )
    elif args.from_source:
        if (
            not args.commit
            and not args.version
            and (args.action == "upgrade" or getattr(args, "role", None) == "production")
        ):
            args.version = latest()
            require(args.version, "尚无稳定 Release 对应的源码。" + INSTALL_PATHS)
        require(bool(args.commit) != bool(args.version), "源码安装须指定一个 tag 或精确提交")
    else:
        require(not args.commit, "正式二进制按签名 tag 安装，候选请显式指定演练目录")
        if not args.version and (not args.dry_run or args.action == "upgrade"):
            args.version = latest()
            require(args.version, "尚无正式签名的 GitHub Release。" + INSTALL_PATHS)
        require(args.version != "v1.0.0", "已有实例请使用迁移流程。" + INSTALL_PATHS)
    return args.commit or args.version or "仅检查本机，未查询或验证线上制品"


def report(sha, *, include_access=False):
    print(f"Fertile production {trx.read(sha)['version']} {sha}")
    port = host.ports(host.public_config())[0]
    print(f"systemd fertile.target active   http://127.0.0.1:{port}/")
    if include_access:
        access.verify_loopback_only((port, 8091))
        pub = access.public_status(port=port, probe_public=True)
        for line in access.format_status_lines(pub, local_healthy=True, loopback_only=True):
            print(line)
    print(
        host.say(
            "使用 sudo fertile status 查看服务，sudo fertile logs web 查看日志",
            "Use sudo fertile status to check services, and sudo fertile logs web to view logs",
        )
    )


def diagnostics(args):
    active = trx.current()
    if args.action == "upgrade-status":
        import admin_upgrade

        result = admin_upgrade.status()
        result["controller_handoff"] = handoff.read_record() if handoff.journal().exists() else None
        print(json.dumps(result, ensure_ascii=False, sort_keys=True))
        return
    if args.action == "check-update":
        version = latest()
        if version:
            check_remote(args, version, binary_only=True)
        installed = trx.read(active)["version"] if active else "未安装"
        print(f"installed={installed} latest={version or 'none'} automatic_upgrade=false")
        return
    require(active, "尚未安装")
    if args.action == "version":
        value = trx.read(active)
        print("Fertile", value["version"], active, value["manifest"].get("build_mode", "legacy"))
    elif args.action == "logs":
        subprocess.run(
            ["journalctl", "--no-pager", "-n", "200", "-u", f"fertile-{args.service}.service"],
            check=True,
            env=host.SAFE,
        )
    elif args.action == "status":
        raw = host.user(
            "/bin/bash",
            trx.release(active) / "fertile/scripts/systemd-service.sh",
            "status",
            *(["--json"] if args.json else []),
            capture=True,
        )
        port = host.ports(host.public_config())[0]
        loopback_ok = access.is_loopback_only((port, 8091))
        pub = access.public_status(port=port, probe_public=True)
        if args.json:
            data = json.loads(raw)
            web_item = data.get("services", {}).get("web", {})
            local_ok = (
                data.get("systemd") == "active"
                and web_item.get("state") == "RUNNING"
                and web_item.get("ready") == 200
            )
            data["local_access"] = {
                "web_url": f"http://127.0.0.1:{port}/",
                "host_setup_url": (
                    "http://127.0.0.1:8091/"
                    if os.path.lexists(host.ROOT / "secrets/host-setup.enabled")
                    else None
                ),
                "web_live": web_item.get("live"),
                "web_ready": web_item.get("ready"),
                "healthy": local_ok,
                "loopback_only": loopback_ok,
            }
            data["public_access"] = pub
            print(json.dumps(data, ensure_ascii=False))
        else:
            if raw:
                print(raw)
            local_ok = any(
                row.startswith("web ") and " RUNNING " in row and "ready=200" in row
                for row in raw.splitlines()
            )
            for line in access.format_status_lines(
                pub, local_healthy=local_ok, loopback_only=loopback_ok
            ):
                print(line)
    elif args.action == "doctor":
        require(
            not trx.PENDING.exists() and not handoff.journal().exists(),
            "上次切换尚未完成，请先 recover",
        )
        trx.verify(active)
        trx.owned(active)
        trx.check_running(active)
        trx.validate_schema(active, trx.ledger())
        report(active, include_access=True)


def setup_pid(unit):
    return subprocess.check_output(
        ["/usr/bin/systemctl", "show", "--value", "-p", "MainPID", unit],
        env=host.SAFE,
        text=True,
        timeout=10,
    ).strip()


def setup_console(args):
    active = trx.current()
    require(active, "尚未安装")
    trx.owned(active)
    unit = "fertile-host-setup.service"
    action = (
        "disable"
        if getattr(args, "disable", False)
        else "rotate"
        if getattr(args, "rotate", False)
        else "initialize"
    )
    helper = trx.release(active) / "fertile/scripts/host_setup.py"
    trx.verify(active)
    require(helper.is_file(), "当前版本不包含主机配置页")
    if action != "disable":
        production = getattr(args, "role", None) == "production" and action == "initialize"
        require(
            production or sys.stdout.isatty(), "请在受信终端中执行 sudo fertile setup，勿重定向输出"
        )
        host.install_dependencies(host.setup_packages(args.with_gateway))
        if production:
            # Provider installers run as supervised unprivileged jobs. A provider
            # outage must not keep an administrator out of the local console.
            action = "production"
        elif args.with_gateway:
            require(
                not os.path.lexists(host.ROOT / "run/ibgateway/process.json"),
                "请先停止受管只读网关",
            )
            host.user("/bin/bash", helper.with_name("install-ibgateway.sh"), timeout=2700)
    first_production = action == "production" and not os.path.lexists(
        host.ROOT / "secrets/production.enabled"
    )
    if action not in ("initialize", "production") or first_production:
        trx.systemctl("stop", unit)
    if action in ("initialize", "production") and setup_pid(unit) == "0":
        host.free_ports([8091])
    refresh = action == "rotate" or not os.path.lexists(host.ROOT / "secrets/web.env")
    host.user(*host.SYSTEM_PYTHON, helper, action, timeout=30)
    if action == "disable":
        print("主机配置页已停用。凭据和 Web 管理员权限保留。请核对未结订单及持仓。")
        return
    if action == "production" and not sys.stdout.isatty():
        print(
            host.say(
                "密钥不会写入安装日志。首次登录请使用 macOS 终端或 Windows Terminal 通过 SSH 连接"
                "（避免云主机网页控制台无法复制或中文乱码，切勿截图、在线 OCR 或写入日志），"
                "执行 sudo fertile setup --rotate 生成并保存生产机管理密钥"
                "（轮换会重启 Web、使旧会话失效并清除信号自启选择）。",
                "Admin key is never written to install logs. Connect over SSH from macOS Terminal "
                "or Windows Terminal (avoid cloud web consoles, screenshots, online OCR and logs) "
                "and run sudo fertile setup --rotate to generate and save the production admin key "
                "(rotation restarts Web, invalidates old sessions and clears signal auto-start).",
            )
        )
    if refresh or first_production:
        trx.systemctl("restart", "fertile-web.service")
    trx.systemctl("start", unit)
    # The unprivileged process publishes its own PID only after binding the listener.
    deadline = time.monotonic() + 45
    while time.monotonic() < deadline:
        pid = setup_pid(unit)
        if (
            pid.isdigit()
            and int(pid) > 1
            and host.user(*host.SYSTEM_PYTHON, helper, "ready", capture=True, timeout=10) == pid
        ):
            print("主机配置  http://127.0.0.1:8091/   仅本机或 SSH 转发访问")
            if action == "production":
                print(
                    host.say(
                        "production 管理页已就绪。启用 HTTPS 后先通过「首页 → 管理 → 生产机管理密钥」登录，"
                        "再前往「数据链路与运维 → 接口设置 → 管理生产机 → 连接与凭据」配置账户、许可及历史存储"
                        "（勿混淆生产机管理密钥与第三方凭据）。",
                        'production console ready. Once HTTPS is enabled, sign in via "Home -> '
                        'Manage -> Production Admin Key", then open "Data & Ops -> Integration '
                        'Settings -> Manage Production Host -> Connections & Credentials" to '
                        "configure accounts, licenses and storage.",
                    )
                )
            return
        time.sleep(0.5)
    raise RuntimeError(
        "主机配置页未就绪，暂勿输入密钥。检查 fertile-host-setup.service 和 8091 端口"
    )


def service(action):
    active = trx.current()
    require(active, "尚未安装")
    trx.owned(active)
    host.helper("safety")
    if action != "stop":
        trx.verify(active)
    if action in ("stop", "restart"):
        trx.systemctl("stop", "fertile-web.service", "fertile-finance-api.service")
        try:
            host.helper("drain", timeout=110)
        except Exception:
            trx.systemctl("start", "fertile-finance-api.service", "fertile-web.service")
            raise
        trx.systemctl("stop", "fertile.target")
    if action != "stop":
        trx.systemctl("start", "fertile.target")
        trx.ready(active)
        report(active, include_access=True)


def preflight(args, selected):
    distro, version = host.check_os(platform.freedesktop_os_release(), platform.machine())
    print(f"{args.action} {selected} {distro} {version} x86_64 @ {host.ROOT}", flush=True)
    from_source = getattr(args, "from_source", False)
    host.resources(host.ROOT, from_source)
    if from_source:
        host.resources(host.SOURCE, True)
    values = host.ports(host.public_config())
    if getattr(args, "setup", False):
        require(8091 not in values, "8091 留给主机配置页")
        values.append(8091)
    if not trx.current() and not trx.PENDING.exists():
        host.free_ports(values, reuse=False)
    missing = host.packages(from_source)
    if getattr(args, "setup", False):
        require(
            args.dry_run or getattr(args, "role", None) == "production" or sys.stdout.isatty(),
            "请在受信终端启用 --setup，勿重定向输出",
        )
        missing.extend(host.setup_packages(args.with_gateway))
    print(f"端口 {values}，待安装依赖 {', '.join(missing) or '无'}")
    entry = getattr(args, "entry", None)
    if not args.dry_run and entry and entry[1]:
        ufw_info = access.inspect_ufw()
        if ufw_info.state == "blocked":
            print(
                host.say(
                    f"防火墙预检提醒：{ufw_info.zh}。本机服务将照常完成安装；放行端口后可用 "
                    f"{access.retry_command(entry)} 原地启用 HTTPS。",
                    f"Firewall preflight notice: {ufw_info.en}. Local services will still "
                    f"install normally; after allowing TCP 80/443, run {access.retry_command(entry)}.",
                ),
                flush=True,
            )
    if getattr(args, "package_dir", None):
        print("正式离线包，使用本机预置的 cosign 和独立 Sigstore 信任根")
        require(not missing, "离线安装前请通过可信系统源预装所列依赖")
    elif args.action != "rollback" and not args.candidate_dir:
        print(
            "需要 GitHub HTTPS"
            + ("、Rust、PyPI、npm 与 PostgreSQL 下载源" if from_source else " 和 Sigstore")
        )
        if from_source and args.version:
            check_remote(args, selected, binary_only=True)
        if not from_source:
            if args.version:
                # Fail before changing host packages. This check never
                # substitutes for authenticating the transfer itself.
                check_remote(args, selected)
            else:
                print(INSTALL_PATHS)
    if args.dry_run:
        if args.action in ("upgrade", "rollback"):
            active = trx.current()
            require(active, "没有可升级的实例")
            host.helper("safety")
            trx.verify(active)
            trx.owned(active)
            trx.check_running(active)
            if args.action == "rollback":
                trx.verify(selected)
                migration = trx.check_upgrade(active, selected, rollback=True)
                print(
                    f"回退 {active} -> {selected}，来源为本机登记版本，完整性及兼容检查已通过。"
                    f"整栈停机，采集暂停，隔离数据库回退={bool(migration)}。"
                    "执行前重新检查未结交易、排空、备份和写入历史。"
                )
            else:
                trx.validate_schema(active, trx.ledger())
            size = int(host.helper("snapshot-size", capture=True))
            host.resources(host.ROOT, from_source, extra=size * 2)
        if args.action != "rollback":
            preview_delivery(args, selected)
    if not args.dry_run:
        require(Path("/run/systemd/system").is_dir(), "需要以 systemd 启动的独立 Linux 主机")
    return missing


def preview_delivery(args, selected):
    identity = None
    if args.from_source:
        check_remote(args, selected)
        print("来源为远端源码，提交、子模块、非特权构建和双模式回放待验证")
        if args.commit:
            source_controller(args.commit, dry_run=True)
            print("源码指定 SHA，待核对预置信任控制器与远端源码的一致性")
    offline = args.candidate_dir or args.package_dir
    if offline or (args.action == "upgrade" and args.version):
        with tempfile.TemporaryDirectory() as tmp:
            folder = Path(tmp)
            metadata = transfer(args, folder, controller_only=not offline)
            identity = metadata["release"]
            control = folder / "controller"
            protocol.write_control(folder / "install.sh", control)
            require(
                protocol.controller_id(control) == metadata["controller_sha256"], "控制器摘要不符"
            )
            handoff.compatibility(control)
            print(
                "来源",
                "隔离演练" if args.candidate_dir else "正式离线包" if offline else "在线稳定版",
                "签名、清单和控制器校验完成，目标",
                identity["fertile"],
            )
            print("全部制品摘要已验证" if offline else "应用制品下载、摘要与解包待验证")
    elif not args.from_source:
        print("在线签名和制品摘要待验证")
    if args.action == "upgrade":
        import admin_upgrade

        plan = admin_upgrade.preview(identity, maintenance=args.maintenance, hot=args.hot)
        print(json.dumps(plan, ensure_ascii=False, sort_keys=True))
        print("排空、迁移和备份在执行时重验。回退须保持数据结构兼容，存在新写入时先隔离对账。")


def source_controller(commit, *, dry_run=False):
    """An explicit SHA selects build inputs. Only a separate pin can change root's code."""
    require(COMMIT.fullmatch(commit), "完整源码提交无效")
    pin = SOURCE_PINS / (commit + ".sha256")
    if not os.path.lexists(pin):
        # The unprivileged checkout must still match the trusted bootstrap.
        return host.CONTROL_ROOT
    protocol.protected_file(pin)
    require(pin.stat().st_size <= 65, "控制器审批摘要过长")
    expected = pin.read_text(encoding="ascii").strip()
    require(DIGEST.fullmatch(expected), "控制器审批摘要无效")
    if os.path.lexists(host.LIB / "controllers" / expected):
        return handoff.verified(expected)
    # Materialize only the fixed controller inventory, never a checkout or
    # executable supplied by the service UID. Verify the whole set first.
    with tempfile.TemporaryDirectory(dir=None if dry_run else host.LIB) as tmp:
        folder = Path(tmp)
        for name in protocol.CONTROL:
            item = github(f"contents/{name}?ref={commit}") or {}
            require(
                item.get("type") == "file"
                and item.get("path") == name
                and item.get("encoding") == "base64"
                and 0 < item["size"] < 1024**2,
                f"指定提交缺少受信控制器文件 {name}",
            )
            data = base64.b64decode("".join(item["content"].splitlines()), validate=True)
            require(len(data) == item["size"], "源码控制器传输长度不符")
            path = folder / name
            path.parent.mkdir(parents=True, exist_ok=True)
            with path.open("xb") as output:
                output.write(data)
        require(protocol.controller_id(folder) == expected, "远端控制器与独立审批摘要不符")
        handoff.compatibility(folder)
        if dry_run:
            return None
        return handoff.verified(host.deploy_control(folder, expected).name)


def signed_source(args, folder):
    metadata = transfer(args, folder, controller_only=True)
    sha = metadata["release"]["fertile"]
    ref = github("git/ref/tags/" + args.version) or {}
    require(
        ref and ref["object"]["type"] == "tag" and COMMIT.fullmatch(ref["object"]["sha"]),
        "正式源码需要附注标签",
    )
    tag = github("git/tags/" + ref["object"]["sha"])
    require(
        tag
        and tag["tag"] == args.version
        and tag["object"]["type"] == "commit"
        and tag["object"]["sha"] == sha,
        "远端标签与签名清单提交不匹配",
    )
    args.commit = sha
    return checked_controller(folder, metadata)


@contextmanager
def operation(args):
    require(os.geteuid() == 0, "需要系统权限，请使用 sudo ./install.sh 或 sudo fertile")
    host.protected(host.STATE)
    with host.lock(host.STATE / "operation.lock") as operation_fd, ExitStack() as staged:
        binary_inputs = ()
        if ROOT_RECORD.exists():
            check_role(json.loads(ROOT_RECORD.read_bytes()), "production", host.ROOT)
            if args.action == "install":
                args.reinstall = True
        if handoff.journal().exists():
            require(args.action in ("upgrade", "recover"), "请先执行 sudo fertile recover")
            with host.lock(host.ROOT / "run/control.lock", service=True) as service_fd:
                handoff.launch(
                    (operation_fd, service_fd), "recover" if args.action == "recover" else "retry"
                )
        if not trx.PENDING.exists():
            # An interrupted switch may have changed current already. Do not
            # resolve the rollback history or contact the network until any
            # pending transaction has been recovered under the global lock.
            if args.action in ("install", "upgrade", "rollback"):
                host.install_dependencies(preflight(args, identifier(args)))
            if args.action in ("install", "upgrade") and not args.from_source:
                # Authenticate before creating a runtime account, configuration
                # or release directories. The protected staging directory spans installation.
                folder = Path(staged.enter_context(tempfile.TemporaryDirectory(dir=host.LIB)))
                binary_inputs = folder, transfer(args, folder)
        bootstrap = host.deploy_control(host.CONTROL_ROOT)
        host.CONTROL_ROOT = bootstrap
        if not trx.PENDING.exists() and getattr(args, "from_source", False):
            if args.version:
                folder = Path(staged.enter_context(tempfile.TemporaryDirectory(dir=host.LIB)))
                host.CONTROL_ROOT = signed_source(args, folder)
            else:
                control = source_controller(args.commit)
                if control is None:
                    raise ValueError("源码控制器尚未部署")
                host.CONTROL_ROOT = control
        account = host.account()
        if args.action == "install":
            host.prepare_root(host.ROOT, account)
            if not trx.PENDING.exists():
                if getattr(args, "role", None) == "production":
                    host.helper("init", "production")
                else:
                    host.helper("init")
            if not ROOT_RECORD.exists():
                host.save(ROOT_RECORD, {"root": str(host.ROOT), "role": "production"})
        with host.lock(host.ROOT / "run/control.lock", service=True) as service_fd:
            if args.action == "upgrade" and not trx.PENDING.exists():
                require(trx.current(), "没有可升级的实例")
                target = source(args, account) if args.from_source else binary(*binary_inputs)
                require(
                    trx.read(target)["controller"] == host.CONTROL_ROOT.name, "已登记目标控制器不符"
                )
                staged.close()
                handoff.prepare(target, bootstrap, args.hot, args.maintenance)
                handoff.launch((operation_fd, service_fd), "upgrade")
                raise RuntimeError("控制器未完成交接")
            yield account, binary_inputs


def check_role(record, role, root):
    require(record["root"] == str(root), "本机已有其他安装根，禁止覆盖")
    require(record.get("role", "production") == role, "本机已安装另一角色，禁止覆盖")


def main():
    os.umask(0o022)
    args = parser().parse_args()
    if args.action == "drive-migrate":
        import drive_migration

        mode_selected = (
            "dry-run"
            if args.dry_run
            else "execute"
            if args.execute
            else "recover"
            if args.recover
            else "rollback-check"
            if args.rollback_check
            else "rollback"
            if args.rollback
            else ""
        )
        if not mode_selected:
            raise ValueError(
                "请显式指定 --dry-run、--execute、--recover、--rollback-check 或 --rollback"
            )
        rclone_cfg = args.rclone_config
        rec_root = (
            Path(json.loads(ROOT_RECORD.read_bytes())["root"]) if ROOT_RECORD.exists() else None
        )
        if rclone_cfg is None and args.local_remote is None and rec_root is not None:
            candidate = rec_root / "secrets/setup-rclone.conf"
            if candidate.is_file():
                rclone_cfg = candidate
        state_dir = args.state_dir or ((rec_root / "secrets") if rec_root is not None else None)
        is_readonly = mode_selected in ("dry-run", "rollback-check")
        backend = drive_migration.RcloneBackend(
            rclone_config=rclone_cfg,
            remote_name=args.remote_name,
            local_root=args.local_remote,
            readonly=is_readonly,
        )
        try:
            if mode_selected == "dry-run":
                plan = drive_migration.dry_run_upgrade(backend, maintenance=args.maintenance)
                print(json.dumps(plan, ensure_ascii=False, sort_keys=True))
                return
            if state_dir is None:
                raise ValueError(
                    "执行 --execute / --recover / --rollback-check / --rollback 时需提供 --state-dir 或已安装生产机"
                )
            local_state = (
                drive_migration.inspect_local_host_config_state(
                    rec_root, state_dir=Path(state_dir), backend=backend
                )
                if rec_root is not None
                else {}
            )
            host_id = args.host_id or str(local_state.get("host_id") or "fertile-admin")
            hooks = (
                drive_migration.build_host_config_upgrade_hooks(
                    rec_root,
                    backend,
                    state_dir=Path(state_dir),
                    host_id=host_id,
                )
                if rec_root is not None
                and mode_selected == "execute"
                and bool(local_state.get("local_config_complete"))
                and bool(local_state.get("recipient"))
                else None
            )
            orch = drive_migration.DriveUpgradeOrchestrator(
                backend=backend,
                state_dir=Path(state_dir),
                host_id=host_id,
            )
            if mode_selected == "execute":
                res = orch.run_upgrade(
                    local_state=local_state or None,
                    hooks=hooks,
                    allow_empty_init=bool(args.allow_empty_init),
                )
            elif mode_selected == "recover":
                res = orch.recover_switch_journal()
            elif mode_selected == "rollback-check":
                res = orch.evaluate_rollback()
            else:
                res = orch.execute_rollback()
            print(json.dumps(res, ensure_ascii=False, sort_keys=True))
        finally:
            backend.close()
        return
    if args.action == "install":
        if args.migrate_controller:
            require(
                args.role == "production"
                and ROOT_RECORD.exists()
                and not any(
                    (
                        args.root,
                        args.setup,
                        args.with_gateway,
                        args.version,
                        args.commit,
                        args.from_source,
                        args.package_dir,
                        args.candidate_dir,
                        args.trust_key,
                        args.local_only,
                        args.domain,
                        args.public_origin,
                    )
                ),
                "迁移只可使用 install.sh production --migrate-controller [--dry-run]",
            )
            record = json.loads(ROOT_RECORD.read_bytes())
            host.ROOT = host.safe_root(record["root"])
            check_role(record, "production", host.ROOT)
            handoff.migrate(args.dry_run)
            return
        if args.role == "production":
            args.setup = args.with_gateway = True
        if args.role == "research":
            require(not args.setup and not args.with_gateway, "研究机不安装生产管理页和网关")
        require(not args.with_gateway or args.setup, "--with-gateway 仅与 --setup 配合使用")
        # An unsupported host must get the platform diagnostic before we inspect its paths.
        host.check_os(platform.freedesktop_os_release(), platform.machine())
        registered = json.loads(ROOT_RECORD.read_bytes())["root"] if ROOT_RECORD.exists() else None
        root = args.root or registered or os.environ.get("FERTILE_ROOT") or host.ROOT
    else:
        require(ROOT_RECORD.exists(), "未注册安装，请使用受信的 install.sh")
        root = json.loads(ROOT_RECORD.read_bytes())["root"]
    host.ROOT = host.safe_root(root)
    installed = json.loads(ROOT_RECORD.read_bytes()) if ROOT_RECORD.exists() else {}
    role = (
        (args.role or "production")
        if args.action == "install"
        else installed.get("role", "production")
    )
    if installed:
        check_role(installed, role, host.ROOT)
    if args.action in ("access", "install"):
        if (
            args.action == "install"
            and args.role == "production"
            and not installed
            and not args.domain
            and not args.public_origin
            and any(
                (args.from_source, args.version, args.package_dir, args.candidate_dir, args.root)
            )
        ):
            # Explicitly scripted selections must not wait for a TTY.
            args.local_only = True
        args.entry = access.select(args, bool(installed))
    if role == "research":
        require(
            args.action not in ("access", "upgrade-status")
            and not getattr(args, "hot", False)
            and not getattr(args, "maintenance", False)
            and not getattr(args, "package_dir", None),
            "访问入口、离线正式包和分级升级仅限生产机",
        )
        import admin_research

        return admin_research.manage(args, sys.modules[__name__])
    require(role == "production", "未知安装角色")
    if args.action == "setup":
        require(
            not (
                args.drive_config
                or args.grants
                or getattr(args, "grant_policy", None)
                or getattr(args, "revoke_policy", None)
            ),
            "仅研究机导入任务授权",
        )
    if args.action in READ_ONLY:
        diagnostics(args)
        return
    if getattr(args, "dry_run", False):
        require(
            not trx.PENDING.exists() and not handoff.journal().exists(),
            "存在中断事务，先用原命令或 recover 恢复",
        )
        if args.action != "access":
            preflight(args, identifier(args))
        if getattr(args, "entry", None) is not None:
            access.preview(args.entry)
        print("DRY RUN，未安装、停服、修改配置或切换版本")
        return
    require(os.geteuid() == 0, "需要系统权限，请使用 sudo")
    host.check_os(platform.freedesktop_os_release(), platform.machine())
    with operation(args) as (account, binary_inputs):
        if trx.PENDING.exists():
            pending = json.loads(trx.PENDING.read_bytes())
            print(f"恢复未完成的切换 {pending['id']}", flush=True)
            trx.recover(pending)
            # Do not roll back twice after an interrupted rollback, or start
            # another transaction before the operator sees the recovered state.
            active = trx.current()
            report(active)
            if args.action in ("rollback", "upgrade", "install") and active != pending["target"]:
                raise RuntimeError("已经恢复上一个健康版本。确认原因和运行状态后重新执行请求")
            if getattr(args, "role", None) == "production":
                setup_console(args)
                access.apply(args.entry)
            if args.action == "access":
                raise RuntimeError("恢复已完成，请重新执行 access")
            return
        if args.action == "access":
            access.apply(args.entry)
            return
        if args.action == "setup":
            setup_console(args)
            return
        if args.action == "recover":
            print("未发现中断的安装或升级")
            return
        if args.action in ("start", "stop", "restart"):
            service(args.action)
            return
        if args.action == "rollback":
            target = trx.rollback_target(args.version, args.commit)
        else:
            target = source(args, account) if args.from_source else binary(*binary_inputs)
        if args.action == "install":
            if getattr(args, "reinstall", False):
                require(
                    trx.current() in (None, target),
                    "重装不能隐式停机升版，请使用 sudo fertile upgrade",
                )
            # Reinstallation may reuse a receipt whose controller predates
            # handoff support. Preserve the newly trusted recovery path.
            host.recovery_launcher(host.CONTROL_ROOT)
        trx.apply(target, rollback=args.action == "rollback")
        report(target)
        if getattr(args, "setup", False):
            setup_console(args)
            access.apply(args.entry)


if __name__ == "__main__":
    try:
        main()
    except access.AccessPending as error:
        # The message already states local and public status and the exact
        # in-place retry; rerunning the original install command is not needed.
        sys.exit(f"fertile: {error}")
    except (
        OSError,
        ValueError,
        KeyError,
        TypeError,
        RuntimeError,
        subprocess.SubprocessError,
    ) as error:
        sys.exit(
            f"fertile: {error}\n检查权限、签名、空间与 journalctl -u 'fertile-*'。修复后重新执行原命令。"
        )
