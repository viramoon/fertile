"""Plan and supervise an in-place service handoff under both installer locks."""

from contextlib import ExitStack
import json
import os
from pathlib import Path
import pwd
import shutil
import socket
import subprocess
import sys
import time
from types import SimpleNamespace
import uuid

sys.path.insert(0, str(Path(__file__).resolve().parent))
import admin_host as host
import admin_transaction as trx
from release_identity import DIGEST, digest, require
import systemd_units as units

READERS = ("finance-api", "web")
WORKER = "finance-backtest-worker"
COLLECTOR = "finance-collector"
SUPPORTED = (WORKER, *READERS, COLLECTOR)
GROUPS = {
    *SUPPORTED,
    "collector-config",
    "queue-schema",
    "migration",
    "service-contract",
    "host",
}


def differences(previous, target):
    """Unknown dependency evidence always blocks a hot change."""
    before, after = previous.get("handoff", {}), target.get("handoff", {})
    reasons = []
    services = []
    changed = []
    if any(
        set(group) != GROUPS or not all(DIGEST.fullmatch(v) for v in group.values())
        for group in (before, after)
    ):
        reasons.append("缺少逐服务摘要或交接协议不匹配")
    else:
        changed = sorted(k for k in GROUPS if before[k] != after[k])
        for key in sorted(set(changed) - set(SUPPORTED)):
            reasons.append(f"{key} 的制品、协议或写入依赖变化")
        if previous["sha256"]["static"] != target["sha256"]["static"]:
            changed.append("frontend")
        services = [
            name
            for name in SUPPORTED
            if name in changed
            or (
                name == "web"
                and (
                    "frontend" in changed
                    or previous["fertile_version"] != target["fertile_version"]
                )
            )
        ]
    for key in ("target", "python_binary_sha256", "python_site_sha256"):
        if not previous.get(key) or previous[key] != target.get(key):
            reasons.append(f"运行平台或解释器变化 ({key})")
    for key, field in (("toolchain", "postgres"), ("nautilus", "sha256")):
        old = previous.get(key, {}).get(field)
        if not old or old != target.get(key, {}).get(field):
            reasons.append(f"{key}.{field} 变化")
    if isinstance(previous.get("drive_format"), dict) and isinstance(
        target.get("drive_format"), dict
    ):
        import drive_migration

        try:
            prev_fmt = previous["drive_format"].get("format_versions") or {}
            tgt_fmt = target["drive_format"].get("format_versions") or {}
            drive_migration.default_step_registry().plan_chain(prev_fmt, tgt_fmt)
        except drive_migration.MigrationError as err:
            reasons.append(f"Drive 远端格式转换链不满足 ({err.code})")
    return {"changed": changed, "services": services, "maintenance_reasons": reasons}


def preview(identity, *, maintenance=False, hot=False):
    require(not (maintenance and hot), "热升级与维护窗口互斥")
    old = trx.current()
    require(old, "没有可升级的实例")
    base = trx.read(old)
    import drive_migration

    drive_plan = drive_migration.preview_for_host_root(
        host.ROOT, base["manifest"], identity, maintenance=maintenance
    )
    plan = {
        "previous": old,
        "installed": base["version"],
        "mode": "maintenance" if maintenance else "hot",
        "free_bytes": shutil.disk_usage(host.ROOT).free,
        "drive_migration": drive_plan,
        "requires_before_switch": [
            "现场完整性与控制器",
            "交易开关与运行配置",
            "SQLx 台账与队列",
            "systemd 单元与逐服务指针",
            "进程身份与持久水位",
            "Drive 远端格式基线、候选配置回读与单写证明",
        ],
        "rollback": "保留两版。新增写入或迁移不兼容时先隔离恢复并对账。",
    }
    if not identity:
        return {
            **plan,
            "target": None,
            "changed": None,
            "migration": "待验证",
            "stop": "待验证",
            "collection": "待验证",
            "verification": "待取得完整制品",
        }
    delta = differences(base["manifest"], identity)
    reasons = delta["maintenance_reasons"]
    return {
        **plan,
        **delta,
        "target": identity["fertile"],
        "version": "v" + identity["fertile_version"],
        "components": {
            k: {"previous": base["manifest"]["components"][k], "target": v}
            for k, v in identity["components"].items()
        },
        "migration": "迁移文件变化，待核对"
        if "migration" in delta["changed"]
        else "执行前核对台账",
        "stop": [units.TARGET] if maintenance else [] if reasons else delta["services"],
        "collection": "整栈停服，存在采集窗口"
        if maintenance
        else "已阻断，保持原服务"
        if reasons
        else "回放采集器单写交接，存在采集窗口，待复核补采"
        if COLLECTOR in delta["services"]
        else "保留采集进程，切换后核对水位与缺口",
        "verification": "已有目标清单，暂存后复核制品、依赖和运行现场",
    }


def status():
    """Keep the running process, the next-start selection and the requested SHA distinct."""
    active = trx.current()
    require(active, "没有已登记的实例")
    pending = json.loads(trx.PENDING.read_bytes()) if trx.PENDING.exists() else {}
    history = json.loads(trx.HISTORY.read_bytes()) if trx.HISTORY.exists() else []
    latest = pending or (history[-1] if history else {})
    result = {
        "current": active,
        "pending": bool(pending),
        "previous": latest.get("previous"),
        "target": latest.get("target", active),
        "phase": latest.get("phase"),
        "result": latest.get("result"),
        "restarts": latest.get("restarts", []),
        "collection": latest.get("collection"),
        "services": {},
    }
    try:
        for name, row in trx.status(active)["services"].items():
            selection = Path(row["release"]).name
            pid = row["pid"]
            running = None
            if row["state"] == "RUNNING" and pid:
                if name in (*READERS, "finance-collector", "finance-backtest-worker"):
                    running = trx.process_release(selection, name, pid)
                else:
                    running = latest.get("retained", {}).get(name, {}).get("release")
                    if running and not trx.same_process(latest["retained"][name], pid):
                        running = None
            result["services"][name] = {
                "pid": pid,
                "state": row["state"],
                "selected": selection,
                "running": running,
            }
    except (OSError, ValueError, KeyError, subprocess.SubprocessError):
        result["incomplete"] = True
    return result


def service_handoff(previous, target, service, fd, parent):
    """Runs *only* under the service UID. No launcher or hook path comes from the operator."""
    require(os.getuid() != 0 and service in SUPPORTED, "invalid handoff privilege or service")
    root = Path(os.environ["FERTILE_ROOT"])
    host.ROOT = root
    base = root / "releases" / previous
    release = root / "releases" / target
    sys.path.insert(1, str(release / "fertile/scripts"))
    import hot_upgrade_cli as cli
    import hot_upgrade
    import service_releases
    import install_runtime

    hot_upgrade.require_parent(int(parent))
    channel = socket.socket(fileno=int(fd))
    channel.settimeout(380)

    def request(action):
        channel.sendall(action)
        require(channel.recv(16) == b"ok", "controller disconnected")

    guard = ExitStack()

    def drain():
        deadline = time.monotonic() + 90
        while not install_runtime.quiescent():
            require(time.monotonic() < deadline, "worker queue or leases did not drain")
            time.sleep(1)
        return guard.enter_context(install_runtime.hold_admission())

    class Broker(cli.Systemd):
        def __init__(self, installed):
            require(installed == base, "installed base changed")
            super().__init__(installed)

        def stop(self, name):
            require(name == service, "unexpected stop")
            request(b"stop")
            _, state = self.unit(name)
            require(
                state["ActiveState"] == "inactive" and int(state["MainPID"]) == 0,
                "incumbent failed to stop",
            )

        def start(self, name, _service):
            require(name == service, "unexpected start")
            if name == WORKER:
                install_runtime.released_worker()
            if name == COLLECTOR:
                install_runtime.replay_writer()
            request(b"start")

    def selected():
        return service_releases.selected(root, base, service)

    def hook(step, record):
        require(
            record["previous"] == previous
            and record["target"] == target
            and record["service"] == service
            and record["role"] == {WORKER: "worker", COLLECTOR: "collector"}.get(service, "reader")
            and not record["migrate"],
            "unexpected handoff scope",
        )
        install_runtime.upgrade_safety()
        if step == "compatibility":
            require(selected() == base, "unexpected reader selection")
            if service == COLLECTOR:
                require(
                    record["source"] == "replay", "only managed replay supports a sealed handoff"
                )
            return {"compatible": True}
        if step == "reconcile":
            require(selected() in (base, release), "unknown reader selection")
            if service == WORKER and not Broker(base).pid(service):
                drain()
            return {"reconciled": True, "active_release": selected().name, "safe_to_start": True}
        if step == "worker-drain":
            drain()
            return {"drained": True}
        if service == WORKER and step in ("worker-ready", "reconcile-ready"):
            pid = record["runtime"]["pid"]
            deadline = time.monotonic() + 20
            while not install_runtime.owns_lock(
                pid, root / "data/replay" / install_runtime.JOBS.parent / "worker.lock", "READ"
            ):
                require(time.monotonic() < deadline, "worker did not claim its lifetime lock")
                time.sleep(0.1)
            require(
                trx.process_release(selected().name, WORKER, pid) == selected().name,
                "worker runtime differs from selected release",
            )
            guard.close()
            return {"ready": True}
        if service == COLLECTOR and step in (
            "collector-seal",
            "collector-release",
            "collector-ready",
            "reconcile-ready",
        ):
            pid = None if step == "collector-release" else Broker(base).pid(service)
            marks = install_runtime.replay_writer(pid)
            return {
                "watermark": {"replay/bars": str(min(marks.values()))},
                "ready": True,
                "released": pid is None,
            }
        if step == "collector-gap":
            # Only the parent subsequently proves the complete persisted interval.
            return {"continuity": "unknown", "missing_count": None}
        if step in ("reader-checkpoint", "candidate-ready", "reader-ready", "reconcile-ready"):
            if step != "reader-checkpoint":
                pid = record["runtime"]["pid"]
                expected = release if step == "candidate-ready" else selected()
                require(
                    (Path("/proc") / str(pid) / "exe").samefile(expected / "bin" / service),
                    "readiness from a different executable",
                )
            marks = install_runtime.watermarks()
            return {"ready": True, "watermark": {"replay/bars": str(min(marks.values()))}}
        raise ValueError("unsupported reader step")

    args = SimpleNamespace(service=service, release=target, migrate=False, rollback=False)
    with guard:
        for item in hot_upgrade.records(root):
            if hot_upgrade.unresolved(item):
                require(item.get("service") == service, "foreign hot transaction")
                args.id = item["id"]
                cli.reconcile(args, hook, broker=Broker)
        if selected() != release:
            cli.upgrade(args, hook, broker=Broker)
    require(selected() == release, "service selection not committed")
    manager = Broker(base)
    _, row = cli.effective_service(release, service)
    pid = cli.wait_ready(lambda: manager.pid(service), row)
    require(
        trx.process_release(target, service, pid) == target,
        "final process does not run staged release",
    )
    request(b"done")


def run_broker(channel, service, change):
    """The only two privileged actions are fixed at plan time. No child-controlled arguments."""
    require(service in SUPPORTED and service in change["services"], "unsupported handoff")
    unit = units.service_unit(service)
    permitted = [b"start", b"stop", b"start"]
    while True:
        message = channel.recv(32)
        if message == b"done":
            require(
                not permitted or permitted[0] != b"start" or len(permitted) == 3,
                "start missing after stop",
            )
            channel.sendall(b"ok")
            return
        if message == b"stop" and len(permitted) == 3:
            permitted.pop(0)
        require(permitted and message == permitted.pop(0), "invalid handoff sequence")
        marker = units.matching_unit(units.UNIT_DIR / unit, host.ROOT)
        require(
            marker
            and marker["release"] == change["previous"]
            and units.unit_state(unit)[unit]["FragmentPath"] == str(units.UNIT_DIR / unit),
            "foreign service unit",
        )
        require(
            digest(host.ROOT / "config/runtime.env") == change["runtime"],
            "configuration changed during handoff",
        )
        if message == b"stop":
            host.helper("upgrade-safety")
            trx.record(change, "service-cutover")
        trx.systemctl(message.decode("ascii"), unit)
        channel.sendall(b"ok")


def handoff(change, service):
    account = pwd.getpwnam(host.USER)
    require(account.pw_uid > 0 and account.pw_gid > 0, "service user required")
    release = trx.release(change["target"])
    env = {
        "PATH": host.SHELL_PATH,
        "LANG": "C.UTF-8",
        "FERTILE_ROOT": str(host.ROOT),
        "HOME": str(host.ROOT),
        "USER": host.USER,
        "PYTHONDONTWRITEBYTECODE": "1",
    }
    parent, child = socket.socketpair(type=socket.SOCK_SEQPACKET)
    with parent, child:
        parent.settimeout(240)
        command = [
            "/bin/bash",
            "-ec",
            'source "$1/runtime/env.sh"; exec "$1/runtime/supervisor/bin/python" -I -B "$2" "${@:3}"',
            "fertile",
            release,
            __file__,
            change["previous"],
            change["target"],
            service,
            str(child.fileno()),
            str(os.getpid()),
        ]
        with subprocess.Popen(
            command,
            user=account.pw_uid,
            group=account.pw_gid,
            extra_groups=[],
            cwd="/",
            env=env,
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            pass_fds=(child.fileno(),),
        ) as process:
            child.close()
            try:
                run_broker(parent, service, change)
                require(process.wait(15) == 0, "service handoff failed")
            finally:
                if process.poll() is None:
                    process.kill()


def progress():
    return json.loads(host.helper("watermarks", capture=True, timeout=10))


def continuity(change):
    if COLLECTOR in change["services"]:
        pid = trx.status(trx.current())["services"][COLLECTOR]["pid"]
        row = trx.identity(pid)
        require(not trx.same_process(change["incumbent"], pid), "collector was never replaced")
    else:
        row = change["retained"][COLLECTOR]
    start = change["start"]
    limit = time.monotonic() + 95
    while True:
        entry = trx.status(trx.current())["services"]["finance-collector"]
        require(
            entry["state"] == "RUNNING"
            and entry["ready"] == 200
            and entry["live"] == 200
            and trx.same_process(row, entry["pid"]),
            "采集进程已变化，连续性未知",
        )
        end = progress()
        require(
            start.keys() == end.keys() and all(end[k] >= v for k, v in start.items()),
            "采集水位倒退或订阅改变",
        )
        if all(end[k] > v for k, v in start.items()):
            break
        require(time.monotonic() < limit, "采集水位未推进")
        time.sleep(2)
    counts = json.loads(
        host.helper("catalog-window", json.dumps(start), json.dumps(end), capture=True, timeout=60)
    )
    require(
        start.keys() == counts.keys()
        and all(
            (end[k] - v) % 60_000_000_000 == 0 and counts[k] == 1 + (end[k] - v) // 60_000_000_000
            for k, v in start.items()
        ),
        "采集缺口或重复记录",
    )
    return {
        "pid": row["pid"],
        "boot": row["boot"],
        "start_ticks": row["start_ticks"],
        "from": start,
        "to": end,
        "records": counts,
        "missing": 0,
        "source": "replay",
    }


def retained(info, old, services):
    rows = {}
    for name, row in info["services"].items():
        pid = row["pid"]
        if not pid or name in services:
            continue
        require(row["state"] == "RUNNING", f"服务正在变化 {name}")
        previous = trx.process_release(old, name, pid)
        rows[name] = {**trx.identity(pid), "release": previous}
    return rows


def refresh_after_restart(change, active):
    """Recovery can prove a new observation, never erase a recorded process break."""
    info = trx.status(active)
    replaced = []
    for name, row in list(change["retained"].items()):
        service = info["services"][name]
        require(service["state"] == "RUNNING", f"恢复前需等待服务就绪 {name}")
        pid = service["pid"]
        if trx.same_process(row, pid):
            continue
        source = trx.process_release(active, name, pid)
        require(source == active, f"恢复进程与基准不符 {name}")
        change["retained"][name] = {**trx.identity(pid), "release": source}
        replaced.append(name)
    if replaced:
        change.setdefault("restarts", []).append({"services": replaced, "phase": change["phase"]})
        trx.record(change, change["phase"])
        print("检测到重启，保留记录并重新验证持久采集窗口。", flush=True)


def advance(change, *, resume=False):
    old, new = change["previous"], change["target"]
    require(trx.current() in (old, new), "unexpected current during hot upgrade")
    require(
        digest(host.ROOT / "config/runtime.env") == change["runtime"],
        "运行配置已改变，保留事务待核对",
    )
    trx.barrier(change, True)
    if change["phase"] not in ("rebasing", "checking", "accepted"):
        if resume:
            trx.systemctl("start", units.TARGET)
            refresh_after_restart(change, old)
        for name in change["services"]:
            if name in change["completed"]:
                continue
            if name == COLLECTOR and not resume:
                require(
                    trx.same_process(change["incumbent"], trx.status(old)["services"][name]["pid"]),
                    "采集器在读者交接中重启，须核对采集窗口",
                )
            change["service"] = name
            trx.record(change, "prewarming")
            handoff(change, name)
            change["completed"].append(name)
            trx.record(change, "service-ready")
        trx.verify(new)
        host.helper("upgrade-safety")
        trx.validate_schema(new, trx.ledger())
        info = trx.status(old)
        for name in change["services"]:
            service = info["services"][name]
            require(
                service["state"] == "RUNNING"
                and (name == WORKER or (service["ready"] == 200 and service["live"] == 200))
                and Path(service["release"]) == trx.release(new)
                and trx.process_release(new, name, service["pid"]) == new,
                "service is not running the verified target",
            )
        change["collection"] = continuity(change)
        trx.record(change, "rebasing")
    if change["phase"] == "rebasing":
        units.rebase(host.ROOT, old, new, host.USER, host.USER, commit=True, resume=resume)
        host.helper("switch", new)
        host.helper("retire-pins", old, new, *change["services"])
        host.save(trx.STATE / "hot-processes.json", {"target": new, "services": change["retained"]})
        trx.record(change, "checking")
    if resume:
        trx.systemctl("start", units.TARGET)
        trx.ready(new)
        refresh_after_restart(change, new)
        change["collection"] = continuity(change)
        host.save(trx.STATE / "hot-processes.json", {"target": new, "services": change["retained"]})
    info = trx.check_running(new)
    trx.owned(new)
    trx.validate_schema(new, trx.ledger())
    for name, row in change["retained"].items():
        require(
            trx.same_process(row, info["services"][name]["pid"]),
            f"{name} 已重启，保留现场并核对连续性",
        )
    require(
        trx.same_process(change["collection"], info["services"][COLLECTOR]["pid"]),
        "collector restarted after verification",
    )
    trx.record(change, "accepted")
    trx.finish(change, "accepted")
    return change


def recover(change):
    require(
        change.get("kind") == "hot"
        and not change["new_schema"]
        and set(change["services"]) <= set(SUPPORTED),
        "invalid hot recovery",
    )
    trx.verify(change["previous"])
    trx.verify(change["target"])
    return advance(change, resume=True)


def apply(target, *, maintenance=False, hot=False):
    """The caller holds both operation.lock and control.lock throughout staging and handoff."""
    require(not (maintenance and hot), "热升级与维护窗口互斥")
    previous = trx.current()
    require(previous and not trx.PENDING.exists(), "缺少基准或已有中断事务")
    host.helper("upgrade-safety")
    if maintenance:
        trx.apply(target)
        return {"phase": "accepted", "mode": "maintenance", "target": target}
    before = trx.verify(previous)["manifest"]
    after = trx.verify(target)["manifest"]
    trx.owned(previous)
    host.helper("safety")
    info = trx.check_running(previous)
    if previous == target:
        return {"phase": "accepted", "mode": "unchanged", "target": target}
    plan = differences(before, after)
    reasons = plan["maintenance_reasons"]
    require(not reasons, "热升级已阻断，需 --maintenance：" + "、".join(reasons))
    require(not trx.check_upgrade(previous, target, False), "需 --maintenance 执行迁移")
    host.resources(host.ROOT, False)
    units.rebase(host.ROOT, previous, target, host.USER, host.USER)
    host.helper("check-pins")
    return start(previous, target, plan["services"], info)


def start(previous, target, services, info):
    """Persist the checked plan before making any selection or sending a stop."""
    change = {
        "kind": "hot",
        "id": uuid.uuid4().hex,
        "previous": previous,
        "target": target,
        "new_schema": False,
        "rollback": False,
        "services": services,
        "completed": [],
        "runtime": digest(host.ROOT / "config/runtime.env"),
        "retained": retained(info, previous, services),
        "incumbent": trx.identity(info["services"][COLLECTOR]["pid"])
        if COLLECTOR in services
        else None,
        "start": progress(),
        "collection": {"source": "replay", "missing": None},
    }
    trx.record(change, "prepared")
    try:
        return advance(change)
    except Exception:
        # A failed prewarm is abortable only while no reader has been stopped,
        # no pin was written and the child journal is resolved.
        if change["phase"] == "prewarming" and not change["completed"]:
            host.helper("safety")
            trx.check_running(previous)
            trx.finish(change, "recovered")
        raise


if __name__ == "__main__":
    service_handoff(*sys.argv[1:])
