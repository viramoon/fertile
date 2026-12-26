"""A finite turn of one research role. Reuse the pinned commands and their ledgers."""

from collections import Counter
from configparser import Error as ConfigError
from functools import partial
from pathlib import Path
import os
import sqlite3
import subprocess
import sys
import tempfile
import time

import research
import research_process
from research_account import recover_confirmed
from research_service_config import (
    Blocked,
    KEY,
    check,
    decode,
    digest,
    encode,
    locked,
    private,
    record,
    save,
)
from research_signals import admission, authorization, observe, sample


def stored(path, fallback):
    try:
        return record(path)
    except FileNotFoundError:
        return fallback


def connection(role, ids):
    return digest(encode([role.role, ids]))


def connected(role):
    value = stored(role.home / "enabled.json", {})
    return value if value.get("enabled") is True else {}


def wait_idle(role):
    # The lock belongs to the guardian until the whole operation group has
    # exited. Never announce a successful stop while a transfer remains alive.
    deadline = time.monotonic() + 15
    while True:
        try:
            with locked(role.home / "active"):
                return
        except Blocked:
            check(time.monotonic() < deadline, "shutdown_pending")
            time.sleep(0.1)


def pending_controls(receipt):
    if receipt == {"stops": "synchronized"}:
        return 0
    check(
        type(receipt) is dict
        and set(receipt) == {"stops", "pending"}
        and receipt["stops"] == "requires_publication"
        and type(receipt["pending"]) is int
        and receipt["pending"] > 0,
        "stop_unconfirmed",
    )
    return receipt["pending"]


def invoke(
    role,
    command,
    *,
    timeout,
    stop,
    heartbeat=None,
    interval=10,
    authorize=None,
    account=False,
    control_scan=False,
):
    argv, env = command
    due = time.monotonic() + interval
    deadline = time.monotonic() + timeout
    with tempfile.TemporaryFile(dir=role.home) as output:
        with locked(role.home / "active", shared=True) as activity:
            expected = research_process.generation(role.home)
            check(not stop(), "stopping")
            until = authorize() if authorize else 0
            child = subprocess.Popen(
                [
                    sys.executable,
                    "-I",
                    "-B",
                    "-S",
                    research_process.__file__,
                    expected,
                    str(until),
                    "account" if account else "read",
                    str(int(time.time() + deadline - time.monotonic())),
                    *argv,
                ],
                env=env,
                cwd=role.home,
                stdin=subprocess.PIPE,
                stdout=output,
                stderr=subprocess.DEVNULL,
                start_new_session=True,
                pass_fds=(activity,),
            )
        try:
            while True:
                remaining = deadline - time.monotonic()
                check(remaining > 0, "operation_timeout")
                try:
                    child.wait(timeout=min(0.5, remaining))
                    break
                except subprocess.TimeoutExpired:
                    check(not stop(), "stopping")
                    if heartbeat and (
                        time.monotonic() >= due or (until and until - time.time() < 2)
                    ):
                        try:
                            heartbeat()
                        except (Blocked, OSError, subprocess.SubprocessError):
                            if authorize:
                                authorize()
                                check(time.time() < until - 0.1, "signals_stale")
                            raise
                        due = time.monotonic() + interval
                    if authorize:
                        refreshed = authorize()
                        if refreshed != until and child.stdin is not None:
                            check(time.time() < until, "signals_stale")
                            os.write(child.stdin.fileno(), refreshed.to_bytes(8, "big"))
                            until = refreshed
        finally:
            # EOF is also delivered on SIGKILL or abrupt scheduler shutdown.
            if child.stdin is not None:
                child.stdin.close()
            child.wait(timeout=8)
        check(not stop(), "stopping")
        check(child.returncode != research_process.EXPIRED, "signals_stale")
        if authorize:
            authorize()
            check(time.time() < until, "signals_stale")
        check(output.tell() <= 4 * 1024**2, "oversized_response")
        output.seek(0)
        raw = output.read()
        check(raw, "transport_or_inputs")
        data = decode(raw)
        check(type(data) is dict, "runtime_contract")
        # Exit 1 usually means an incomplete operation. Only the publisher's
        # unscoped scan can hand mixed controls to ordinary authorized turns.
        if control_scan:
            expected_exit = 1 if pending_controls(data) else 0
            check(child.returncode == expected_exit, "stop_unconfirmed")
        else:
            check(data.get("stops") != "requires_publication", "stop_unconfirmed")
        if child.returncode not in (0, 1):
            # Only pass through bounded reason codes from our own bridge.
            code = data.get("blocked")
            if code in {
                "calendar_unavailable",
                "incompatible_runtime",
                "restart_required",
                "sample_cadence",
                "rclone_copyid",
                "drive_probe",
                "permission",
                "drive_changed",
                "signals_missing",
                "signals_stale",
                "signals_schema",
                "grant_expired",
                "missing_grant",
                "drive_root",
                "registry_mismatch",
                "registry_missing",
                "publication_missing",
                "projection_conflict",
                "control_changed",
                "exposure_conflict",
                "history_grant_missing",
                "audit_conflict",
                "control_conflict",
                "review_required",
                "missing_publication",
                "stopped",
                "bridge_inputs",
                "account_changed",
                "account_missing",
                "account_unsealed",
            }:
                raise Blocked(code)
            raise Blocked("transport_or_inputs")
        return data


def bridge(role, op, key="", stop=lambda: False):
    argv = [
        role.python,
        "-I",
        "-B",
        Path(__file__).with_name("research_bridge.py"),
        op,
        role.home,
        key,
    ]
    env = {
        "PATH": str(role.rclone.parent),
        "LANG": "C.UTF-8",
        "OPENBLAS_NUM_THREADS": "1",
        "OMP_NUM_THREADS": "1",
    }
    authorize = None
    if op in {"read", "connect", "projection", "reconcile", "recovery-permission"}:
        keys = [key] if key else role.approvals()
        ids = role.transport()

        authorize = partial(authorization, role, keys, ids, work=op == "projection")
        authorize()

    return invoke(role, (argv, env), timeout=360, stop=stop, authorize=authorize)


def finance(role, op, *args, stop, heartbeat=None):
    control_scan = (
        role.role == "publisher"
        and op == "sync"
        and args == ("--registry", role.registry, "--stops-only")
    )
    flags = ["--release", str(role.release)] if role.release else []
    if op in research.TRANSFER_OPS:
        flags.extend(["--rclone", str(role.rclone)])
        args = ("--root", role.root, "--drive-config", role.drive, *args)
    cmd = research.command([*flags, op, *map(str, args)])
    timeout = 180
    interval = 10
    if heartbeat:
        policy = record(role.policy)
        timeout = min(1800, policy["attempt_seconds"]) + 300
        interval = max(1, min(10, policy["max_sample_age"] // 3))
    authorize = None
    if op in research.TRANSFER_OPS and "--request" in args:
        key = args[args.index("--request") + 1]
        ids = role.transport()

        authorize = partial(authorization, role, [key], ids, work=op != "inspect")

    account = op in {"worker", "sync"} and role.role in {"worker", "evaluator"}
    if account:
        role.account(runtime=True)
    return invoke(
        role,
        cmd,
        timeout=timeout,
        stop=stop,
        heartbeat=heartbeat,
        interval=interval,
        authorize=authorize,
        account=account,
        control_scan=control_scan,
    )


def qualify(role, online=False, *, write=False, stop=lambda: False, expected_key=None):
    recover_confirmed(role)
    role.locations()
    bridge(role, "runtime", stop=stop)
    ids = role.transport()
    approved, blocked = valid_grants(role, ids)
    check(expected_key is None or approved[0] == expected_key, "grant_binding")
    veto = None
    if role.role != "observer":
        veto = admission(role, sample(role, approved[0], ids))
    if online:
        bridge(role, "connect" if write else "read", approved[0], stop)
        check(ids == role.transport(), "drive_changed")
    return {
        "status": "ready",
        "approved": len(approved),
        "blocked": dict(blocked),
        "work_deferred": veto,
        "online": online,
    }


def valid_grants(role, ids):
    approved = []
    blocked = Counter()
    for key in role.approvals():
        try:
            role.approve(key, ids)
            approved.append(key)
        except Blocked as reason:
            blocked[str(reason)] += 1
        except (ValueError, TypeError, OSError):
            blocked["grant_invalid"] += 1
    check(approved, next(iter(blocked), "missing_grant"))
    return approved, blocked


def scopes(role, ids, keys, plans):
    allowed = {}
    denied = Counter()
    for key in keys:
        try:
            path, grant = role.approve(key, ids)
            if plans:
                plan = decode(plans[key]["plan"]["canonical"])
                check(
                    grant["snapshot"] == plan["snapshot"]
                    and grant["expires_at"] >= plan["expires_at"],
                    "grant_binding",
                )
            allowed[key] = path
        except Blocked as reason:
            denied[str(reason)] += 1
        except (KeyError, ValueError, TypeError, OSError):
            denied["grant_invalid"] += 1
    return allowed, denied


def waiting(root):
    path = root / "charges.sqlite"
    if not path.exists():
        return 0
    private(path)
    with sqlite3.connect(path.as_uri() + "?mode=ro", uri=True, timeout=1) as db:
        db.execute("PRAGMA trusted_schema=OFF")
        items = db.execute("SELECT count(*) FROM outbox WHERE sent=0").fetchone()[0]
    db.close()
    return items


def publication(role, key, options, stop, refresh):
    if role.replica:
        bridge(role, "projection", key, stop)
    with locked(role.coordination or role.projection / "research-v2"):
        flags = []
        if role.role == "evaluator":
            flags = ["--verify", "--verify-existing"]
            if role.observe_only:
                flags.append("--observe-only")
        end = int(time.time()) // 3600 * 3600
        receipt = finance(
            role,
            "sync",
            "--start",
            end - 7 * 86400,
            "--end",
            end,
            "--registry",
            role.projection,
            "--cadence",
            15,
            *options,
            *flags,
            stop=stop,
            heartbeat=refresh,
        )
    check(set(receipt["studies"]) == {key}, "registry_mismatch")
    result = receipt["studies"][key]
    check(type(result) is str, "runtime_contract")
    if result in {
        "permission",
        "conflict",
        "review",
        "verification_deferred",
        "blocked",
        "restart_required",
    }:
        raise Blocked(result)
    check(
        result in {"complete", "queued", "running", "paused", "cancelled", "expired"},
        "runtime_contract",
    )
    if role.role == "evaluator":
        check(result == "complete", "missing_final_receipt")
    return result


def worker_outcome(response):
    # Exactly one --request with --steps 1. Never relay unrecognized worker
    # text, and never mistake a failed lease with a pending write for success.
    counts = response.get("outcomes")
    waits = response.get("waiting", {})
    check(
        type(counts) is dict
        and len(counts) == 1
        and type(waits) is dict
        and len(waits) <= 1
        and all(type(n) is int and n == 1 for n in (*counts.values(), *waits.values())),
        "worker_interrupted",
    )
    outcome = next(iter(counts))
    reason = next(iter(waits), "publication_missing")
    if outcome == "accepted":
        check(not waits, "worker_interrupted")
        return "accepted"
    if outcome in {"idle", "failed", "pending"} and reason == "restart_required":
        raise Blocked("restart_required")
    if outcome in {"failed", "pending"} and reason == "unresolved_mean":
        raise Blocked("unresolved_mean")
    check(outcome == "idle", "worker_interrupted")
    if reason in {
        "budget",
        "incompatible",
        "permission",
        "offline",
        "conflict",
        "review",
        "blocked",
        "stale",
        "pressure",
        "protection",
        "input",
        "load",
        "disk",
        "observing",
        "policy_changed",
        "accelerator",
        "publication_missing",
    }:
        raise Blocked(reason)
    check(
        reason
        in {
            "candidate",
            "holdout",
            "queued",
            "running",
            "paused",
            "cancelled",
            "expired",
            "complete",
        },
        "worker_interrupted",
    )
    return "complete" if reason == "complete" else "idle"


def turn(role, key, path, ids, stop):
    options = ["--request", key, "--grant", path]
    if role.role == "observer":
        data = finance(role, "inspect", "--brief", *options, stop=stop)
        check(
            len(data["items"]) == 1
            and data["items"][0]["digest"] == key
            and data["items"][0].get("summary"),
            "summary_missing",
        )
        save(role.root / f"inspection-{key}.json", data["items"][0]["summary"])
        return "observed"

    def measure():
        check(ids == role.transport(), "drive_changed")
        sample = observe(role, key, ids)
        finance(
            role,
            "measure",
            "--root",
            role.root,
            "--signals",
            sample,
            "--policy",
            role.policy,
            stop=stop,
        )
        current = record(role.root / "sample.json")
        veto = admission(role, current)
        if veto:
            raise Blocked(veto)

    measure()
    decision = bridge(role, "gate", stop=stop)
    policy = record(role.policy)
    age = policy["max_sample_age"]
    count = policy["healthy_samples"]
    check(5 <= age <= 900 and 2 * (count - 1) < age, "sample_cadence")
    # A short freshness window may not span enough timer turns. Gather further
    # observations within this bounded turn. Finance rejects reused timestamps.
    deadline = time.monotonic() + min(age, 2 * count)
    while (
        decision.get("reason") == "observing" and age < count * 20 and time.monotonic() < deadline
    ):
        check(not stop(), "stopping")
        time.sleep(0.5)
        measure()
        decision = bridge(role, "gate", stop=stop)
    if decision["action"] != "accept":
        reason = decision.get("reason")
        if reason in {
            "pressure",
            "protection",
            "observing",
            "load",
            "permission",
            "stale",
            "disk",
            "policy_changed",
        }:
            raise Blocked(reason)
        raise Blocked("resources")
    options.extend(["--policy", role.policy, "--health", role.root / "sample.json"])
    if role.source:
        options.extend(["--source", role.source])
    if role.role == "publisher":
        return publication(role, key, options, stop, measure)
    evaluator = role.role == "evaluator"
    response = finance(
        role,
        "worker",
        *options,
        "--steps",
        "1",
        "--phase",
        "holdout" if evaluator else "candidate",
        stop=stop,
        heartbeat=measure,
    )
    outcome = worker_outcome(response)
    if outcome == "idle" or (not evaluator and outcome == "complete"):
        return "idle"
    if evaluator:
        # Recover a crash between the final receipt and the independently verified
        # projection. Verification never leases a candidate or publishes controls.
        measure()
        return publication(role, key, options, stop, measure)
    return "accepted"


def _sync_policy_derived_grants(role, ids):
    """Derive request-bound study-grant.v2 receipts from active PolicyGrantV1 policies."""
    policies = role.active_policy_grants(ids)
    if not policies or role.role != "worker":
        return
    from importlib import import_module

    lib_str = str(role.library)
    if lib_str not in sys.path:
        sys.path.insert(0, lib_str)
    try:
        ex_mod = import_module("fertile_finance.runtime.research.exchange")
        st_mod = import_module("fertile_finance.runtime.research.storage")
        pol_mod = import_module("fertile_finance.runtime.research.policy_grant")
    except ImportError:
        return
    state = st_mod.Local(role.root)
    old_path = os.environ.get("PATH")
    os.environ["PATH"] = str(role.rclone.parent)
    try:
        ex = ex_mod.Exchange.connect(state, role.drive, None)
        manifests = ex.manifests(isolate=True)
    except Exception:
        return
    finally:
        if old_path is None:
            os.environ.pop("PATH", None)
        else:
            os.environ["PATH"] = old_path

    role.derived_grants_dir.mkdir(mode=0o700, exist_ok=True)
    private(role.derived_grants_dir, directory=True)
    now = int(time.time())
    ledger = pol_mod.PolicyGrantLedger(role.policy_ledger_db)
    try:
        for req_key, manifest in sorted(manifests.items()):
            if (role.grants / f"{req_key}.json").exists() or (
                role.derived_grants_dir / f"{req_key}.json"
            ).exists():
                continue
            for policy in policies:
                res = ledger.evaluate_and_derive(
                    policy,
                    manifest.request,
                    purpose="research",
                    now_ts=now,
                )
                if res.approved and res.derived_grant_v2 is not None:
                    save(role.derived_grants_dir / f"{req_key}.json", res.derived_grant_v2)
                    break
    finally:
        ledger.close()


def select(role, ids, state, stop):
    plans = {}
    if role.role == "publisher":
        inbox = role.registry / "research-v2"
        if not (inbox / "requests.sqlite").exists():
            check(not state.get("registered"), "registry_missing")
            return None
        # Stop-only writes are serialized by this publisher's turn and Finance
        # root. They never wait for another role's projection or summary lock.
        receipt = finance(role, "sync", "--registry", role.registry, "--stops-only", stop=stop)
        pending_count = pending_controls(receipt)
        if not pending_count:
            state.update(last_controls=int(time.time()), pending_controls=0)
        view = finance(role, "list", role.registry, stop=stop)
        for entry in view["items"]:
            key = entry["plan"]["digest"]
            check(KEY.fullmatch(key) and key not in plans, "registry_mismatch")
            plans[key] = entry
        check(pending_count <= len(plans), "stop_unconfirmed")
        if pending_count:
            state["pending_controls"] = pending_count
        state["registered"] = len(plans)
    role.locations()
    if role.role != "publisher" and role.policy_ledger_db.is_file():
        _sync_policy_derived_grants(role, ids)
    keys = sorted(plans) if role.role == "publisher" else role.request_approvals()
    allowed, denied = scopes(role, ids, keys, plans)
    active_policies = [] if role.role == "publisher" else role.active_policy_grants(ids)
    state.update(approved=len(allowed) + len(active_policies), denied=dict(denied))
    if not keys and role.role == "publisher":
        return None
    if not allowed and active_policies and not denied:
        return "idle"
    check(allowed, next(iter(denied), "missing_grant"))
    queue = role.home / "queue.json"
    private_state = stored(queue, {})
    cursor = private_state.get("cursor", "")
    # Advance before dispatch. A single poisoned or interrupted plan must not
    # monopolize the host. Preserve per-request retry deadlines across restarts.
    order = [*sorted(k for k in allowed if k > cursor), *sorted(k for k in allowed if k <= cursor)]
    pending = {k: v for k, v in private_state.get("pending", {}).items() if k in allowed}
    now = int(time.time())
    ready = [k for k in order if not now < pending.get(k, {}).get("next", 0) <= now + 900]
    if not ready:
        state["next_attempt"] = min(v["next"] for v in pending.values())
        return "waiting"
    key = ready[0]
    failures = min(8, pending.get(key, {}).get("failures", 0) + 1)
    pending[key] = {"failures": failures, "next": now + min(900, 15 * 2 ** (failures - 1))}
    save(queue, {"cursor": key, "pending": pending})
    try:
        try:
            result = turn(role, key, allowed[key], ids, stop)
        except Blocked as reason:
            if str(reason) != "observing":
                raise
            result = "warming"
        delay = (
            60
            if result in {"idle", "observed", "complete", "expired", "paused", "cancelled"}
            else 15
        )
        pending[key] = {"failures": 0, "next": int(time.time()) + delay}
        save(queue, {"cursor": key, "pending": pending})
        return result
    finally:
        state["next_attempt"] = max(
            int(time.time()) + 15, min(pending.get(k, {}).get("next", 0) for k in allowed)
        )


def cycle(role, interrupted=lambda: False):
    status = role.home / "status.json"
    with locked(role.home):
        enabled = connected(role)
        if not enabled:
            return {"status": "disabled"}
        wait_idle(role)
        state = stored(status, {})
        now = int(time.time())

        def stopped():
            return interrupted() or connected(role) != enabled

        if state.get("retry_after", 0) > now and state.get("attempted", 0) <= now:
            return state
        state.update(attempted=now, status="running", next_attempt=now + 15)
        save(status, state)
        try:
            check(not (role.home / "recovery.json").exists(), "reconciliation_required")
            recover_confirmed(role, home_locked=True)
            ids = role.transport()
            check(connection(role, ids) == enabled["exchange"], "drive_changed")
            # Stops do not require usable grants, approval, healthy inputs or a
            # functioning weekly report. Check the root and the inbox first.
            role.locations(stops=role.role == "publisher")
            result = select(role, ids, state, stopped)
            state.update(failures=0, retry_after=0)
            if result == "waiting":
                state["status"] = "waiting"
            elif result == "warming":
                state.update(status="warming", reason="observing")
            else:
                state.update(status=result or "empty", reason=None, last_success=int(time.time()))
                if not result:
                    state["next_attempt"] = now + 60
        except (
            Blocked,
            ConfigError,
            OSError,
            RuntimeError,
            ValueError,
            KeyError,
            TypeError,
            sqlite3.Error,
            subprocess.SubprocessError,
        ) as err:
            failures = min(8, state.get("failures", 0) + 1)
            reason = str(err) if isinstance(err, Blocked) else "check_configuration_or_transport"
            retry = int(time.time()) + min(900, 15 * 2 ** (failures - 1))
            if role.role == "publisher" or (state.get("approved", 0) > 1):
                retry = int(time.time()) + 15
            state.update(
                status="blocked",
                reason=reason,
                failures=failures,
                retry_after=retry,
                next_attempt=retry,
            )
        try:
            state["outbox"] = waiting(role.root)
            health = stored(role.root / "sample.json", {})
            state["observed"] = health.get("observed")
            state["feed_age_ms"] = health.get("feed_age_ms")
        except (OSError, ValueError, Blocked, sqlite3.Error):
            state["outbox"] = None
        save(status, state)
        return state
