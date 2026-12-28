"""Transfer an authenticated upgrade to a root-owned controller without releasing locks."""

import fcntl
import json
import os
from pathlib import Path
import stat
import subprocess
import sys

sys.path.insert(0, str(Path(__file__).resolve().parent))
import admin_host as host
import admin_transaction as trx
import release_control as protocol
from release_identity import DIGEST, require

PROTOCOL = {"handoff": 1, "recovery": 1}


def journal():
    return host.STATE / "controller-handoff.json"


def compatibility(directory):
    metadata = json.loads((directory / "scripts/controller-protocol.json").read_bytes())
    require(
        metadata == PROTOCOL and all(type(v) is int for v in metadata.values()),
        "升级控制器交接或恢复协议不兼容，请先受信迁移",
    )


def verified(key):
    require(DIGEST.fullmatch(key), "invalid controller digest")
    directory = host.LIB / "controllers" / key
    host.trusted(directory)
    # No additional modules, symlinks or writable Python bytecode caches on
    # the interpreter search path, even if a receipt still matches.
    paths = set()
    for path in directory.rglob("*"):
        info = path.lstat()
        if stat.S_ISDIR(info.st_mode):
            host.trusted(path)
        else:
            protocol.protected_file(path)
            paths.add(path.relative_to(directory).as_posix())
    require(
        paths == set(protocol.CONTROL) and protocol.controller_id(directory) == key,
        "升级控制器内容不完整或已变更",
    )
    compatibility(directory)
    return directory


def migrate(dry_run):
    require(os.geteuid() == 0, "控制器迁移需要 sudo")
    compatibility(host.CONTROL_ROOT)
    require(not trx.PENDING.exists() and not journal().exists(), "请先使用原控制器恢复中断事务")
    active = trx.current()
    require(active, "未登记的安装不能迁移控制器")
    previous = trx.controller(active)
    trx.verify(active)
    trx.owned(active)
    key = protocol.controller_id(host.CONTROL_ROOT)
    print(f"控制器迁移 {previous.name} -> {key}；保留当前版本、数据和进程")
    if dry_run:
        return
    with (
        host.lock(host.STATE / "operation.lock"),
        host.lock(host.ROOT / "run/control.lock", service=True),
    ):
        require(
            not journal().exists() and not trx.PENDING.exists() and trx.current() == active,
            "实例状态已变化，请重新核查",
        )
        trx.verify(active)
        trx.owned(active)
        controller = host.deploy_control(host.CONTROL_ROOT, key)
        verified(key)
        host.recovery_launcher(controller)
        host.launcher(controller)


def prepare(target, bootstrap, hot, maintenance):
    require(not journal().exists() and not trx.PENDING.exists(), "已有交接事务，请先恢复")
    require(not (hot and maintenance), "热升级和停机维护互斥")
    active = trx.current()
    require(active, "没有可升级的实例")
    previous = verified(bootstrap.name)
    require(previous == bootstrap, "非受管引导控制器")
    key = trx.read(target)["controller"]
    verified(key)
    host.recovery_launcher(previous)
    host.save(
        journal(),
        {
            "protocol": PROTOCOL,
            "root": str(host.ROOT),
            "previous": active,
            "bootstrap": bootstrap.name,
            "target": target,
            "controller": key,
            "hot": hot,
            "maintenance": maintenance,
        },
        0o600,
    )


def read_record():
    protocol.protected_file(journal())
    record = json.loads(journal().read_bytes())
    require(
        record["protocol"] == PROTOCOL
        and record["root"] == str(host.ROOT)
        and type(record["hot"]) is bool
        and type(record["maintenance"]) is bool
        and not (record["hot"] and record["maintenance"])
        and trx.read(record["target"])["controller"] == record["controller"],
        "升级交接与登记状态不匹配",
    )
    return record


def launch(locks, action):
    record = read_record()
    # Explicit recovery may use the independent, compatible bootstrap if
    # the target directory was damaged. Never execute an unverified target.
    try:
        controller = verified(record["controller"])
    except (OSError, ValueError):
        if action != "recover":
            raise
        controller = verified(record["bootstrap"])
    command = [
        *host.SYSTEM_PYTHON,
        str(controller / "scripts/controller_handoff.py"),
        action,
        *(str(fd) for fd in locks),
    ]
    sys.stdout.flush()
    # Keep the same PID. Signals, power loss and an interrupted invoking
    # shell cannot leave an orphan performing a second switch.
    os.chdir("/")
    for fd in locks:
        os.set_inheritable(fd, True)
    try:
        os.execve(command[0], command, host.SAFE)
    finally:
        for fd in locks:
            os.set_inheritable(fd, False)


def check_locks(locks):
    paths = (host.STATE / "operation.lock", host.ROOT / "run/control.lock")
    for fd, path in zip(locks, paths, strict=True):
        info = os.fstat(fd)
        require(
            stat.S_ISREG(info.st_mode)
            and info.st_nlink == 1
            and os.path.samestat(info, path.lstat()),
            "升级锁已改变",
        )
        os.set_inheritable(fd, False)
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)


def execute(action, locks):
    require(os.geteuid() == 0 and action in ("upgrade", "recover", "retry"), "无效控制器交接")
    installation = json.loads((host.STATE / "installation.json").read_bytes())
    require(installation.get("role", "production") == "production", "仅限生产机")
    host.ROOT = host.safe_root(installation["root"])
    check_locks(locks)
    record = read_record()
    key = (
        record["bootstrap"]
        if action == "recover" and host.CONTROL_ROOT.name == record["bootstrap"]
        else record["controller"]
    )
    require(verified(key) == host.CONTROL_ROOT, "交接目标不匹配")
    target = record["target"]
    previous = record["previous"]
    if trx.PENDING.exists():
        change = json.loads(trx.PENDING.read_bytes())
        require(
            action != "upgrade" and change["target"] == target and change["previous"] == previous,
            "中断事务与控制器交接不符",
        )
        trx.recover(change)
    elif action == "upgrade":
        require(trx.current() == previous, "交接期间运行版本已变化")
        trx.verify(target)
        import admin_upgrade

        try:
            result = admin_upgrade.apply(
                target, maintenance=record["maintenance"], hot=record["hot"]
            )
        except Exception:
            if not trx.PENDING.exists() and trx.current() == previous:
                clear()
            raise
        require(
            result["phase"] == "accepted"
            and result["target"] == target
            and trx.current() == target,
            "控制器未确认目标版本，保留交接记录",
        )
        print(json.dumps(result, ensure_ascii=False, sort_keys=True))
    else:
        # A crash immediately before apply or after finish has no pending
        # switch. Do not silently start a new operation on recovery.
        active = trx.current()
        require(active in (previous, target), "无法识别交接中断后的生效版本")
        trx.verify(active)
        trx.owned(active)
        trx.check_running(active)
    require(not trx.PENDING.exists(), "升级仍在进行，请核对事务")
    clear()
    if action == "retry" and trx.current() != target:
        raise RuntimeError("已经恢复上一个健康版本。确认原因和运行状态后重新执行请求")
    if action != "upgrade":
        print(f"控制器事务已恢复，当前提交 {trx.current()}，请核对 sudo fertile doctor")


def clear():
    journal().unlink()
    host.sync(host.STATE)


if __name__ == "__main__":
    try:
        _, mode, first, second = sys.argv
        execute(mode, (int(first), int(second)))
    except (
        ValueError,
        TypeError,
        KeyError,
        OSError,
        RuntimeError,
        subprocess.SubprocessError,
    ) as exc:
        sys.exit(
            f"fertile: {exc}。请核查 sudo fertile upgrade-status，交接中断时执行 sudo fertile-recover。"
        )
