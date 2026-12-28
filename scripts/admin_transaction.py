"""Crash-recoverable switch of the existing systemd units, a single root and its database."""

from datetime import UTC, datetime
import hashlib
import json
import os
from pathlib import Path
import re
import stat
import subprocess
import time
from urllib.request import HTTPRedirectHandler, ProxyHandler, build_opener
import uuid

import admin_host as host
from release_control import controller_id
from release_identity import COMMIT, DIGEST, digest, require
from runtime_root import LEGACY, check_release_settings
import systemd_units as units

STATE = host.STATE
PENDING = STATE / "pending.json"
HISTORY = STATE / "history.json"
CORE = ("postgres", "finance-api", "finance-collector", "finance-backtest-worker", "web")
# The aggregate target can be active before initdb, migrations and first replay tick.
STARTUP_TIMEOUT = 720
LEGACY_COMPONENTS = {
    "finance": "7a9c6337caec2c123bb0211d6914bf4ef7655e95",
    "web": "b83fd7860d425c015dff2c2fb826d12c1deb0f96",
    "frontend": "29e5ec992afab87288df7f9b341c05fd14f21e99",
}


def current():
    link = host.ROOT / "current"
    if not os.path.lexists(link):
        return None
    target = link.resolve(strict=True)
    require(
        link.is_symlink()
        and target.parent == host.ROOT / "releases"
        and COMMIT.fullmatch(target.name),
        "unsafe current pointer",
    )
    return target.name


def release(sha):
    require(COMMIT.fullmatch(sha), "invalid revision")
    return host.ROOT / "releases" / sha


def receipt(sha):
    require(COMMIT.fullmatch(sha), "invalid revision")
    return STATE / (sha + ".json")


def register(identity, controller, *, runtime_seal=None):
    sha = identity["fertile"]
    path = receipt(sha)
    version = identity.get("fertile_version")
    if identity["format"] == 1:
        require(
            sha == LEGACY and identity["components"] == LEGACY_COMPONENTS,
            "only the pinned v1.0.0 installation may be adopted as a legacy rollback target",
        )
        version = "1.0.0"
    else:
        require(
            identity["format"] == 2
            and identity["build_mode"] == "release"
            and identity["high_precision"] is True,
            "unverified target",
        )
    record = {
        "controller": controller_id(controller),
        "version": "v" + version,
        "manifest": identity,
        "runtime": runtime_seal
        if runtime_seal is not None
        else host.helper("seal", sha, capture=True),
    }
    require(DIGEST.fullmatch(record["runtime"]), "invalid installed runtime digest")
    if path.exists():
        saved = json.loads(path.read_bytes())
        require(
            saved["manifest"] == identity and saved["runtime"] == record["runtime"],
            "same revision has a different receipt",
        )
    else:
        host.save(path, record)
    return sha


def read(sha):
    record = json.loads(receipt(sha).read_bytes())
    require(record["manifest"]["fertile"] == sha, "registered commit mismatch")
    return record


def controller(sha):
    key = read(sha)["controller"]
    require(DIGEST.fullmatch(key), "invalid system controller")
    path = host.LIB / "controllers" / key
    host.trusted(path)
    require(controller_id(path) == key, "system controller content changed")
    return path


def verify(sha):
    host.helper("verify", sha, receipt(sha))
    return read(sha)


def adopt(sha):
    if not receipt(sha).exists():
        require(sha == LEGACY, "unregistered release, review and migrate it first")
        host.helper("verify", sha)
        data = json.loads(host.user("cat", release(sha) / "manifest.json", capture=True))
        require(data["format"] == 1 and data["fertile"] == sha, "unexpected legacy release")
        register(data, host.CONTROL_ROOT)
    return verify(sha)


def systemctl(*args):
    subprocess.run(["/usr/bin/systemctl", *args], check=True, env=host.SAFE, timeout=360)


def install_units(sha):
    subprocess.run(
        [
            *host.SYSTEM_PYTHON,
            controller(sha) / "scripts/systemd_units.py",
            "install-systemd",
            "--root",
            host.ROOT,
            "--user",
            host.USER,
            "--group",
            host.USER,
        ],
        check=True,
        env=host.SAFE,
        timeout=120,
    )


def owned(sha):
    managed = units.managed_release(host.ROOT)
    require(managed == release(sha), "existing units do not select the registered local release")


def status(sha):
    return json.loads(
        host.user(
            "/bin/bash",
            release(sha) / "fertile/scripts/systemd-service.sh",
            "status",
            "--json",
            capture=True,
            timeout=60,
        )
    )


class NoRedirect(HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        raise ValueError("local health probe redirected")


def identity(pid):
    require(type(pid) is int and pid > 1, "expected a running process")
    stats = (Path("/proc") / str(pid) / "stat").read_text().rsplit(")", 1)[1].split()
    require(stats[0] not in ("Z", "X"), "process is no longer running")
    return {
        "pid": pid,
        "start_ticks": int(stats[19]),
        "boot": Path("/proc/sys/kernel/random/boot_id").read_text().strip(),
    }


def same_process(row, pid):
    return row["pid"] == pid and all(row.get(k) == v for k, v in identity(pid).items())


def process_release(sha, name, pid):
    """An unchanged process may still hold the previous, byte-identical inode."""
    source = sha
    proof = STATE / "hot-processes.json"
    if proof.exists():
        recorded = json.loads(proof.read_bytes())
        row = recorded["services"].get(name)
        if row and recorded["target"] == sha and same_process(row, pid):
            source = row["release"]
    require(COMMIT.fullmatch(source), "invalid process receipt")
    executable = Path("/proc") / str(pid) / "exe"
    if name in ("finance-api", "finance-collector", "web"):
        require(executable.samefile(release(source) / "bin" / name), f"wrong executable: {name}")
        if source != sha:
            require(
                digest(executable) == digest(release(sha) / "bin" / name),
                f"retained executable drift: {name}",
            )
    elif name == "finance-backtest-worker":
        require(
            executable.samefile(release(source) / "runtime/venv/bin/python")
            and (executable.parent / "cwd").samefile(release(source) / "finance")
            and b"\0-m\0fertile_finance.worker\0" in (executable.parent / "cmdline").read_bytes(),
            "wrong backtest worker runtime",
        )
        if source != sha:
            before = read(source)["manifest"]
            after = read(sha)["manifest"]
            require(
                before["handoff"][name] == after["handoff"][name]
                and before["python_site_sha256"] == after["python_site_sha256"]
                and before["python_binary_sha256"] == after["python_binary_sha256"],
                "incompatible retained worker",
            )
    return source


def check_running(sha):
    record = read(sha)
    return probe(sha, record["version"][1:], record["manifest"]["components"]["web"])


def probe(sha, version, web_commit):
    info = status(sha)
    require(info["systemd"] == "active", "fertile.target is not active")
    for name in CORE:
        item = info["services"][name]
        require(
            item["state"] == "RUNNING"
            and item["pid"] > 0
            and Path(item["release"]) == release(sha),
            f"inactive or mismatched unit: {name}",
        )
        if name in ("finance-api", "finance-collector", "web"):
            require(item["live"] == 200 and item["ready"] == 200, f"not ready: {name}")
        if os.geteuid() == 0:
            proc = Path("/proc") / str(item["pid"])
            executable = proc / "exe"
            if name == "postgres":
                require(
                    executable.resolve(strict=True).name == "postgres"
                    and (proc / "cwd").samefile(host.ROOT / "data/postgres"),
                    "wrong PostgreSQL process or cluster",
                )
            else:
                process_release(sha, name, item["pid"])
    port = host.ports(host.public_config())[0]
    if os.path.lexists(host.ROOT / "secrets/production.enabled"):
        state = json.loads(host.helper("web-status", str(port), capture=True, timeout=15))
    else:
        url = f"http://127.0.0.1:{port}/api/v1/system/status"
        with build_opener(ProxyHandler({}), NoRedirect()).open(url, timeout=10) as response:
            state = json.loads(response.read(1024**2))
    require(
        state["web"]["version"] == version
        and state["web"]["commit"] == web_commit
        and state["database"]["ok"] is True
        and state["finance"]["ok"] is True
        and state["finance"]["circuit"] == "closed"
        and state["market"]["source"] == "replay"
        and state["market"]["state"] == "ready"
        and state["market"]["instrument_count"] > 0
        and state["market"]["fresh"] is True,
        "Web, database, finance, market or running revision mismatch",
    )
    return info


def ready(sha):
    deadline = time.monotonic() + STARTUP_TIMEOUT
    while True:
        try:
            info = check_running(sha)
            break
        except (KeyError, ValueError, OSError, subprocess.SubprocessError) as error:
            if time.monotonic() > deadline:
                raise RuntimeError(
                    f"health timeout: {error}, check journalctl -u 'fertile-*'"
                ) from error
            time.sleep(2)
    owned(sha)
    validate_schema(sha, ledger())
    return info


def ledger():
    rows = []
    for row in host.helper("ledger", capture=True, timeout=30).splitlines():
        version, checksum, success = row.split("|")
        require(
            success == "t"
            and re.fullmatch(r"\d{14}", version)
            and re.fullmatch(r"[a-f0-9]{96}", checksum),
            "failed SQLx migration",
        )
        rows.append((version, checksum))
    require(rows, "empty SQLx ledger")
    return rows


def schema(sha):
    base = release(sha)
    declared = (base / "fertile/deploy/service.yaml").read_text()
    (head,) = re.findall(r'^\s*migration_head:\s*"(\d{14})"\s*$', declared, flags=re.M)
    rows = [
        (p.name.split("_")[0], hashlib.sha384(p.read_bytes()).hexdigest())
        for p in sorted((base / "web/migrations").glob("*_*.sql"))
        if not p.name.endswith(".down.sql")
    ]
    if sha != LEGACY:
        require(rows and rows[-1][0] == head, "migration files and deployment head differ")
    return head, rows


def validate_schema(sha, applied, allow_new=False):
    head, rows = schema(sha)
    require(
        applied[-1][0] == head or allow_new and head > applied[-1][0],
        "incompatible migration head, restore an isolated snapshot and reconcile",
    )
    if rows:
        require(rows[: len(applied)] == applied, "migration history or SQLx checksum changed")
    return head != applied[-1][0]


AUDIT_MIGRATION = (
    "20261226000000",
    "6d4bb7358e086de519c0a189689abcdaf9b88b0651d3103dfaf22317dace58f79a1871c7540a8fa6104119ffe044f5d0",
)
MACRO_MIGRATION = (
    "20261226010000",
    "6473ddc8d78124a511a1bc7e5f83bcd4c091e2708d746dc9416b686ea1e0ec7f9434905603ad557755cf6e991b3f6012",
)
USAGE_MIGRATION = (
    "20261228000000",
    "00fa021fbd0820c215cea227427ff87f86b46f5354be609fb75f32c9197179c09fe92b66a4155bfb37d6f968a630ceb9",
)
REPLAY_LAYOUTS = {
    (AUDIT_MIGRATION,): "audit",
    (AUDIT_MIGRATION, MACRO_MIGRATION): "macro",
    (AUDIT_MIGRATION, MACRO_MIGRATION, USAGE_MIGRATION): "usage",
}


def replay_additions(rows):
    """Recognize only reviewed SQLx sequences directly following the v1.0.0 head."""
    for suffix in REPLAY_LAYOUTS:
        if (
            len(rows) > len(suffix)
            and rows[-len(suffix) - 1][0] == "20261213000000"
            and tuple(rows[-len(suffix) :]) == suffix
        ):
            return suffix
    return ()


def reviewed_snapshot(active, target, applied):
    """Only an explicitly reconciled replay upgrade can use a separate old cluster."""
    blocked = "incompatible migration head, restore an isolated snapshot and reconcile"
    additions = replay_additions(applied)
    require(target == LEGACY and bool(additions), blocked)
    validate_schema(target, applied[: -len(additions)])
    history = json.loads(HISTORY.read_bytes())
    require(history, blocked)
    prior = history[-1]
    require(
        prior["result"] == "accepted"
        and prior["previous"] == target
        and prior["target"] == active
        and prior["new_schema"]
        and not prior["rollback"]
        and re.fullmatch(r"[a-f0-9]{32}", prior["id"])
        and DIGEST.fullmatch(prior["backup"])
        and DIGEST.fullmatch(prior.get("web_data", "")),
        blocked,
    )
    expected = {key: prior[key] for key in ("id", "previous", "target", "backup", "web_data")}
    host.trusted(STATE)
    approval = STATE / f"reconciled-{prior['id']}.json"
    require(os.path.lexists(approval), blocked)
    info = approval.lstat()
    require(
        stat.S_ISREG(info.st_mode)
        and info.st_uid == 0
        and stat.S_IMODE(info.st_mode) == 0o600
        and info.st_nlink == 1
        and 0 <= time.time() - info.st_mtime <= 1800
        and info.st_size <= 1024
        and json.loads(approval.read_bytes()) == expected,
        blocked,
    )
    layout = REPLAY_LAYOUTS[additions]
    require(host.helper("web-data", layout, capture=True) == prior["web_data"], blocked)
    host.helper("verify-archive", prior["id"], prior["backup"])
    # Derive the stopped-snapshot checks from the validated ledger, never the approval.
    return expected if layout == "audit" else {**expected, "layout": layout}


def check_upgrade(previous, target, rollback):
    check_release_settings(host.ROOT, target)
    require(
        digest(release(previous) / "finance/sql/backtest-queue.sql")
        == digest(release(target) / "finance/sql/backtest-queue.sql"),
        "backtest schema changed, use isolated migration and restore runbook",
    )
    before = read(previous)["manifest"]["toolchain"]["postgres"] if previous != LEGACY else "17.12"
    after = read(target)["manifest"]["toolchain"]["postgres"] if target != LEGACY else "17.12"
    require(
        before.split(".")[0] == after.split(".")[0], "PostgreSQL major upgrade requires pg_upgrade"
    )
    applied = ledger()
    validate_schema(previous, applied)
    if rollback and target == LEGACY and replay_additions(applied):
        return reviewed_snapshot(previous, target, applied)
    return validate_schema(target, applied, allow_new=not rollback)


def barrier(change, enabled):
    # /run is cleared by the next boot. A power loss cannot start a mixed set
    # of units before the persisted transaction is resolved by the next command.
    name = change["id"]
    require(re.fullmatch("[a-f0-9]{32}", name), "invalid transaction")
    token = Path("/run") / ("fertile-allow-" + name)
    body = f"[Unit]\nConditionPathExists={token}\n".encode()
    if enabled:
        host.atomic(token, b"", 0o600)
    for service in units.SYSTEMD_ROWS:
        directory = units.UNIT_DIR / (units.service_unit(service) + ".d")
        path = directory / "90-fertile-transaction.conf"
        if enabled:
            host.protected(directory)
        if os.path.lexists(path):
            host.trusted(directory)
            require(
                not path.is_symlink() and path.is_file() and path.read_bytes() == body,
                "foreign maintenance drop-in",
            )
        if enabled:
            host.atomic(path, body)
        elif path.exists():
            path.unlink()
            host.sync(directory)
    systemctl("daemon-reload")
    if not enabled:
        token.unlink(missing_ok=True)


def record(change, phase):
    change["phase"] = phase
    change["time"] = datetime.now(UTC).isoformat()
    host.save(PENDING, change, 0o600)
    print(f"{phase} {change['id']} {change['target']}", flush=True)


def finish(change, result):
    active = current()
    if active:
        host.launcher(controller(active))
    if change.get("role") != "research":
        barrier(change, False)
    history = json.loads(HISTORY.read_bytes()) if HISTORY.exists() else []
    if not any(row["id"] == change["id"] for row in history):
        history.append({**change, "result": result, "finished": datetime.now(UTC).isoformat()})
        host.save(HISTORY, history)
    PENDING.unlink()
    host.sync(STATE)


def recover(change):
    if change.get("kind") == "hot":
        import admin_upgrade

        return admin_upgrade.recover(change)
    previous = change["previous"]
    if change["phase"] in ("prepared", "draining") and previous:
        # We may have paused only the HTTP writers. Avoid killing an active
        # backtest when a drain times out, or a shell is interrupted.
        require(current() == previous, "unexpected previous revision")
        verify(previous)
        systemctl("start", units.TARGET, "fertile-finance-api.service", "fertile-web.service")
        ready(previous)
        finish(change, "recovered")
        return
    if change["phase"] == "accepted":
        verify(change["target"])
        barrier(change, True)
        systemctl("start", units.TARGET)
        ready(change["target"])
        finish(change, "accepted")
        return
    if not previous:
        # First installation has no rollback target. Reuse verified files and
        # let idempotent PostgreSQL init and SQLx migration finish on retry.
        verify(change["target"])
        activate(change)
        return
    verify(previous)
    barrier(change, True)
    systemctl("stop", units.TARGET)
    if change["phase"] in ("switching", "checking", "restoring") and change["new_schema"]:
        # Keep old journals readable. Re-establish the stopped-data guard on
        # every real retry until the failed tree has been safely retained.
        guard = (
            [change.get("web_data", ""), change.get("migration_layout", "")]
            if change.get("protect_writes")
            else []
        )
        record(change, "restoring")
        host.helper("restore", change["id"], change["backup"], *guard)
    record(change, "recovering")
    host.helper("switch", previous)
    install_units(previous)
    systemctl("start", units.TARGET)
    ready(previous)
    finish(change, "recovered")


def activate(change):
    target = change["target"]
    check_release_settings(host.ROOT, target)
    barrier(change, True)
    record(change, "switching")
    if "isolated_restore" in change:
        prior = change["isolated_restore"]
        host.helper(
            "restore-postgres",
            prior["id"],
            prior["backup"],
            change["id"],
            change["backup"],
            prior["web_data"],
            prior.get("layout", "audit"),
        )
    host.helper("switch", target)
    install_units(target)
    record(change, "checking")
    systemctl("start", units.TARGET)
    ready(target)
    record(change, "accepted")
    finish(change, "accepted")


def apply(target, *, rollback=False):
    previous = current()
    verify(target)
    host.helper("safety")
    if previous == target:
        check_release_settings(host.ROOT, target)
        owned(previous)
        systemctl("start", units.TARGET)
        ready(target)
        host.launcher(controller(target))
        return
    migration = False
    if previous:
        adopt(previous)
        owned(previous)
        check_running(previous)
        migration = check_upgrade(previous, target, rollback)
        # Reserve room for the stopped snapshot, an isolated restore and
        # additional writes. Recheck immediately before any writer is paused.
        required = int(host.helper("snapshot-size", capture=True))
        host.resources(host.ROOT, False, extra=required * 2)
    else:
        require(
            not (host.ROOT / "data/postgres/PG_VERSION").exists(),
            "existing database without current",
        )
        units.check_ownership(
            host.ROOT, [units.TARGET, *(units.service_unit(s) for s in units.SYSTEMD_ROWS)]
        )
    change = {
        "id": uuid.uuid4().hex,
        "previous": previous,
        "target": target,
        "new_schema": bool(migration),
        "protect_writes": True,
        "rollback": rollback,
    }
    if isinstance(migration, dict):
        change["isolated_restore"] = migration
    # Ledger and space checks may have taken time since compatibility preflight.
    check_release_settings(host.ROOT, target)
    record(change, "prepared")
    try:
        if previous:
            record(change, "draining")
            systemctl("stop", "fertile-web.service", "fertile-finance-api.service")
            host.helper("drain", timeout=110)
            if isinstance(migration, dict):
                # The dry run is not an authorization. Revalidate under both
                # operation locks after stopping the application writers.
                require(check_upgrade(previous, target, rollback) == migration, "restore changed")
            elif (
                previous == LEGACY
                and migration
                and (additions := replay_additions(schema(target)[1]))
            ):
                change["migration_layout"] = REPLAY_LAYOUTS[additions]
                change["web_data"] = host.helper("web-data", "legacy", capture=True)
                require(DIGEST.fullmatch(change["web_data"]), "invalid Web data fingerprint")
            record(change, "stopping")
            systemctl("stop", units.TARGET)
            record(change, "stopped")
            change["backup"] = host.helper("backup", change["id"], capture=True)
            record(change, "backed-up")
        activate(change)
    except BaseException:
        if previous and change["phase"] != "accepted":
            recover(change)
        raise


def rollback_target(version, commit):
    before = current()
    require(before and HISTORY.exists(), "no prior verified release")
    history = json.loads(HISTORY.read_bytes())
    candidates = []
    for row in reversed(history):
        if row["result"] != "accepted" or not row["previous"]:
            continue
        sha = row["previous"]
        if sha == before or sha in candidates:
            continue
        if commit and sha != commit or version and read(sha)["version"] != version:
            continue
        candidates.append(sha)
    require(candidates, "no matching rollback target")
    require(not version or len(candidates) == 1, "ambiguous version, select --commit")
    return candidates[0]
