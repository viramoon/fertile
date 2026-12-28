"""Fertile 安装与维护。production 启用本机管理页，research 仅运行离线研究任务。"""

import argparse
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
import release_control as protocol
from release_identity import COMMIT, digest, require

ROOT_RECORD = host.STATE / "installation.json"
VERSION = protocol.VERSION
READ_ONLY = ("check-update", "version", "status", "logs", "doctor")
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
            sub.add_argument("--root", type=Path, help="默认 /var/lib/fertile")
            sub.add_argument(
                "--setup", action="store_true", help="仅主生产机。安装成功后初始化本机 Web 配置"
            )
            sub.add_argument(
                "--with-gateway",
                action="store_true",
                help="配合 --setup 安装只读 IB Gateway，暂不登录",
            )
        sub.add_argument("--dry-run", action="store_true", help="只检查环境和目标")
        sub.add_argument("--version", help="GitHub Release 标签 vX.Y.Z")
        sub.add_argument("--commit", help="完整 40 位候选或回滚提交")
        if name != "rollback":
            sub.add_argument(
                "--from-source", action="store_true", help="递归拉取指定 tag 或候选提交并构建"
            )
            sub.add_argument(
                "--candidate-dir", type=Path, help="本地演练，必须配合 --trust-key 和 --commit"
            )
            sub.add_argument("--trust-key", type=Path, help="独立配置的候选签名公钥")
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


def check_remote(args, ref):
    """An online dry run verifies availability, never grants permission to install."""
    if args.from_source:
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
    names = {
        protocol.archive_name(ref),
        "SHA256SUMS",
        "SHA256SUMS.sigstore.json",
        "manifest.json",
        "install.sh",
        "RELEASE-NOTES.md",
        "nautilus-source.tar.zst",
    }
    uploaded = {
        row["name"]
        for row in item["assets"]
        if row["state"] == "uploaded" and 0 < row["size"] < protocol.MAX_BYTES
    }
    require(names <= uploaded, "正式制品缺失或大小不合法。" + INSTALL_PATHS)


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


def transfer(args, folder):
    def acquire(asset, checksum=None):
        if args.candidate_dir:
            local_file(args.candidate_dir, asset, folder / asset)
        else:
            base = f"https://github.com/{protocol.REPOSITORY}/releases/download/{args.version}"
            protocol.fetch(f"{base}/{asset}", folder / asset, checksum)
        if checksum is not None:
            require(digest(folder / asset) == checksum, f"下载摘要错误 {asset}")

    acquire("SHA256SUMS")
    acquire("SHA256SUMS.sig" if args.candidate_dir else "SHA256SUMS.sigstore.json")
    sums = protocol.authenticate(folder, args.version, args.trust_key)
    for name in ("manifest.json", "install.sh", protocol.archive_name(args.version)):
        acquire(name, sums[name])
    return protocol.verify_release(folder, sums, args.version, args.commit)


def binary(folder, manifest):
    identity = manifest["release"]
    target = identity["fertile"]
    control = host.deploy_control(folder / "install.sh", manifest["controller_sha256"])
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
    ref = args.version or args.commit
    host.user("/bin/bash", host.CONTROL_ROOT / "scripts/source_install.sh", path, ref)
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
        and acceptance["exact_match"] is True
        and acceptance["golden_match"] is True
        and acceptance["modes"]["release"]["sha256"] == identity["nautilus"]["sha256"],
        "source acceptance mismatch",
    )
    return trx.register(identity, host.CONTROL_ROOT)


def identifier(args):
    if args.version:
        require(VERSION.fullmatch(args.version), "使用 vX.Y.Z 格式的正式标签")
    if args.commit:
        require(COMMIT.fullmatch(args.commit), "提交必须是完整 40 位小写 SHA")
    if args.action == "rollback":
        return trx.rollback_target(args.version, args.commit)
    if args.candidate_dir or args.trust_key:
        require(
            args.candidate_dir
            and args.trust_key
            and args.commit
            and args.version
            and not args.from_source
            and args.candidate_dir.resolve() == args.candidate_dir,
            "演练需要 --version --commit --candidate-dir 绝对目录及独立 --trust-key",
        )
    elif args.from_source:
        require(bool(args.commit) != bool(args.version), "源码安装须指定一个 tag 或精确提交")
    else:
        require(not args.commit, "正式二进制按签名 tag 安装，候选请显式指定演练目录")
        if not args.version and (not args.dry_run or args.action == "upgrade"):
            args.version = latest()
            require(args.version, "尚无正式签名的 GitHub Release。" + INSTALL_PATHS)
        require(args.version != "v1.0.0", "已有实例请使用迁移流程。" + INSTALL_PATHS)
    return args.commit or args.version or "仅检查本机，未查询或验证线上制品"


def report(sha):
    print(f"Fertile production {trx.read(sha)['version']} {sha}")
    print(
        f"systemd fertile.target active   http://127.0.0.1:{host.ports(host.public_config())[0]}/"
    )
    print("使用 sudo fertile status 查看服务，sudo fertile logs web 查看日志")


def diagnostics(args):
    active = trx.current()
    if args.action == "check-update":
        version = latest()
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
        host.user(
            "/bin/bash",
            trx.release(active) / "fertile/scripts/systemd-service.sh",
            "status",
            *(["--json"] if args.json else []),
        )
    elif args.action == "doctor":
        require(not trx.PENDING.exists(), "上次切换尚未完成，请重新执行原命令")
        trx.verify(active)
        trx.owned(active)
        trx.check_running(active)
        trx.validate_schema(active, trx.ledger())
        report(active)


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
        print("密钥不会写入安装日志。首次登录可在受信终端执行 sudo fertile setup --rotate。")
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
                    "production 管理页已就绪。配置账户、许可及历史存储后自动采集。进度见管理后台的接口设置。"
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
        report(active)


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
        host.free_ports(values)
    missing = host.packages(from_source)
    if getattr(args, "setup", False):
        require(
            args.dry_run or getattr(args, "role", None) == "production" or sys.stdout.isatty(),
            "请在受信终端启用 --setup，勿重定向输出",
        )
        missing.extend(host.setup_packages(args.with_gateway))
    print(f"端口 {values}，待安装依赖 {', '.join(missing) or '无'}")
    if args.action != "rollback" and not args.candidate_dir:
        print(
            "需要 GitHub HTTPS"
            + ("、Rust、PyPI、npm 与 PostgreSQL 下载源" if from_source else " 和 Sigstore")
        )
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
                trx.check_upgrade(active, selected, rollback=True)
            else:
                trx.validate_schema(active, trx.ledger())
            size = int(host.helper("snapshot-size", capture=True))
            host.resources(host.ROOT, from_source, extra=size * 2)
        if getattr(args, "candidate_dir", None):
            with tempfile.TemporaryDirectory() as tmp:
                transfer(args, Path(tmp))
        elif from_source:
            check_remote(args, selected)
    if not args.dry_run:
        require(Path("/run/systemd/system").is_dir(), "需要以 systemd 启动的独立 Linux 主机")
    return missing


@contextmanager
def operation(args):
    require(os.geteuid() == 0, "需要系统权限，请使用 sudo ./install.sh 或 sudo fertile")
    host.protected(host.STATE)
    with host.lock(host.STATE / "operation.lock"), ExitStack() as staged:
        binary_inputs = ()
        if ROOT_RECORD.exists():
            check_role(json.loads(ROOT_RECORD.read_bytes()), "production", host.ROOT)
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
        host.CONTROL_ROOT = host.deploy_control(host.CONTROL_ROOT)
        account = host.account()
        if args.action == "install":
            host.prepare_root(host.ROOT, account)
            if not trx.PENDING.exists():
                host.helper("init")
            if not ROOT_RECORD.exists():
                host.save(ROOT_RECORD, {"root": str(host.ROOT), "role": "production"})
        with host.lock(host.ROOT / "run/control.lock", service=True):
            yield account, binary_inputs


def check_role(record, role, root):
    require(record["root"] == str(root), "本机已有其他安装根，禁止覆盖")
    require(record.get("role", "production") == role, "本机已安装另一角色，禁止覆盖")


def main():
    os.umask(0o022)
    args = parser().parse_args()
    if args.action == "install":
        if args.role == "production":
            args.setup = args.with_gateway = True
        if args.role == "research":
            require(not args.setup and not args.with_gateway, "研究机不安装生产管理页和网关")
        require(not args.with_gateway or args.setup, "--with-gateway 仅与 --setup 配合使用")
        # An unsupported host must get the platform diagnostic before we inspect its paths.
        host.check_os(platform.freedesktop_os_release(), platform.machine())
        root = args.root or os.environ.get("FERTILE_ROOT") or host.ROOT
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
        args.entry = access.select(args, bool(installed))
    if role == "research":
        require(args.action != "access", "入口仅限生产机")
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
        require(not trx.PENDING.exists(), "存在中断事务，先用原命令或 recover 恢复")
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
        trx.apply(target, rollback=args.action == "rollback")
        report(target)
        if getattr(args, "setup", False):
            setup_console(args)
            access.apply(args.entry)


if __name__ == "__main__":
    try:
        main()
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
