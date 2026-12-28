"""Exercise the old application and SQLx database in a disposable systemd guest."""

import base64
import hashlib
import json
import os
from pathlib import Path
import re
import subprocess
import sys
from tempfile import TemporaryDirectory
import time
import uuid

DRILL = Path("/opt/drill")
CONTROL = DRILL / "controller"
DIR = DRILL / "candidate"
OLD = "953f5032a37ac2c108bd0d21737a8b66312855e4"
CLI = "/usr/local/bin/fertile"


def run(*command, **options):
    return subprocess.run(command, check=True, **options)


def expect_failure(*command):
    result = subprocess.run(command, capture_output=True, text=True)
    if not result.returncode:
        raise RuntimeError("negative drill unexpectedly succeeded")
    return result


def legacy_wheels(directory, expected, native):
    """Filter only this guest's verified scratch copy. Never alter the candidate archive."""
    found = {p.name: p for p in directory.glob("*.whl")}
    if expected.get(native["wheel"]) != native["sha256"] or not expected.keys() <= found.keys():
        raise ValueError("incomplete legacy wheel set")
    for name, checksum in expected.items():
        with found[name].open("rb") as stream:
            if hashlib.file_digest(stream, "sha256").hexdigest() != checksum:
                raise ValueError(f"legacy wheel digest mismatch: {name}")
    for name in found.keys() - expected.keys():
        found[name].unlink()


def prepare():
    # The legacy deployment receives its own interpreter, PostgreSQL and
    # environment. Only the dependency bytes, verified against its manifest,
    # are shared with the accepted package.
    import install_runtime as runtime
    from release_control import unpack

    assert os.getuid() != 0
    runtime.init()
    old = runtime.RELEASES / OLD
    old.mkdir()
    run("tar", "--no-same-owner", "--zstd", "-xf", DRILL / "legacy.tar.zst", "-C", old)
    legacy = json.loads((old / "manifest.json").read_bytes())
    selection = old / "legacy-wheels.json"
    expected = json.loads(selection.read_bytes())
    selection.unlink()
    bundle = json.loads((DRILL / "bundle.json").read_bytes())
    assert legacy["format"] == 1 and legacy["fertile"] == OLD
    assert legacy["nautilus"]["sha256"] == bundle["release"]["nautilus"]["sha256"]
    (old / "runtime").mkdir()
    tools = runtime.ROOT / "tools/legacy"
    with TemporaryDirectory(dir=runtime.ROOT) as tmp:
        scratch = Path(tmp)
        unpack(sys.stdin.buffer, scratch, bundle["files"])
        legacy_wheels(scratch / "wheelhouse/venv", expected, legacy["nautilus"])
        (scratch / "platform").rename(tools)
        runtime.install_environments(scratch, old, tools)
    # Use the original legacy env.sh and supervisor location, including after rollback.
    (runtime.ROOT / "env.sh").write_bytes((old / "runtime/env.sh").read_bytes())
    legacy_control = runtime.ROOT / "tools/supervisor"
    assert (
        legacy_control.is_symlink()
        and os.readlink(legacy_control) == "../current/runtime/supervisor"
    )
    legacy_control.unlink()
    (old / "runtime/supervisor").rename(legacy_control)
    runtime.check_release(old, legacy)
    runtime.switch(OLD)


def install_legacy(host, root, bundle):
    host.ROOT = root
    host.prepare_root(root, host.account())
    (DRILL / "bundle.json").write_bytes((DIR / "manifest.json").read_bytes())
    for path in (DRILL / "bundle.json", DRILL / "legacy.tar.zst", Path(__file__)):
        path.chmod(0o644)
    with (DIR / bundle["asset"]).open("rb") as stream:
        host.user("/usr/bin/python3", "-I", "-B", __file__, "--prepare", stdin=stream)
    run(
        "/usr/bin/python3",
        "-I",
        "-B",
        CONTROL / "scripts/systemd_units.py",
        "install-systemd",
        "--root",
        root,
        "--user",
        "fertile",
        "--group",
        "fertile",
    )
    run("systemctl", "start", "fertile.target")


def sql(host, command):
    return host.user(
        "/bin/bash",
        "-ec",
        'source "$FERTILE_ROOT/env.sh"; exec psql -XAt -h "$FERTILE_ROOT/run/postgres" -d web -v ON_ERROR_STOP=1 -c "$1"',
        "drill",
        command,
        capture=True,
        timeout=60,
    )


def check(host, trx, sha):
    assert trx.current() == sha
    run(CLI, "doctor")
    assert sql(host, "SELECT value FROM public.fertile_drill ORDER BY id") == "retained"
    for name in ("secrets/private", "data/replay/fixture", "data/research/fixture"):
        path = host.ROOT / name
        assert path.read_text() == "retained" and path.stat().st_mode & 0o777 == 0o600
    assert (host.ROOT / "config/runtime.env").read_bytes() == (
        DRILL / "saved.env"
    ).read_bytes()
    assert not trx.PENDING.exists()


def reconcile_replay(host, trx, target):
    """Prove that the old binary cannot be switched onto the migrated DB."""
    upgrade = json.loads(trx.HISTORY.read_bytes())[-1]
    assert upgrade["previous"] == OLD and upgrade["target"] == target
    assert upgrade["new_schema"] and upgrade["result"] == "accepted"
    assert upgrade["migration_layout"] == "usage"
    applied = trx.ledger()
    assert applied[-4][0] == "20261213000000"
    assert applied[-3:] == [trx.AUDIT_MIGRATION, trx.MACRO_MIGRATION, trx.USAGE_MIGRATION]
    assert sql(host, "SELECT count(*) FROM app.subaccount_execution_audit") == "0"
    assert sql(host, "SELECT is_called FROM app.subaccount_execution_audit_audit_id_seq") == "f"
    assert sql(host, "SELECT count(*) FROM app.macro_evidence") == "0"
    assert sql(host, "SELECT count(*) FROM app.openai_daily_usage") == "0"
    assert sql(host, "SELECT count(*) FROM app.openai_usage_30d") == "30"
    denied = expect_failure(CLI, "rollback", "--dry-run", "--commit", OLD)
    assert "incompatible migration head" in denied.stderr
    denied = expect_failure(CLI, "rollback", "--commit", OLD)
    assert "incompatible migration head" in denied.stderr
    check(host, trx, target)
    assert host.helper("web-data", "usage", capture=True) == upgrade["web_data"]
    host.helper("verify-archive", upgrade["id"], upgrade["backup"])
    # Only this disposable, offline fixture has no external writers or orders.
    approval = {k: upgrade[k] for k in ("id", "previous", "target", "backup", "web_data")}
    host.save(trx.STATE / f"reconciled-{upgrade['id']}.json", approval, 0o600)
    # Even an unfinished request with no candidates, or just a changed shared
    # reservation, invalidates the operator's previous reconciliation.
    sql(
        host,
        "INSERT INTO app.macro_evidence(snapshot_id, request_sha256, retry_after) "
        "VALUES (repeat('a',64), repeat('b',64), now())",
    )
    denied = expect_failure(CLI, "rollback", "--dry-run", "--commit", OLD)
    assert "macro evidence activity" in denied.stderr
    assert trx.current() == target and not trx.PENDING.exists()
    sql(host, "DELETE FROM app.macro_evidence WHERE snapshot_id = repeat('a',64)")
    # A single unmeasured attempt outside the 30-day view must also block rollback.
    sql(host, "INSERT INTO app.openai_daily_usage(day, attempts) VALUES ('2001-01-01', 1)")
    assert sql(host, "SELECT attempts FROM app.openai_daily_usage") == "1"
    for flags in (("--dry-run",), ()):
        denied = expect_failure(CLI, "rollback", *flags, "--commit", OLD)
        assert "usage activity" in denied.stderr, denied.stderr
        assert trx.current() == target and not trx.PENDING.exists()
    sql(host, "DELETE FROM app.openai_daily_usage WHERE day = '2001-01-01'")
    assert sql(host, "SELECT count(*) FROM app.openai_daily_usage") == "0"
    assert host.helper("web-data", "usage", capture=True) == upgrade["web_data"]
    sql(
        host,
        "INSERT INTO app.market_calendar_budget(month_start, reserved_microusd) "
        "VALUES ('2098-01-01', 1)",
    )
    denied = expect_failure(CLI, "rollback", "--dry-run", "--commit", OLD)
    assert "incompatible migration head" in denied.stderr
    assert trx.current() == target and not trx.PENDING.exists()
    sql(host, "DELETE FROM app.market_calendar_budget WHERE month_start = '2098-01-01'")
    assert host.helper("web-data", "usage", capture=True) == upgrade["web_data"]
    sql(host, "INSERT INTO public.fertile_drill VALUES (8, 'pending')")
    denied = expect_failure(CLI, "rollback", "--dry-run", "--commit", OLD)
    assert "incompatible migration head" in denied.stderr
    assert trx.current() == target and not trx.PENDING.exists()
    sql(host, "DELETE FROM public.fertile_drill WHERE id = 8")


def check_restored_cluster(host, trx):
    rollback = json.loads(trx.HISTORY.read_bytes())[-1]
    assert rollback["rollback"] and rollback["result"] == "accepted"
    assert rollback["isolated_restore"]["previous"] == OLD
    assert rollback["isolated_restore"]["layout"] == "usage"
    kept = host.ROOT / "backups" / ("upgrade-" + rollback["id"]) / "migrated-postgres"
    assert (kept / "PG_VERSION").is_file() and not (kept / "postmaster.pid").exists()
    assert sql(host, "SELECT to_regclass('app.subaccount_execution_audit') IS NULL") == "t"
    assert sql(host, "SELECT to_regclass('app.macro_evidence') IS NULL") == "t"
    assert sql(host, "SELECT to_regclass('app.openai_daily_usage') IS NULL") == "t"
    assert sql(host, "SELECT to_regclass('app.openai_usage_30d') IS NULL") == "t"
    assert trx.ledger()[-1][0] == "20261213000000"
    print("PASS isolated pre-migration cluster and retained migrated data", flush=True)


def protected_handoff(host, trx, target, args):
    """Run only on the adopted v1 guest. No operation here may stop even one core service."""
    import controller_handoff as handoff

    def processes():
        state = trx.check_running(OLD)["services"]
        return {name: trx.identity(state[name]["pid"]) for name in trx.CORE}

    initial = processes()
    history = trx.HISTORY.read_bytes()
    config = (host.ROOT / "config/runtime.env").read_bytes()
    receipts = {sha: trx.receipt(sha).read_bytes() for sha in (OLD, target)}

    def unchanged():
        assert trx.current() == OLD and processes() == initial
        assert trx.HISTORY.read_bytes() == history
        assert (host.ROOT / "config/runtime.env").read_bytes() == config
        assert not trx.PENDING.exists() and not handoff.journal().exists()
        for sha, receipt in receipts.items():
            assert trx.receipt(sha).read_bytes() == receipt

    migration = ("bash", DIR / "install.sh", "production", "--migrate-controller")
    run(*migration, "--dry-run", cwd="/")
    unchanged()
    run(*migration, cwd="/")
    unchanged()

    for mode in ((), ("--hot",)):
        preview = run(CLI, "upgrade", "--dry-run", *mode, *args, cwd="/",
                      capture_output=True, text=True)
        plans = [json.loads(line) for line in preview.stdout.splitlines() if line.startswith("{")]
        plan, = plans
        assert plan["mode"] == "hot" and plan["previous"] == OLD and plan["target"] == target
        assert plan["maintenance_reasons"] and not plan["stop"]
        unchanged()
        denied = expect_failure(CLI, "upgrade", *mode, *args)
        assert "--maintenance" in denied.stderr, denied.stderr
        unchanged()

    # Persist the real, protected request but end the process boundary before
    # the new controller has begun switching. Recovery must not initiate it.
    with (
        host.lock(host.STATE / "operation.lock"),
        host.lock(host.ROOT / "run/control.lock", service=True),
    ):
        handoff.prepare(target, trx.controller(target), True, False)
    status = json.loads(run(CLI, "upgrade-status", capture_output=True).stdout)
    assert status["current"] == OLD and status["controller_handoff"]["target"] == target
    assert not status["pending"]
    denied = expect_failure(CLI, "upgrade", "--dry-run", *args)
    assert "中断事务" in denied.stderr
    run("/usr/local/bin/fertile-recover", cwd="/")
    unchanged()
    check(host, trx, OLD)
    print("PASS migrated entry, safe default and explicit hot refusal, interrupted controller recovery", flush=True)


def failed_migration(host, trx, target):
    # Rehearse physical recovery of a legacy journal without protect_writes.
    # This synthetic migration changes business rows. A current transaction
    # would require reconciliation before restoring the stopped snapshot.
    change = {
        "id": uuid.uuid4().hex,
        "previous": OLD,
        "target": target,
        "new_schema": True,
        "rollback": False,
    }
    with (
        host.lock(host.STATE / "operation.lock"),
        host.lock(host.ROOT / "run/control.lock", service=True),
    ):
        trx.record(change, "draining")
        trx.systemctl("stop", "fertile-web.service", "fertile-finance-api.service")
        host.helper("drain")
        trx.systemctl("stop", "fertile.target")
        trx.record(change, "stopped")
        change["backup"] = host.helper("backup", change["id"], capture=True)
        trx.barrier(change, True)
        trx.record(change, "switching")
        host.helper("switch", target)
        trx.install_units(target)
        trx.record(change, "checking")
        trx.systemctl("start", "fertile-postgres.service")
        sql(
            host,
            "ALTER TABLE public.fertile_drill ADD COLUMN must_revert int; UPDATE public.fertile_drill SET value='failed'",
        )
        try:
            sql(host, "ALTER TABLE public.fertile_drill ADD COLUMN must_revert int")
        except subprocess.CalledProcessError:
            assert sql(host, "SELECT value FROM public.fertile_drill") == "failed"
            trx.recover(change)
        else:
            raise RuntimeError("expected a PostgreSQL duplicate column error")
    assert (
        host.ROOT
        / "backups"
        / ("upgrade-" + change["id"])
        / "failed-data/postgres/PG_VERSION"
    ).is_file()
    check(host, trx, OLD)
    assert (
        sql(
            host,
            "SELECT count(*) FROM information_schema.columns WHERE table_name='fertile_drill' AND column_name='must_revert'",
        )
        == "0"
    )
    print("PASS physical recovery after a failing PostgreSQL migration", flush=True)


def main():
    assert (
        Path("/run/fertile-disposable-drill").is_file()
        and Path(__file__).parent == DRILL
    )
    sys.path.insert(0, str(CONTROL / "scripts"))
    if sys.argv[1:] == ["--prepare"]:
        prepare()
        return
    root, target, version = sys.argv[1:]
    root = Path(root)
    assert root in (Path("/var/lib/fertile"), Path("/srv/fertile-replay"))
    assert os.getuid() == 0 and not root.exists() and not Path(CLI).exists()
    os.umask(0o022)
    (blob,) = re.findall(
        rb"^embedded='([A-Za-z0-9+/=]+)'$", (DIR / "install.sh").read_bytes(), re.M
    )
    CONTROL.mkdir()
    run("tar", "-xz", "-C", CONTROL, input=base64.b64decode(blob, validate=True))
    import admin_host as host
    import admin_transaction as trx
    from release_control import authenticate, verify_release

    pub = Path("/root/drill.pub")
    bundle = verify_release(DIR, authenticate(DIR, version, pub), version, target)
    install_legacy(host, root, bundle)
    # While the initial legacy instance is running, persist real application data.
    end = time.monotonic() + trx.STARTUP_TIMEOUT
    while True:
        try:
            # Validate all legacy units and fresh market data without registering
            # the old deployment. Adoption belongs to the installer under test.
            trx.probe(OLD, "1.0.0", trx.LEGACY_COMPONENTS["web"])
            trx.validate_schema(OLD, trx.ledger())
            break
        except (OSError, ValueError, subprocess.SubprocessError, KeyError):
            pass
        if time.monotonic() > end:
            raise RuntimeError("legacy instance did not start")
        time.sleep(2)
    assert not trx.receipt(OLD).exists()
    sql(
        host,
        "CREATE TABLE public.fertile_drill(id int PRIMARY KEY, value text); INSERT INTO public.fertile_drill VALUES(7,'retained')",
    )
    host.user(
        "/bin/bash",
        "-ec",
        'cd "$FERTILE_ROOT"; umask 077; mkdir -p data/{replay,research}; for file in secrets/private data/{replay,research}/fixture; do printf retained > "$file"; done',
    )
    (DRILL / "saved.env").write_bytes((root / "config/runtime.env").read_bytes())
    args = (
        "--candidate-dir",
        DIR,
        "--trust-key",
        pub,
        "--version",
        version,
        "--commit",
        target,
    )
    run("bash", DIR / "install.sh", "--root", root, *args)
    check(host, trx, target)
    host.user(
        root / "current/runtime/venv/bin/python", "-I", "-B",
        DRILL / "production_research.py", root, target, "seed",
    )
    reconcile_replay(host, trx, target)
    run(CLI, "rollback", "--dry-run", "--commit", OLD)
    assert trx.current() == target
    run(CLI, "rollback", "--commit", OLD)
    check(host, trx, OLD)
    check_restored_cluster(host, trx)
    protected_handoff(host, trx, target, args)
    maintenance = (CLI, "upgrade", "--maintenance", *args)
    # Force the new target alone to fail at start. Automatic recovery must
    # restore the old unit set without resetting or discarding user data.
    folder = Path("/run/systemd/system/fertile.target.d")
    folder.mkdir(parents=True, exist_ok=True)
    failure = folder / "drill.conf"
    failure.write_text(
        f"[Unit]\nAssertPathExists=!{root}/current/runtime/nautilus.json\n"
    )
    run("systemctl", "daemon-reload")
    try:
        expect_failure(*maintenance)
    finally:
        failure.unlink()
        run("systemctl", "daemon-reload")
    last = json.loads(trx.HISTORY.read_bytes())[-1]
    assert last["result"] == "recovered" and last["target"] == target
    check(host, trx, OLD)
    failed_migration(host, trx, target)
    # Kill the real controller at a persisted phase, then repeat the command.
    with subprocess.Popen(
        maintenance, stdout=subprocess.PIPE, text=True
    ) as upgrading:
        assert upgrading.stdout is not None
        for line in upgrading.stdout:
            if line.startswith("checking "):
                upgrading.kill()
                break
        assert upgrading.wait(timeout=30) == -9
    assert trx.PENDING.exists()
    interrupted = json.loads((host.STATE / "controller-handoff.json").read_bytes())
    assert interrupted["target"] == target and interrupted["maintenance"] and not interrupted["hot"]
    retried = expect_failure(*maintenance)
    assert "已经恢复上一个健康版本" in retried.stderr
    check(host, trx, OLD)
    run(*maintenance)
    check(host, trx, target)
    reconcile_replay(host, trx, target)
    run(CLI, "rollback", "--version", "v1.0.0")
    check(host, trx, OLD)
    check_restored_cluster(host, trx)
    run(*maintenance)
    check(host, trx, target)
    run(
        "/usr/bin/python3", "-I", "-B", DRILL / "managed_hot_guest.py",
        trx.controller(target), root, target,
    )
    check(host, trx, target)
    print(
        "PASS legacy v1.0.0 migration, health failure, interruption, retry, rollback, preserved data"
    )


if __name__ == "__main__":
    main()
