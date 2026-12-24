"""Exercise the opt-in service with packaged engines and a process-isolated synthetic remote."""

import argparse
from contextlib import closing
from dataclasses import asdict, replace
import hashlib
import json
import os
from pathlib import Path
import shutil
import sqlite3
import subprocess
import sys
import tempfile
import time

ROOT = Path(__file__).resolve().parents[1]
PUBLIC_STATES = (
    "blocked disabled starting stopped idle accepted observed ready configured reconciled "
    "complete running warming waiting empty"
).split()
PUBLIC_REASONS = (
    "drive_probe drive_changed drive_root drive_scope busy account_changed account_unsealed "
    "account_missing checkpoint_mismatch permission protection transport_or_inputs signals_stale "
    "signals_missing grant_expired missing_grant restart_required check_configuration_or_transport "
    "observing runtime_contract unresolved_mean shutdown_pending reconciliation_required"
).split()


def public_codes(value):
    """Only known service codes may appear in the shared test log."""
    if not isinstance(value, dict):
        return "response=invalid"
    status = value.get("status")
    if status not in PUBLIC_STATES:
        status = "unknown"
    reason = value.get("reason")
    if reason is None:
        reason = "none"
    elif reason not in PUBLIC_REASONS:
        reason = "unknown"
    return f"status={status} reason={reason}"


def exit_summary(code, stdout, stderr):
    if not stdout:
        result = "response=empty"
    elif len(stdout) > 65536:
        result = "response=oversized"
    else:
        try:
            result = public_codes(json.loads(stdout))
        except (ValueError, RecursionError):
            result = "response=invalid"
    return f"rc={code} stdout_bytes={len(stdout)} stderr_bytes={len(stderr)} {result}"


def checked_reply(role, op, code, stdout, stderr, expected=0):
    if code == expected and not stderr:
        try:
            reply = json.loads(stdout)
        except (ValueError, RecursionError):
            pass
        else:
            if isinstance(reply, dict):
                return reply
    summary = exit_summary(code, stdout, stderr)
    raise AssertionError(f"service command failed {role} {op} {summary}")


def require(condition, reason):
    if not condition:
        raise AssertionError(reason)


def wait_for(predicate, seconds, description):
    until = time.monotonic() + seconds
    while time.monotonic() < until:
        if predicate():
            return
        time.sleep(0.5)
    raise AssertionError(description)


def read(path):
    return json.loads(path.read_bytes()) if path.exists() else {}


def exercise(release, base, entry, *, paused_backup=False):
    sys.path.insert(0, str(release / "finance/python"))
    from fertile_finance.core.research_plan import encode
    from fertile_finance.core.study_request import example
    from fertile_finance.runtime.research.publish import prepare
    from fertile_finance.runtime.research.resources import fixture_policy
    from fertile_finance.runtime.research.storage import Local

    source = Local(base / "development")
    final = Local(base / "holdout")
    inbox = Local(base / "registry")
    remote = Local(base / "synthetic")
    (remote.root / "synthetic-only").touch()
    (remote.root / "interrupt-once").touch()
    rclone = remote.root / "rclone"
    shutil.copy(ROOT / "tests/research_test_remote.py", rclone)
    rclone.chmod(0o700)
    inputs = Local(remote.root / "exampleInput")
    outputs = Local(remote.root / "exampleOutput")
    coordination = Local(base / "shared-lock")
    roles = {
        "publisher": ["publish", "report"],
        "worker-crash": ["research"],
        "worker-expiry": ["research"],
        "worker-spare": ["research"],
        "worker-one": ["research"],
        "worker-two": ["research"],
        "evaluator": ["publish", "report", "research", "holdout"],
        "observer": ["report"],
    }
    # Exercise the protected-input path without using real inputs or a cloud account.
    spec = example(int(time.time()) + 3600)
    data = prepare(expires_at=spec.expires_at)
    plan = replace(data.plan, source="parquet", price_basis="unadjusted")
    spec = replace(spec, snapshot=plan.key)
    source.put(f"plan-{plan.key}.json", encode(asdict(plan)))
    source.put(f"part-{plan.study}.bin", data.study)
    hidden = f"part-{plan.holdout}.bin"
    final.put(hidden, data.holdout)
    env = {
        "LANG": "C.UTF-8",
        "PATH": os.defpath,
        "OTHER_TOKEN": "synthetic",
        "FERTILE_DATA_ROOT": "forbidden",
        "IB_ACCOUNT_MODE": "forbidden",
    }
    shared = {"worker-one", "worker-expiry"}

    def registry(op, body=None):
        return json.loads(
            subprocess.check_output(
                [release / "bin/finance-api", "research", op, inbox.root],
                input=encode(body) if body else b"",
                cwd=base,
                env=env,
                timeout=15,
            )
        )

    first = registry("register", {"content": encode(asdict(spec)).decode()})
    require(first["plan"]["digest"] == spec.key, "registry identity")

    def service(role, op, *options, expected=0):
        argv = [sys.executable, "-I", "-B", entry, op, "--home", base / role, *options]
        child_env = env
        if role in shared:
            child_env = {
                **env,
                "FERTILE_PROFILE": "production",
                "FERTILE_RESEARCH_ROOT": "forbidden",
                "FINANCE_RESEARCH_DRIVE_CONFIG": "forbidden",
                "RCLONE_CONFIG": "forbidden",
            }
        if op == "start" and expected == 0:
            return subprocess.Popen(
                argv, cwd=base, env=child_env, stdout=subprocess.PIPE, stderr=subprocess.PIPE
            )
        result = subprocess.run(argv, capture_output=True, cwd=base, env=child_env, timeout=60)
        return checked_reply(role, op, result.returncode, result.stdout, result.stderr, expected)

    def status(role):
        return read(base / role / "status.json")

    def initialize(role):
        kind = role.split("-")[0]
        selector = ["--mode", "research"] if role in shared else ["--role", kind]
        args = [*selector, "--release", release, "--rclone", rclone]
        if role == "publisher":
            args.extend(
                [
                    "--source",
                    source.root,
                    "--registry",
                    inbox.root,
                    "--coordination",
                    coordination.root,
                ]
            )
        if kind == "evaluator":
            args.extend(["--source", final.root, "--replica", "--coordination", coordination.root])
        home = base / role
        if role in shared:
            producer = base / ("monitor" if role == "worker-expiry" else "shared-monitor")
            producer.mkdir(mode=0o700)
            producer.chmod(0o2750)
            args.extend(
                ["--signals", producer / "signals.json", "--signals-owner", str(os.getuid())]
            )
        elif role != "observer":
            args.extend(["--signals", home / "signals.json"])
        configured = service(role, "init", *args)
        require(configured["role"] == kind, "incorrect local role")
        if role in shared:
            profile = read(home / "profile.json")["profile"]
            require(
                profile["role"] == "worker"
                and not profile["offline_host"]
                and not any(
                    profile[key] for key in ("source", "registry", "replica", "coordination")
                )
                and profile["drive"] == str(home / "rclone.conf"),
                "research mode inherited another service",
            )
        policy = replace(
            fixture_policy(),
            max_cpu_bps=10000,
            max_core_bps=10000,
            max_sample_age=900,
            max_io_ms=5000,
        )
        if role == "worker-one":
            policy = replace(policy, attempts=1)
        (home / "policy.json").write_bytes(encode(asdict(policy)))
        (home / "signals.json").write_bytes(
            encode(
                {
                    "schema": "research-signals.v1",
                    "observed": int(time.time()),
                    "clock_error": 0,
                    "user_active": False,
                    "protected": False,
                    "fresh": True,
                    "authorized": True,
                    "backlog": 0,
                    "decision_ms": 0,
                    "feed_age_ms": 0,
                }
            )
        )
        (home / "grants" / (spec.key + ".json")).write_bytes(
            encode(
                {
                    "schema": "study-grant.v2",
                    "request": spec.key,
                    "snapshot": plan.key,
                    "expires_at": spec.expires_at,
                    "input": "exampleInput",
                    "output": "exampleOutput",
                    "purposes": roles[role if role in roles else kind],
                    "derive_non_display": True,
                    "retain_outputs": True,
                    "cross_device": True,
                    "redistribute": False,
                    "cohort": "1" * 64,
                    "sole_evaluator": kind == "evaluator",
                }
            )
        )
        config = ""
        for name, dest in (("research-in", "exampleInput"), ("research-out", "exampleOutput")):
            write = (
                kind == "evaluator"
                or (role == "publisher" and name == "research-in")
                or (role.startswith("worker") and name == "research-out")
            )
            config += f"[{name}]\ntype=drive\nroot_folder_id={dest}\n"
            config += "scope=" + ("drive" if write else "drive.readonly") + "\n"
            config += (
                "token="
                + json.dumps(dict.fromkeys(("access_token", "refresh_token"), "synthetic"))
                + "\n"
            )
        (home / "rclone.conf").write_text(config)
        if role in shared:
            signal = producer / "signals.json"
            signal.write_bytes(
                encode(
                    {
                        **read(home / "signals.json"),
                        "schema": "research-signals.v2",
                        "valid_until": int(time.time()) + 600,
                    }
                )
            )
            signal.chmod(0o640)
        service(role, "doctor", "--online")
        require(service(role, "status")["status"] == "disabled", "opt-in violated")

    for role in roles:
        if role not in {"worker-spare", "worker-expiry", "evaluator"}:
            initialize(role)
    started = {}

    def start(role):
        started[role] = service(role, "start", "--foreground")

    def stop(role):
        service(role, "stop")
        proc = started.pop(role)
        stdout, stderr = proc.communicate(timeout=40)
        result = checked_reply(role, "foreground", proc.returncode, stdout, stderr)
        require(result.get("status") == "stopped", f"stop failed {role} {public_codes(result)}")

    def progress():
        return registry("list")["items"][0].get("progress", {})

    def wait(role, check, seconds, why):
        def condition():
            if started[role].poll() is not None:
                stdout, stderr = started[role].communicate(timeout=3)
                summary = exit_summary(started[role].returncode, stdout, stderr)
                raise AssertionError(f"role exited {role} {why} {summary}")
            return check()

        try:
            wait_for(condition, seconds, why)
        except AssertionError:
            bound = (base / role / "account.json").is_file()
            print(
                "role state", role, why, public_codes(status(role)), f"account={bound}", flush=True
            )
            raise

    def resume_publisher():
        start("publisher")
        wait(
            "publisher",
            lambda: read(base / "publisher/enabled.json").get("enabled"),
            45,
            "publisher activation",
        )

    try:
        start("publisher")
        wait("publisher", lambda: status("publisher").get("status") == "blocked", 90, "lost reply")
        (written,) = inputs.root.glob("v2-release-*")
        first_id, first_bytes = written.stat().st_ino, written.read_bytes()
        require(first_bytes and not (remote.root / "interrupt-once").exists(), "ack fault missed")
        wait("publisher", lambda: progress().get("status") == "queued", 120, "publication recovery")
        require(
            len(list(inputs.root.glob("v2-release-*"))) == 1
            and written.stat().st_ino == first_id
            and written.read_bytes() == first_bytes
            and not (inputs.root / hidden).exists(),
            "publication dependencies or holdout isolation",
        )
        # Starting the isolated evaluator before a candidate exists is normal.
        # There is no projection yet, and reconciliation must not create one.
        initialize("evaluator-early")
        if not paused_backup:
            # An explicitly published bad challenge must still fail the real
            # read-by-ID check. The transfer fixture must never filter it out.
            challenge = outputs.root / ("research-access-" + "0" * 32 + ".json")
            home = base / "evaluator-early"
            for invalid in (b"", b'{"schema":"research-access.v1","challenge":"wrong"}'):
                with challenge.open("xb") as item:
                    item.write(invalid)
                refused = service("evaluator-early", "start", "--foreground", expected=2)
                require(
                    refused.get("reason") == "drive_probe"
                    and challenge.read_bytes() == invalid
                    and not service("evaluator-early", "status")["enabled"]
                    and not (home / "account.json").exists()
                    and not (home / "state/charges.sqlite").exists()
                    and not list(outputs.root.glob("v2-open-*")),
                    "bad challenge admitted or changed",
                )
                challenge.unlink()
        start("evaluator-early")
        wait(
            "evaluator-early",
            lambda: status("evaluator-early").get("status") == "idle",
            90,
            "early evaluator",
        )
        if paused_backup:
            registry(
                "control",
                {"digest": spec.key, "expected_revision": 0, "action": "pause", "value": 0},
            )
            wait(
                "publisher",
                lambda: len(list(inputs.root.glob("v2-control-*"))) == 1,
                90,
                "published pause",
            )
        stop("publisher")
        stop("evaluator-early")
        projection = "projection/research-v2/requests.sqlite"
        require(not (base / "evaluator-early" / projection).exists(), "premature projection")
        early = Local(base / "archives").root / "earliest"
        anchor = Local(base / "anchors").root / "latest"
        early_options = ["--snapshot", early, "--checkpoint", anchor]
        # A busy participant must block the transfer without changing state.
        # Each test holds the real directory lock across the separate CLI.
        with coordination.locked():
            refused = service("evaluator-early", "backup", *early_options, expected=2)
            require(
                refused["reason"] == "busy" and not early.exists() and not anchor.exists(),
                "backup published during lock contention",
            )
        service("evaluator-early", "backup", *early_options)
        # A newly configured replacement must get its own observation after
        # the snapshot. An older signal is correctly rejected as stale.
        initialize("evaluator")
        with coordination.locked():
            refused = service("evaluator", "restore", *early_options, expected=2)
            require(
                refused["reason"] == "busy"
                and not service("evaluator", "status")["reconciliation_required"]
                and not (base / "evaluator/state/charges.sqlite").exists(),
                "partial restore during lock contention",
            )
        service("evaluator", "restore", *early_options)
        with coordination.locked():
            refused = service("evaluator", "reconcile", expected=2)
            require(
                refused["reason"] == "busy"
                and service("evaluator", "status")["reconciliation_required"],
                "recovery cleared during lock contention",
            )
        service("evaluator", "reconcile")
        require(
            not (base / "evaluator" / projection).exists()
            and not service("evaluator", "status")["enabled"]
            and not list(outputs.root.glob("v2-open-*")),
            "early reconciliation created a projection or disclosure",
        )
        sealed = anchor.read_bytes()
        with coordination.locked():
            refused = service("evaluator", "start", "--foreground", expected=2)
            require(
                refused.get("reason") == "busy"
                and not service("evaluator", "status")["enabled"]
                and anchor.read_bytes() == sealed
                and not (base / "evaluator" / projection).exists()
                and not list(outputs.root.glob("v2-open-*")),
                "contended activation changed custody, projection or disclosure",
            )
        if paused_backup:
            print("PASS paused pre-candidate evaluator recovery without disclosure")
            return
        resume_publisher()
        # Terminate only the synthetic scheduler while a claimed event is
        # still in rclone. No transfer may outlive successful stop.
        start("worker-crash")
        paused = remote.root / "blocked-claim"
        wait("worker-crash", paused.exists, 90, "worker claim")
        crash = base / "worker-crash"
        before_charge = (crash / "account.json").read_bytes()
        in_flight = (crash / "accounting.json").read_bytes()
        daemon = started.pop("worker-crash")
        daemon.kill()
        daemon.communicate(timeout=10)
        service("worker-crash", "stop")
        (remote.root / "resume-claim").touch()
        with closing(sqlite3.connect(base / "worker-crash/state/charges.sqlite")) as db:
            require(
                db.execute("SELECT count(*) FROM charges").fetchone()[0] == 1
                and db.execute("SELECT count(*) FROM outbox WHERE sent=0").fetchone()[0] >= 1,
                "interrupted operation lost its charge",
            )
        require(not list(outputs.root.glob("v2-event-*")), "orphaned transfer")
        require(
            read(base / "worker-crash/account.json")["history"]["charges"][0] == 1,
            "interrupted reservation was not bound",
        )
        # Reproduce loss of *all* processes after Finance reserved a real
        # charge and before either guardian could commit its local summary.
        (crash / "account.json").write_bytes(before_charge)
        (crash / "accounting.json").write_bytes(in_flight)
        unconfirmed = service("worker-crash", "start", "--foreground", expected=2)
        require(unconfirmed.get("reason") == "account_unsealed", "unconfirmed charge admitted")
        service("worker-crash", "reconcile")
        recovered = service("worker-crash", "status")
        require(
            not recovered["enabled"]
            and not recovered["accounting_pending"]
            and read(crash / "account.json")["history"]["charges"][0] == 1
            and not list(outputs.root.glob("v2-event-*")),
            "reconciliation changed costs or published work",
        )
        # The monitor's original deadline can precede the next heartbeat.
        # A stalled manifest listing must not lead to a claim on expired authority.
        initialize("worker-expiry")
        signal = base / "monitor/signals.json"
        expiry = int(time.time()) + 15
        signal.write_bytes(encode({**read(signal), "valid_until": expiry}))
        start("worker-expiry")
        wait("worker-expiry", (remote.root / "slow-listing").exists, 25, "slow listing")
        wait(
            "worker-expiry",
            lambda: status("worker-expiry").get("status") == "blocked",
            45,
            "expired signal",
        )
        stop("worker-expiry")
        require(
            read(base / "worker-expiry/state/sample.json").get("valid_until") == expiry
            and not list(outputs.root.glob("v2-event-*")),
            "expired signal admitted work",
        )
        start("worker-one")
        wait(
            "worker-one",
            lambda: status("worker-one").get("status") == "accepted",
            120,
            "first worker",
        )
        stop("worker-one")
        ledger = base / "worker-one/state/charges.sqlite"
        data = ledger.read_bytes()
        identity = ledger.stat().st_ino
        ledger.write_bytes(b"")
        refused = service("worker-one", "start", "--foreground", expected=2)
        require(
            refused.get("reason") == "account_changed"
            and ledger.stat().st_ino == identity
            and ledger.stat().st_size == 0
            and sum(read(p)["kind"] == "accepted" for p in outputs.root.glob("v2-event-*")) == 1,
            "local budget was recreated",
        )
        ledger.write_bytes(data)
        worker_archive = Local(base / "archives").root / "worker-snapshot"
        worker_anchor = Local(base / "anchors").root / "worker-latest"
        worker_options = ["--snapshot", worker_archive, "--checkpoint", worker_anchor]
        service("worker-one", "backup", *worker_options)
        start("worker-two")
        wait(
            "worker-two",
            lambda: len(progress().get("accepted", [])) == 3,
            210,
            "cold worker continuation",
        )
        require(
            progress()["status"] != "complete" and not list(outputs.root.glob("v2-open-*")),
            "ordinary worker disclosed the holdout",
        )
        # A restored role must claim the checkpoint with all publication
        # stopped. Do not depend on a gap between two publisher turns.
        stop("publisher")
        start("evaluator")
        wait(
            "evaluator",
            lambda: read(base / "evaluator/enabled.json").get("enabled"),
            45,
            "restored evaluator activation",
        )
        require(
            read(anchor).get("active") == read(base / "evaluator/checkpoint.json")["custodian"],
            "evaluator did not acquire the cold checkpoint",
        )
        resume_publisher()
        wait(
            "evaluator",
            lambda: progress().get("status") == "complete",
            210,
            "independent verification",
        )
        completed = progress()
        require(
            completed["attempts"] == 4 and len(list(outputs.root.glob("v2-open-*"))) == 1,
            "unexpected charges or disclosure",
        )
        report = completed["report"]
        raw = (base / "evaluator/state" / f"report-{report}.json").read_bytes()
        require(hashlib.sha256(raw).hexdigest() == report, "report mismatch")
        require(
            not list((base / "publisher/state").glob("report-*")),
            "publisher received private report",
        )
        start("observer")
        wait("observer", lambda: status("observer").get("status") == "observed", 90, "brief read")
        require(
            read(base / "observer/state" / f"inspection-{spec.key}.json")["report"] == report,
            "wrong brief",
        )
        # A second, unrelated worker's accepted attempts are real but must
        # not be attributed to the original local budget during recovery.
        initialize("worker-spare")
        service("worker-spare", "restore", *worker_options)
        approval = base / "worker-spare/signals.json"
        approved = read(approval)
        approval.write_bytes(encode({**approved, "authorized": False}))
        seen = remote.root / "spare-access"
        seen.unlink(missing_ok=True)
        denied = service("worker-spare", "reconcile", expected=2)
        require(
            denied.get("reason") == "permission"
            and service("worker-spare", "status")["reconciliation_required"]
            and not seen.exists(),
            "reconciliation on denied business authority",
        )
        approval.write_bytes(encode(approved))
        service("worker-spare", "reconcile")
        require(seen.exists(), "restored authority did not allow remote reconciliation")
        with closing(sqlite3.connect(base / "worker-spare/state/charges.sqlite")) as db:
            require(
                db.execute("SELECT count(*) FROM charges").fetchone()[0] == 1,
                "unrelated work consumed the restored local budget",
            )
        start("worker-spare")
        wait("worker-spare", lambda: status("worker-spare").get("status") == "idle", 90, "resume")
        stop("worker-spare")
        refused = service("worker-one", "start", "--foreground", expected=2)
        require(refused.get("reason") == "checkpoint_mismatch", "forked a cold checkpoint")
        # Take a cold snapshot. Simulate loss of the evaluator and require a
        # successful transport reconciliation before any new activation.
        stop("publisher")
        stop("evaluator")
        archive = Local(base / "archives").root / "snapshot"
        checkpoint = Local(base / "anchors").root / "latest"
        options = ["--snapshot", archive, "--checkpoint", checkpoint]
        service("evaluator", "backup", *options)
        initialize("evaluator-restored")
        service("evaluator-restored", "restore", *options)
        require(service("evaluator-restored", "status")["reconciliation_required"], "restore guard")
        ledger = base / "evaluator-restored/state/charges.sqlite"
        saved = base / "interrupted-ledger"
        ledger.rename(saved)
        blocked = service("evaluator-restored", "reconcile", expected=2)
        require(
            blocked["reason"] == "restored_history_changed"
            and service("evaluator-restored", "status")["reconciliation_required"],
            "missing local ledger accepted",
        )
        saved.rename(ledger)
        service("evaluator-restored", "reconcile")
        require(not service("evaluator-restored", "status")["enabled"], "unexpected activation")
        with closing(sqlite3.connect(base / "evaluator-restored/state/charges.sqlite")) as db:
            require(
                db.execute("SELECT count(*) FROM reveals").fetchone()[0] == 1
                and db.execute("SELECT count(*) FROM charges").fetchone()[0] == 1
                and db.execute("SELECT count(*) FROM checks WHERE outcome='verified'").fetchone()[0]
                >= 1,
                "lost verification or exposure history",
            )
        # Hold the same lock as a slow evaluator summary before the publisher's
        # first new turn. Activation must finish before revoking work authority.
        with coordination.locked():
            resume_publisher()
            # Removal of ordinary approvals and a stale health source must not delay a stop.
            (base / "publisher/grants" / (spec.key + ".json")).unlink()
            (base / "publisher/signals.json").unlink()
            registry(
                "control",
                {"digest": spec.key, "expected_revision": 0, "action": "cancel", "value": 0},
            )
            wait(
                "publisher",
                lambda: bool(list(inputs.root.glob("v2-control-*"))),
                90,
                "cancel propagation",
            )
        require((remote.root / "read-by-id").exists(), "no content-ID verification")
        with closing(sqlite3.connect(base / "evaluator/state/charges.sqlite")) as db:
            require(
                db.execute("SELECT COUNT(*) FROM reveals").fetchone()[0] == 1, "disclosure history"
            )
        print(
            "PASS isolated transfer, lost reply, crash, cold workers, final, ledger recovery and stop"
        )
    finally:
        for role in list(started):
            service(role, "stop")
            proc = started[role]
            try:
                proc.communicate(timeout=40)
            except subprocess.TimeoutExpired:
                proc.terminate()
                proc.communicate(timeout=10)


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("--release", required=True, type=Path)
    release = parser.parse_args().release.resolve(strict=True)
    os.umask(0o077)
    python = release / "runtime/venv/bin/python"
    if Path(sys.executable) != python:
        os.execve(
            python,
            [str(python), "-I", "-B", str(Path(__file__).resolve()), "--release", str(release)],
            {"PATH": os.defpath, "LANG": "C.UTF-8", "OPENBLAS_NUM_THREADS": "1"},
        )
    subprocess.run(
        [python, "-I", "-B", ROOT / "tests/research_stopped.py", release],
        timeout=240,
        check=True,
    )
    with tempfile.TemporaryDirectory(prefix="role-drill.") as work:
        exercise(release, Path(work), release / "fertile/scripts/research_service.py")
    with tempfile.TemporaryDirectory(prefix="role-paused.") as work:
        exercise(
            release, Path(work), release / "fertile/scripts/research_service.py", paused_backup=True
        )
