"""Run one existing research worker under systemd, with an isolated local profile."""

from configparser import ConfigParser, Error as ConfigError
from dataclasses import replace
from io import StringIO
import json
import os
from pathlib import Path
import signal
import subprocess
import sys
import tempfile
import threading

DIRECTORY = Path(__file__).resolve().parent
sys.path.insert(0, str(DIRECTORY))
from research_cycle import connected, valid_grants, wait_idle
from research_service import arguments, execute, report
from research_service_config import (
    Blocked,
    KEY,
    check,
    decode,
    flush,
    initialize,
    load,
    locked,
    private,
    read,
    record,
    save,
)

ROOT = Path(os.environ.get("FERTILE_ROOT", "/var/lib/fertile"))
HOME = ROOT / "worker"
RCLONE = ROOT / "tools/research" / DIRECTORY.parent.name / "bin/rclone"


def options(*args):
    return arguments().parse_args([*args, "--home", str(HOME)])


def worker(*, verify=True):
    role = load(HOME, verify=verify)
    check(
        role.role == "worker"
        and role.offline_host
        and not role.release
        and role.root == HOME / "state"
        and role.grants == HOME / "grants"
        and role.drive == HOME / "rclone.conf"
        and role.policy == HOME / "policy.json"
        and (not verify or role.rclone == RCLONE),
        "not_offline_worker",
    )
    role.locations()
    return role


def prepare(previous):
    profile = HOME / "profile.json"
    if not os.path.lexists(profile) or (HOME / "initializing.json").exists():
        initialize(options("init", "--mode", "research", "--offline-host", "--rclone", str(RCLONE)))
    with locked(HOME):
        role = worker(verify=False)
        wait_idle(role)
        target = replace(role, rclone=RCLONE)
        target.validate()
        new = target.identity()
        current = record(profile)
        if current["installation"] != new or role.rclone != RCLONE:
            # Only the previous, already verified worker can supply its pin.
            # Do not reset policy, costs, leases, grants or the volume marker.
            check(previous and current["installation"] == previous, "installation_changed")
            check(not (HOME / "backup.json").exists(), "backup_in_progress")
            save(profile, dict(current, installation=new, profile=target.fields()))
        worker()


def write_private(target, payload):
    private(target.parent, directory=True)
    with tempfile.NamedTemporaryFile(dir=target.parent, delete=False) as temp:
        temp.write(payload)
        temp.flush()
        os.fsync(temp.fileno())
    Path(temp.name).replace(target)
    flush(target.parent)


def configure(role, data):
    """Accept exported credentials, local per-request grants, or one-time policy grants."""
    check(
        isinstance(data, dict)
        and {"drive", "grants"}
        <= data.keys()
        <= {"drive", "grants", "policy_grant", "revoke_policy"},
        "setup_input",
    )
    with locked(role.home), tempfile.TemporaryDirectory(dir=role.home) as tmp:
        wait_idle(role)
        stage = Path(tmp)
        incoming = data["drive"]
        revoke_id = data.get("revoke_policy")
        if revoke_id is not None:
            # Revocation must work even when the Drive credential is unavailable.
            check(
                incoming is None and not data["grants"] and data.get("policy_grant") is None,
                "setup_input",
            )
            role.revoke_policy_grant(revoke_id)
            return
        drive = role.drive
        if incoming is not None:
            check(isinstance(incoming, str) and len(incoming) <= 65536, "drive_config")
            parsed = ConfigParser(interpolation=None, empty_lines_in_values=False)
            parsed.read_string(incoming)
            # Do not forward comments, hidden directives or another tool's parser syntax.
            check(
                all(
                    value.isascii() and value.isprintable()
                    for section in parsed.sections()
                    for value in parsed[section].values()
                ),
                "drive_config",
            )
            output = StringIO()
            parsed.write(output)
            drive = stage / "rclone.conf"
            write_private(drive, output.getvalue().encode())
        grants = stage / "grants"
        grants.mkdir(mode=0o700)
        candidate = replace(role, drive=drive, grants=grants)
        ids = candidate.transport()
        if role.drive.exists() and drive != role.drive:
            check(role.transport() == ids, "drive_changed")
        supplied = data["grants"]
        check(isinstance(supplied, dict) and len(supplied) <= 64, "grant_inventory")
        check(len(set(role.manual_approvals()) | set(supplied)) <= 64, "grant_inventory")
        for key, text in supplied.items():
            check(KEY.fullmatch(key) and isinstance(text, str), "grant_digest")
            save(grants / (key + ".json"), decode(text))
            candidate.approve(key, ids)
        policy_raw = data.get("policy_grant")
        if policy_raw is not None:
            check(isinstance(policy_raw, str) and len(policy_raw) <= 65536, "grant_binding")
            parsed_policy = decode(policy_raw)
            check(isinstance(parsed_policy, dict), "grant_binding")
            role.install_policy_grant(parsed_policy, ids)
        if drive != role.drive:
            write_private(role.drive, read(drive))
        for key in supplied:
            save(role.grants / (key + ".json"), record(grants / (key + ".json")))


def _capabilities_available(role) -> bool:
    return (role.library / "fertile_finance/runtime/research/gpu_capabilities.py").is_file()


def probe_capabilities(role, *, run_selfcheck: bool = False) -> dict | None:
    if not _capabilities_available(role):
        return None
    from importlib import import_module

    lib_str = str(role.library)
    if lib_str not in sys.path:
        sys.path.insert(0, lib_str)
    ledger_db = role.policy_ledger_db if role.policy_ledger_db.is_file() else None
    with tempfile.TemporaryDirectory(prefix="node-cap-", dir=role.home) as scratch:
        scratch_dir = Path(scratch).resolve()
        grant_path = None
        if role.drive.exists():
            ids = role.transport()
            policies = role.active_policy_grants(ids)
            if policies:
                # The probe accepts a private JSON file, not just a ledger handle.
                grant_path = scratch_dir / "policy-grant.json"
                save(grant_path, policies[0].to_dict())
            else:
                for key in role.manual_approvals():
                    try:
                        grant_path, _ = role.approve(key, ids)
                    except (Blocked, ValueError, TypeError, OSError):
                        continue
                    break
        if (
            run_selfcheck
            and (role.library / "fertile_finance/runtime/research/node_selfcheck.py").is_file()
        ):
            sc_mod = import_module("fertile_finance.runtime.research.node_selfcheck")
            suite = sc_mod.run_node_selfcheck(
                scratch_dir,
                node_id="research-node-24h",
                grant_path=grant_path,
                ledger_db_path=ledger_db,
                publish_manifest_to_output=False,
            )
            check(suite.all_passed, "selfcheck_failed")
            cap_dict = suite.capability_manifest.to_dict()
        else:
            gc_mod = import_module("fertile_finance.runtime.research.gpu_capabilities")
            manifest = gc_mod.probe_gpu_capabilities(
                scratch_dir,
                node_id="research-node-24h",
                grant_path=grant_path,
                ledger_db_path=ledger_db,
            )
            cap_dict = manifest.to_dict()
    return cap_dict


def state(role, *, run_selfcheck=False, probe=True):
    result: dict[str, object] = report(role)
    if not role.drive.exists():
        result = {"role": "worker", "status": "waiting_drive"}
    elif not connected(role):
        try:
            valid_grants(role, role.transport())
        except Blocked as reason:
            if str(reason) not in ("grant_expired", "missing_grant"):
                raise
            result = {"role": "worker", "status": "waiting_grant"}
    if probe:
        caps = probe_capabilities(role, run_selfcheck=run_selfcheck)
        if caps is not None:
            result["capabilities"] = caps
    return result


def run(role):
    interrupted = threading.Event()
    for sig in (signal.SIGTERM, signal.SIGINT):
        signal.signal(sig, lambda *_: interrupted.set())
    previous = None
    while not interrupted.is_set():
        phase = state(role, probe=False)["status"]
        if phase != previous:
            print(json.dumps({"status": phase}), flush=True)
            previous = phase
        if phase in ("waiting_drive", "waiting_grant"):
            interrupted.wait(15)
            continue
        # The existing service still qualifies both routes, checks each grant,
        # serializes attempts and applies its own retry/backoff and stop rules.
        if connected(role):
            execute(options("run"))
        elif not (HOME / "enabled.json").exists():
            try:
                valid_grants(role, role.transport())
            except Blocked as reason:
                if str(reason) not in ("grant_expired", "missing_grant"):
                    raise
                interrupted.wait(15)
                continue
            execute(options("start", "--foreground"))
        else:
            interrupted.wait(15)
            continue
        break


def main(action, *args):
    os.umask(0o077)
    check(os.getuid() != 0 and ROOT.resolve() == ROOT, "unsafe_owner_or_permissions")
    if action == "prepare":
        prepare(args[0] if args else "")
        return
    role = worker()
    if action == "pin":
        print(record(HOME / "profile.json")["installation"])
    elif action == "run":
        run(role)
    elif action == "status":
        print(json.dumps(state(role), sort_keys=True))
    elif action == "configure":
        configure(role, decode(sys.stdin.buffer.read(9 * 1024 * 1024)))
        print(json.dumps(state(role), sort_keys=True))
    elif action in ("check", "doctor"):
        sys.path.insert(0, str(role.library))
        from research_bridge import check_runtime

        check_runtime(role)
        if action == "doctor" and role.drive.exists():
            ids = role.transport()
            if role.access_keys(ids):
                valid_grants(role, ids)
        print(json.dumps(state(role, run_selfcheck=action == "doctor"), sort_keys=True))
    else:
        raise Blocked("unsupported_action")


if __name__ == "__main__":
    try:
        main(*sys.argv[1:])
    except Blocked as reason:
        sys.exit(f"research: {reason}")
    except (
        ValueError,
        KeyError,
        TypeError,
        RuntimeError,
        ConfigError,
        OSError,
        subprocess.SubprocessError,
    ):
        sys.exit("research: check_configuration_or_transport")
