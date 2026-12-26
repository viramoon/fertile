"""Opt in to a single local research role. Default is disabled, with no trading environment."""

import argparse
from configparser import Error as ConfigError
import json
import os
from pathlib import Path
import re
import secrets
import signal
import sqlite3
import subprocess
import sys
import threading
import time

sys.path.insert(0, str(Path(__file__).resolve().parent))
from research_recovery import archive, reconcile, resume
from research_signals import authorization
from research_account import recover_confirmed
from research_cycle import connected, connection, cycle, qualify, stored, valid_grants, wait_idle
from research_service_config import (
    Blocked,
    ROLES,
    check,
    digest,
    flush,
    initialize,
    load,
    locked,
    private,
    read,
    record,
    save,
)


class Parser(argparse.ArgumentParser):
    def error(self, message):
        raise Blocked("arguments")


def arguments():
    parser = Parser(description=__doc__, allow_abbrev=False)
    commands = parser.add_subparsers(dest="operation", required=True)
    for op in (
        "init",
        "doctor",
        "start",
        "run",
        "tick",
        "status",
        "stop",
        "uninstall",
        "backup",
        "restore",
        "reconcile",
        "grant-policy",
        "revoke-policy",
    ):
        sub = commands.add_parser(op, allow_abbrev=False)
        sub.add_argument(
            "--home", type=Path, required=True, help="absolute, private role directory"
        )
        if op == "init":
            selection = sub.add_mutually_exclusive_group(required=True)
            selection.add_argument(
                "--mode", choices=["research"], help="candidate work only, using this private home"
            )
            selection.add_argument("--role", choices=sorted(ROLES))
            for field in (
                "release",
                "source",
                "registry",
                "grants",
                "drive-config",
                "rclone",
                "root",
                "policy",
                "signals",
                "coordination",
            ):
                sub.add_argument("--" + field, type=Path)
            sub.add_argument(
                "--signals-owner", type=int, help="approved exporter UID for the read-only feed"
            )
            sub.add_argument("--replica", action="store_true", help="isolated evaluator projection")
            sub.add_argument(
                "--observe-only", action="store_true", help="local verification, no summary upload"
            )
            sub.add_argument(
                "--offline-host",
                action="store_true",
                help="dedicated, historical inputs only, no live feed or trading workloads",
            )
        elif op == "doctor":
            sub.add_argument(
                "--online", action="store_true", help="also check both Drive listings, no writes"
            )
        elif op == "start":
            sub.add_argument(
                "--foreground", action="store_true", help="run here instead of a user timer"
            )
        elif op in ("backup", "restore"):
            sub.add_argument("--snapshot", type=Path, required=True)
            sub.add_argument("--checkpoint", type=Path, required=True)
        elif op == "grant-policy":
            sub.add_argument("--policy-file", type=Path, required=True)
        elif op == "revoke-policy":
            sub.add_argument("--policy-id", required=True)
    return parser


def unit_files(role):
    name = "fertile-research-" + digest(os.fsencode(role.home))[:20]
    # No shell expansion, specifiers or environment substitution in generated units.
    argv = [
        sys.executable,
        "-I",
        "-B",
        str(Path(__file__).resolve()),
        "tick",
        "--home",
        str(role.home),
    ]
    check(all(re.fullmatch(r"[A-Za-z0-9./_-]+", v) for v in argv), "unit_path")
    unit = f"""[Unit]
Description=Finite Fertile research turn
[Service]
Type=oneshot
ExecStart={" ".join(argv)}
UMask=0077
NoNewPrivileges=yes
Nice=15
IOSchedulingClass=idle
KillMode=mixed
TimeoutStartSec=90min
TimeoutStopSec=30s
StandardOutput=null
StandardError=null
"""
    timer = f"""[Unit]
Description=Fertile research resumption
[Timer]
OnActiveSec=10s
OnUnitInactiveSec=15s
AccuracySec=1s
Unit={name}.service
[Install]
WantedBy=timers.target
"""
    return {name + ".service": unit, name + ".timer": timer}


def systemctl(*args):
    # Only the local user manager, never the production system manager.
    env = {
        k: os.environ[k]
        for k in ("XDG_RUNTIME_DIR", "DBUS_SESSION_BUS_ADDRESS", "HOME")
        if k in os.environ
    }
    try:
        subprocess.run(
            ["/usr/bin/systemctl", "--user", *args],
            check=True,
            timeout=45,
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            env=env,
        )
    except (OSError, subprocess.SubprocessError):
        raise Blocked("user_systemd_unavailable") from None


def unit_identity(info, payload):
    return [info.st_dev, info.st_ino, info.st_mtime_ns, digest(payload)]


def publish_unit(path, name, text, journal, state):
    # A Linux anonymous file disappears on crash until its identity has
    # been journalled. linkat publishes without ever replacing a user file.
    payload = text.encode()
    fd = os.open(path, os.O_WRONLY | os.O_TMPFILE | os.O_NOFOLLOW, 0o600)
    with os.fdopen(fd, "wb") as output:
        output.write(payload)
        output.flush()
        os.fsync(fd)
        state["files"][name] = unit_identity(os.fstat(fd), payload)
        save(journal, state)
        directory = os.open(path, os.O_DIRECTORY | os.O_NOFOLLOW)
        try:
            info = os.fstat(directory)
            check([info.st_dev, info.st_ino] == state["directory"], "unit_directory")
            os.link(f"/proc/self/fd/{fd}", name, dst_dir_fd=directory, follow_symlinks=True)
            os.fsync(directory)
        finally:
            os.close(directory)


def user_units(role, action):
    path = Path.home() / ".config/systemd/user"
    check(path.is_absolute() and path.resolve() == path, "unit_directory")
    files = unit_files(role)
    service, timer = files
    link = path / "timers.target.wants" / timer
    journal = role.home / "units.json"
    if action == "install":
        path.mkdir(parents=True, exist_ok=True, mode=0o700)
    info = path.stat()
    check(info.st_uid == os.getuid() and not info.st_mode & 0o022, "unit_directory")
    owner = {
        "owner": role.marker(),
        "directory": [info.st_dev, info.st_ino],
        "path": str(path),
    }
    state = stored(journal, {})
    if not state:
        check(
            not os.path.lexists(link)
            and not any(
                os.path.lexists(path / (name + suffix)) for name in files for suffix in ("", ".d")
            ),
            "unit_conflict",
        )
        if action in ("stop", "uninstall"):
            return
        check(action == "install", "unit_conflict")
        state = {**owner, "phase": "writing", "files": {}}
        save(journal, state)
    check(
        all(state[key] == value for key, value in owner.items())
        and state["phase"] in {"writing", "loading", "ready", "armed", "removing"}
        and state["files"].keys() <= files.keys(),
        "unit_conflict",
    )

    def phase(value):
        state["phase"] = value
        save(journal, state)

    def verify():
        check(path.resolve() == path and os.path.samestat(info, path.lstat()), "unit_directory")
        if os.path.lexists(link):
            check(
                state["phase"] == "armed" and link.is_symlink() and link.resolve() == path / timer,
                "unit_conflict",
            )
        for name, text in files.items():
            check(not os.path.lexists(path / (name + ".d")), "unit_conflict")
            file = path / name
            if not os.path.lexists(file):
                check(state["phase"] in {"writing", "removing"}, "unit_conflict")
                continue
            identity = unit_identity(private(file), read(file))
            check(identity == state["files"].get(name), "unit_conflict")
            if action in ("install", "enable"):
                check(identity[-1] == digest(text.encode()), "unit_conflict")

    verify()
    if action == "install":
        check(state["phase"] not in {"armed", "removing"}, "uninstall_timer_first")
        for name, text in files.items():
            if not os.path.lexists(path / name):
                check(state["phase"] == "writing", "unit_conflict")
                publish_unit(path, name, text, journal, state)
        phase("loading")
        verify()
        systemctl("daemon-reload")
        verify()
        phase("ready")
    elif action == "enable":
        check(state["phase"] == "ready", "unit_conflict")
        phase("armed")
        systemctl("enable", "--now", timer)
        verify()
    else:
        if state["phase"] == "armed":
            systemctl("disable", "--now", timer)
            check(not os.path.lexists(link), "unit_conflict")
            verify()
            systemctl("stop", service)
            verify()
            phase("ready")
        if action == "uninstall":
            phase("removing")
            for name in files:
                verify()
                (path / name).unlink(missing_ok=True)
            flush(path)
            systemctl("daemon-reload")
            verify()
            journal.unlink()
            flush(role.home)


def stop(role, *, remove=False):
    path = role.home / "enabled.json"
    # Never wait for the long-lived work lock. An in-flight activation must
    # observe this new generation before committing an enable.
    with locked(role.home / "intent", wait=True):
        previous = stored(path, {})
        disabled = {"enabled": False, "generation": secrets.token_hex(16)}
        save(path, {**previous, **disabled})
        if previous.get("mode") == "timer" or os.path.lexists(role.home / "units.json"):
            user_units(role, "uninstall" if remove else "stop")
        wait_idle(role)
        if remove:
            save(path, disabled)
    return {"status": "uninstalled" if remove else "stopped", "history": "retained"}


def enable(role, foreground, interrupted=lambda: False):
    with locked(role.home):
        check(not (role.home / "recovery.json").exists(), "reconciliation_required")
        mode = "foreground" if foreground else "timer"
        path = role.home / "enabled.json"
        previous = stored(path, {})
        check(not previous.get("enabled"), "already_enabled")
        wait_idle(role)
        resume(role)
        recover_confirmed(role, home_locked=True)
        ids = role.transport()
        approved, _ = valid_grants(role, ids)
        key = approved[0]
        qualify(
            role,
            online=True,
            write=True,
            expected_key=key,
            stop=lambda: interrupted() or stored(path, {}) != previous,
        )
        check(ids == role.transport(), "drive_changed")
        with locked(role.home / "intent", wait=True):
            check(not interrupted() and stored(path, {}) == previous, "stopping")
            check(
                not foreground
                or (
                    previous.get("mode") != "timer"
                    and not os.path.lexists(role.home / "units.json")
                ),
                "uninstall_timer_first",
            )
            if not foreground:
                user_units(role, "install")

            def authorize_activation():
                check(not interrupted() and stored(path, {}) == previous, "stopping")
                authorization(role, [key], ids)

            # A slow unit install, remote challenge or sealed history scan
            # can outlive the grant. Keep the cold point until all succeed.
            authorize_activation()
            try:
                if not foreground:
                    user_units(role, "enable")
                resume(role, commit=True, before_commit=authorize_activation)
                authorize_activation()
                save(
                    path,
                    {
                        "enabled": True,
                        "mode": mode,
                        "exchange": connection(role, ids),
                        "generation": secrets.token_hex(16),
                    },
                )
            except Exception:
                # A timer armed during a slow activation must not keep firing
                # after a failed final authorization or checkpoint check.
                if not foreground:
                    user_units(role, "stop")
                raise


def report(role):
    state = stored(role.home / "status.json", {})
    observed = state.get("observed")
    enabled = connected(role)
    if enabled:
        try:
            load(role.home)
        except (Blocked, OSError, RuntimeError, ValueError):
            state.update(status="blocked", reason="installation_changed", next_attempt=None)
    return {
        **state,
        "role": role.role,
        "enabled": bool(enabled),
        "mode": enabled.get("mode"),
        "status": state.get("status", "starting") if enabled else "disabled",
        "sample_age_s": int(time.time()) - observed if observed else None,
        "reconciliation_required": (role.home / "recovery.json").exists(),
        "backup_in_progress": (role.home / "backup.json").exists(),
        "accounting_pending": (role.home / "accounting.json").exists(),
    }


def execute(args):
    if args.operation == "init":
        return {"status": "configured", "role": initialize(args)}
    op = args.operation
    role = load(args.home, control_only=op in {"status", "stop", "uninstall"})
    if op == "status":
        return report(role)
    if op in {"stop", "uninstall"}:
        return stop(role, remove=op == "uninstall")
    if op == "doctor":
        return qualify(role, online=args.online)
    if op in {"backup", "restore"}:
        return archive(role, op, args.snapshot, args.checkpoint)
    if op == "reconcile":
        return reconcile(role)
    if op == "grant-policy":
        with locked(role.home):
            wait_idle(role)
            ids = role.transport()
            receipt = role.install_policy_grant(record(args.policy_file), ids)
        return {"status": "configured", **receipt}
    if op == "revoke-policy":
        with locked(role.home):
            wait_idle(role)
            role.revoke_policy_grant(args.policy_id)
        return {"status": "configured", "revoked_policy": args.policy_id}
    interrupted = threading.Event()
    for sig in (signal.SIGINT, signal.SIGTERM):
        signal.signal(sig, lambda *_: interrupted.set())
    if op == "start":
        enable(role, args.foreground, interrupted.is_set)
        if not args.foreground:
            return {"status": "timer_enabled"}
    if op == "tick":
        return cycle(role, interrupted.is_set)
    active = connected(role)
    check(active.get("mode") == "foreground", "foreground_not_enabled")
    # Supervisord can invoke 'run' on boot. An explicit stop wins over restarts.
    while not interrupted.is_set() and connected(role) == active:
        result = cycle(load(args.home), interrupted.is_set)
        delay = max(1, min(15, result.get("next_attempt", 0) - int(time.time())))
        for _ in range(delay):
            if interrupted.wait(1) or connected(role) != active:
                break
    return {"status": "stopped"}


def main():
    os.umask(0o077)
    try:
        args = arguments().parse_args()
        result = execute(args)
    except Blocked as reason:
        result = {"status": "blocked", "reason": str(reason)}
    except (
        AttributeError,
        ValueError,
        KeyError,
        TypeError,
        IndexError,
        RuntimeError,
        ArithmeticError,
        ConfigError,
        sqlite3.Error,
        OSError,
        subprocess.SubprocessError,
    ):
        result = {"status": "blocked", "reason": "check_configuration_or_transport"}
    print(json.dumps(result, sort_keys=True))
    return 2 if result["status"] == "blocked" else 0


if __name__ == "__main__":
    raise SystemExit(main())
