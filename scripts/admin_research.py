"""Host administration for a single offline research service. No trading or DB units."""

import json
import os
from pathlib import Path
import platform
import re
import stat
import subprocess
import sys
import tempfile
import uuid

import admin_host as host
import admin_transaction as trx
from release_identity import COMMIT, DIGEST, require

UNIT = "fertile-research.service"
UNIT_FILE = Path("/etc/systemd/system") / UNIT
MARK = "# managed by fertile research installer v1"


def service_text(root):
    return f"""{MARK}
[Unit]
Description=Fertile offline research worker
Wants=network-online.target
After=network-online.target
[Service]
User={host.USER}
Group={host.USER}
WorkingDirectory={root}/worker
Environment=FERTILE_ROOT={root}
Environment=HOME={root}/worker
UMask=0077
ExecStart={root}/current/runtime/venv/bin/python -I -B {root}/current/scripts/node_worker.py run
Restart=on-failure
RestartSec=60
TimeoutStopSec=120
KillMode=mixed
NoNewPrivileges=yes
PrivateTmp=yes
ProtectSystem=strict
ReadWritePaths={root}/worker
[Install]
WantedBy=multi-user.target
"""


def managed():
    if not os.path.lexists(UNIT_FILE):
        return False
    info = UNIT_FILE.lstat()
    require(
        stat.S_ISREG(info.st_mode)
        and info.st_uid == 0
        and not info.st_mode & 0o022
        and UNIT_FILE.read_text().startswith(MARK + "\n"),
        "已有其他来源的研究服务，先核实原服务和任务状态",
    )
    return True


def active(check="is-active"):
    return (
        subprocess.run(
            ["/usr/bin/systemctl", check, "--quiet", UNIT], env=host.SAFE, timeout=15
        ).returncode
        == 0
    )


def runtime(*args, controller=None, **kwargs):
    path = (controller or host.CONTROL_ROOT) / "scripts/node_runtime.py"
    return host.user(*host.SYSTEM_PYTHON, path, *args, **kwargs)


def node(sha, *args, **kwargs):
    release = trx.release(sha)
    return host.user(
        release / "runtime/venv/bin/python",
        "-I",
        "-B",
        release / "scripts/node_worker.py",
        *args,
        **kwargs,
    )


def verify(sha):
    value = runtime("seal", sha, controller=trx.controller(sha), capture=True)
    require(value == trx.read(sha)["runtime"], "研究节点运行文件已变化")


def register(identity, controller):
    sha = identity["fertile"]
    seal = runtime("seal", sha, controller=controller, capture=True)
    return trx.register(identity, controller, runtime_seal=seal)


def install_bundle(folder, manifest):
    identity = manifest["release"]
    sha = identity["fertile"]
    if trx.receipt(sha).exists():
        verify(sha)
        require(trx.read(sha)["manifest"] == identity, "同一提交对应多份制品")
        return sha
    control = host.deploy_control(folder / "install.sh", manifest["controller_sha256"])
    require((control / "scripts/node_runtime.py").is_file(), "此版本不含独立研究运行时")
    evidence = host.STATE / (identity["release_id"] + ".bundle.json")
    host.save(evidence, manifest)
    with (folder / manifest["asset"]).open("rb") as stream:
        runtime("offline", evidence, controller=control, stdin=stream)
    return register(identity, control)


def install_source(args, account):
    host.protected(host.SOURCE)
    path = host.SOURCE / "build"
    host.prepare_root(path, account)
    host.user(
        "/bin/bash",
        host.CONTROL_ROOT / "scripts/source_install.sh",
        path,
        args.version or args.commit,
        "research",
    )
    sha = host.user("cat", path / "result", capture=True)
    require(
        COMMIT.fullmatch(sha) and (not args.commit or sha == args.commit),
        "source checkout mismatch",
    )
    release = trx.release(sha)
    identity = json.loads(host.user("cat", release / "manifest.json", capture=True))
    proof = json.loads(host.user("cat", release / "runtime/source-acceptance.json", capture=True))
    require(
        identity["fertile"] == sha
        and (not args.version or "v" + identity["fertile_version"] == args.version)
        and proof["exact_match"] is True
        and proof["golden_match"] is True
        and proof["fertile"] == sha
        and proof["finance"] == identity["finance_commit"]
        and proof["modes"]["release"]["sha256"] == identity["nautilus"]["sha256"],
        "source acceptance mismatch",
    )
    return register(identity, host.CONTROL_ROOT)


def status(sha, *, as_json=False, doctor=False):
    result = json.loads(node(sha, "doctor" if doctor else "status", capture=True))
    result.update(role="research", version=trx.read(sha)["version"], commit=sha, active=active())
    if as_json:
        print(json.dumps(result, sort_keys=True))
        return
    print(f"Fertile research {result['version']} {sha}")
    print(f"systemd {UNIT} {'active' if result['active'] else 'inactive'}   {result['status']}")
    caps = result.get("capabilities")
    if isinstance(caps, dict):
        print(
            f"capabilities tier={caps.get('gpu_tier', 'NONE')} "
            f"mode={caps.get('verification_mode', 'simulated_verification')} "
            f"grant={caps.get('grant_status', 'missing')}"
        )
    if result["status"] in ("waiting_drive", "waiting_grant"):
        print("使用 sudo fertile setup 导入 Google Drive 和策略/任务授权。无需券商账户。")
    print("sudo fertile status --json   sudo fertile logs research")


def transition(change):
    require(change["role"] == "research", "unexpected transaction")
    sha = change["target"]
    verify(sha)
    if managed():
        trx.systemctl("disable", "--now", UNIT)
    trx.record(change, "switching")
    node(sha, "prepare", change["pin"])
    node(sha, "check", capture=True)
    runtime("switch", sha, controller=trx.controller(sha))
    host.protected(UNIT_FILE.parent)
    host.atomic(UNIT_FILE, service_text(host.ROOT).encode())
    trx.systemctl("daemon-reload")
    if change["enabled"]:
        trx.systemctl("enable", UNIT)
    if change["running"]:
        trx.systemctl("start", UNIT)
        require(active(), "研究机服务没有启动")
    trx.record(change, "accepted")
    trx.finish(change, "accepted")
    status(sha)


def apply(sha):
    previous = trx.current()
    pin = ""
    installed = managed()
    if previous:
        verify(previous)
        pin = node(previous, "pin", capture=True)
        require(DIGEST.fullmatch(pin), "invalid worker profile")
    if sha == previous and installed and UNIT_FILE.read_text() == service_text(host.ROOT):
        status(sha)
        return
    change = {
        "role": "research",
        "id": uuid.uuid4().hex,
        "target": sha,
        "previous": previous,
        "pin": pin,
        "enabled": not installed or active("is-enabled"),
        "running": not installed or active(),
    }
    trx.record(change, "prepared")
    transition(change)


def secret(path):
    require(path.is_absolute() and path.resolve() == path, "导入文件需要无符号链接的绝对路径")
    fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    with os.fdopen(fd, "rb") as file:
        info = os.fstat(fd)
        require(
            stat.S_ISREG(info.st_mode)
            and info.st_nlink == 1
            and not info.st_mode & 0o077
            and info.st_uid in {0, int(os.environ.get("SUDO_UID", "0"))}
            and 0 < info.st_size <= 65536,
            "使用本人或 root 所有的私有文件，权限 0600",
        )
        data = file.read(65537)
        require(len(data) == info.st_size, "导入文件已改变")
        return data.decode()


def setup(args, sha):
    require(not (args.with_gateway or args.rotate or args.disable), "研究机只导入 Drive 和任务许可")
    drive = args.drive_config
    grants = args.grants
    policy_file = getattr(args, "grant_policy", None)
    revoke_id = getattr(args, "revoke_policy", None)
    if not (drive or grants or policy_file or revoke_id):
        require(
            sys.stdin.isatty(),
            "请用 --drive-config、--grant-policy、--revoke-policy 和/或 --grants",
        )
        drive = input("已授权的 research-in / research-out 配置绝对路径（回车保留） ").strip()
        policy_in = input("一次性策略授权 study-policy-grant.v1 文件绝对路径（回车跳过） ").strip()
        policy_file = Path(policy_in) if policy_in else None
        grants = input("本机已批准的任务授权目录绝对路径（回车保留） ").strip()
    require(drive or grants or policy_file or revoke_id, "未选择导入文件或撤销策略")
    if revoke_id is not None:
        require(not (drive or grants or policy_file), "撤销策略须单独操作")
        require(
            isinstance(revoke_id, str) and re.fullmatch(r"[a-z0-9][a-z0-9_.-]{0,63}", revoke_id),
            "无效的 policy_id",
        )
    payload: dict[str, object] = {
        "drive": secret(Path(drive)) if drive else None,
        "grants": {},
        "policy_grant": secret(Path(policy_file)) if policy_file else None,
        "revoke_policy": revoke_id,
    }
    if grants:
        folder = Path(grants)
        require(
            folder.is_absolute() and folder.resolve() == folder and folder.is_dir(),
            "任务授权须为绝对目录",
        )
        grant_map: dict[str, str] = {}
        for item in folder.iterdir():
            if item.name.startswith("."):
                continue
            require(
                re.fullmatch(r"[a-f0-9]{64}\.json", item.name) and len(grant_map) < 64,
                "仅允许按请求摘要命名的任务授权文件",
            )
            grant_map[item.stem] = secret(item)
        require(grant_map, "授权目录为空")
        payload["grants"] = grant_map
    resume = active()
    if resume:
        trx.systemctl("stop", UNIT)
    try:
        with tempfile.TemporaryFile() as stream:
            stream.write(json.dumps(payload, ensure_ascii=False).encode())
            stream.seek(0)
            node(sha, "configure", stdin=stream, capture=True)
    finally:
        if resume:
            trx.systemctl("start", UNIT)
    status(sha)


def preflight(args, cli):
    selected = cli.identifier(args)
    build = getattr(args, "from_source", False)
    host.resources(host.ROOT, build)
    missing = host.packages(False)
    if build:
        host.resources(host.SOURCE, True)
        missing.extend(
            host.missing_packages(
                [
                    "git",
                    "build-essential",
                    "bison",
                    "flex",
                    "pkg-config",
                    "libssl-dev",
                    "zlib1g-dev",
                    "libtinfo6",
                    "libxml2",
                    "libz3-4",
                    "gzip",
                    "xz-utils",
                ]
            )
        )
    print(
        f"{args.action} research {selected} @ {host.ROOT}，待安装依赖 {', '.join(missing) or '无'}"
    )
    if args.action in ("upgrade", "rollback"):
        require(trx.current(), "没有可升级的研究机")
    if args.action == "rollback":
        verify(selected)
    elif args.candidate_dir:
        if args.dry_run:
            with tempfile.TemporaryDirectory() as tmp:
                cli.transfer(args, Path(tmp))
    elif args.version or build:
        cli.check_remote(args, selected)
    else:
        print(cli.INSTALL_PATHS)
    return selected, missing


def manage(args, cli):
    action = args.action
    if action in cli.READ_ONLY:
        sha = trx.current()
        require(sha, "未安装研究机")
        if action in ("logs", "check-update", "version"):
            require(action != "logs" or args.service == "research", "研究机只有 research 日志")
            return cli.diagnostics(args)
        if action == "doctor":
            require(not trx.PENDING.exists(), "上次切换尚未完成")
            verify(sha)
            require(managed() and active(), "研究服务未启动")
        return status(sha, as_json=getattr(args, "json", False), doctor=action == "doctor")
    host.check_os(platform.freedesktop_os_release(), platform.machine())
    if getattr(args, "dry_run", False):
        require(not trx.PENDING.exists(), "先恢复未完成事务")
        preflight(args, cli)
        print("DRY RUN，研究机不安装 Web、数据库、网关或实时服务")
        return
    require(
        os.geteuid() == 0 and Path("/run/systemd/system").is_dir(), "请在 systemd 主机使用 sudo"
    )
    host.protected(host.STATE)
    with host.lock(host.STATE / "operation.lock"):
        if cli.ROOT_RECORD.exists():
            cli.check_role(json.loads(cli.ROOT_RECORD.read_bytes()), "research", host.ROOT)
        if trx.PENDING.exists():
            transition(json.loads(trx.PENDING.read_bytes()))
            return
        if action == "recover":
            print("未发现中断的研究服务安装")
            return
        if action in ("install", "upgrade", "rollback"):
            selected, missing = preflight(args, cli)
            host.install_dependencies(missing)
            if action == "rollback":
                apply(selected)
                return
            with tempfile.TemporaryDirectory(dir=host.LIB) as tmp:
                folder = Path(tmp)
                manifest = None if args.from_source else cli.transfer(args, folder)
                host.CONTROL_ROOT = host.deploy_control(host.CONTROL_ROOT)
                account = host.account()
                host.prepare_root(host.ROOT, account)
                if not cli.ROOT_RECORD.exists():
                    require(not trx.current(), "此目录已有其他安装")
                    host.save(cli.ROOT_RECORD, {"root": str(host.ROOT), "role": "research"})
                runtime("init")
                apply(
                    install_source(args, account)
                    if args.from_source
                    else install_bundle(folder, manifest)
                )
            return
        sha = trx.current()
        require(sha and managed(), "研究机未安装")
        if action == "stop":
            trx.systemctl("disable", "--now", UNIT)
            return
        verify(sha)
        if action == "setup":
            setup(args, sha)
            return
        require(action in ("start", "restart"), "不支持的研究机操作")
        trx.systemctl("enable", UNIT)
        trx.systemctl(action, UNIT)
        status(sha)
