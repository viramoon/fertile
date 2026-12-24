"""Run two installed, credential-free workers against independent synthetic Drive plans."""

from dataclasses import asdict, replace
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import time

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "scripts"))
from node_runtime import source_files


def install(base, index):
    from fertile_finance.core.study_request import example
    from fertile_finance.runtime.research.exchange import Exchange
    from fertile_finance.runtime.research.resources import fixture_policy
    from fertile_finance.runtime.research.storage import Local

    revision = str(index) * 40
    root = base / revision
    source_files(root, ROOT)
    release = root / "release"
    scripts = release / "scripts"
    (release / "fertile/scripts").rename(scripts)
    assert not (release / "bin").exists()
    assert not (release / "finance/python/fertile_finance/runtime/live_execution.py").exists()
    # The unprivileged CI container has neither host login1 nor a host NTP daemon.
    # Provide only those two machine signals in the isolated fixture copy.
    with (scripts / "research_signals.py").open("a") as signals:
        signals.write("\ndef clock_error(): return 0\ndef active(): return False\n")
    remote = root / "tools/research" / release.name / "bin"
    remote.mkdir(parents=True)
    (remote / "synthetic-only").touch()
    shutil.copy(ROOT / "tests/research_test_remote.py", remote / "rclone")
    (remote / "rclone").chmod(0o700)
    inputs, outputs = (Local(remote / name) for name in ("exampleInput", "exampleOutput"))
    publisher = Exchange(inputs, outputs, Local(root / "publisher"))
    request = replace(example(int(time.time()) + 3600), seed=100 + index)
    publisher.publish(request)
    original = {item.name: item.read_bytes() for item in inputs.root.iterdir() if item.is_file()}
    env = {"FERTILE_ROOT": str(root), "PATH": os.defpath, "LANG": "C.UTF-8"}
    argv = [sys.executable, "-IB", scripts / "node_worker.py"]

    def command(op, payload=None):
        result = subprocess.run(
            [*argv, op],
            env=env,
            cwd=root,
            capture_output=True,
            timeout=45,
            input=json.dumps(payload).encode() if payload else None,
        )
        if result.returncode:
            raise AssertionError((op, result.stderr.decode()[-300:]))
        return result.stdout

    command("prepare")
    assert json.loads(command("status"))["status"] == "waiting_drive"
    policy = replace(
        fixture_policy(),
        max_cpu_bps=10000,
        max_core_bps=10000,
        max_sample_age=900,
        max_io_ms=5000,
    )
    (root / "worker/policy.json").write_text(json.dumps(asdict(policy)))
    drive = "".join(
        f"[{name}]\ntype=drive\nroot_folder_id={folder}\nscope={scope}\ntoken="
        + json.dumps(dict.fromkeys(("access_token", "refresh_token"), "synthetic"))
        + "\n"
        for name, folder, scope in (
            ("research-in", "exampleInput", "drive.readonly"),
            ("research-out", "exampleOutput", "drive"),
        )
    )
    status = command("configure", {"drive": drive, "grants": {}})
    assert json.loads(status)["status"] == "waiting_grant"
    grant = {
        "schema": "study-grant.v2",
        "request": request.key,
        "snapshot": request.snapshot,
        "expires_at": request.expires_at,
        "input": "exampleInput",
        "output": "exampleOutput",
        "purposes": ["research"],
        "derive_non_display": True,
        "retain_outputs": True,
        "cross_device": True,
        "redistribute": False,
        "cohort": "1" * 64,
        "sole_evaluator": False,
    }
    command("configure", {"drive": None, "grants": {request.key: json.dumps(grant)}})
    command("doctor")
    assert json.loads((root / "worker/profile.json").read_bytes())["profile"]["offline_host"]
    return root, remote, request.key, original, env, argv


def check_history(root):
    """Publish with the full Finance environment. Read back only with the installed subset."""
    import secrets
    from fertile_finance.data_layer.history_archive import History
    from fertile_finance.data_layer.history_storage import HISTORY_RIGHTS
    from fertile_finance.data_layer.ingest_continuity import checkpoint
    from fertile_finance.data_layer.ingest_index import Index
    from fertile_finance.data_layer.ingest_minutes import radar_root
    from fertile_finance.data_layer.macro_archive import MacroArchive
    from fertile_finance.data_layer.option_history.collect import import_rows
    from fertile_finance.data_layer.option_history.store import Settings, research
    from test_macro_events import T, event
    from test_macro_seed import seed
    from test_option_history import DAY, STAMP, SYN, trade

    storage = {}
    for name in ("primary", "backup"):
        (root / name).mkdir(mode=0o700)
        storage[name] = str(root / name)
    common = dict(max_bytes=2**26, catalog_key=secrets.token_hex(32), storage=storage)
    grants = dict.fromkeys(HISTORY_RIGHTS, True)
    market = dict(
        version=1,
        series={
            "flow": dict(
                source="thetadata",
                product="options",
                channel="ingest.rows",
                license="synthetic",
                version="one",
                hot_sessions=0,
                **grants,
            )
        },
    )
    macro = dict(
        schema="macro-config.v1",
        series={
            "events": dict(
                source="example",
                license="synthetic",
                version="example-v1",
                expires_ns=str(2**63 - 1),
                **grants,
            )
        },
    )

    def settings(name, spec):
        path = root / (name + ".json")
        path.write_text(json.dumps(dict(common, cache=str(root / name), **spec)))
        return path

    config = settings("market-publisher", market)
    cfg = Settings("synthetic", (SYN,), archive_config=str(config), min_free_mb=128)
    base = radar_root(root, create=True)
    job = (DAY, SYN, "strict", 34200000, 34800000)
    with research(base, cfg, write=True) as db:
        with db:
            db.execute("INSERT INTO work(day,root,kind,lo,hi,state) VALUES(?,?,?,?,?,'done')", job)
            import_rows(db, cfg, job, [trade()], STAMP)
            db.execute("DELETE FROM dirty")
    assert checkpoint(base, Index(History(config), "flow", "study"), release=True) == 1
    source = MacroArchive(settings("event-publisher", macro))
    source.import_seed("events", seed(root / "event.zip", [event()]))
    assert source.resume("events")["status"] == "published"

    reader = settings("market-reader", market)
    events = settings("event-reader", macro)
    output = root / "pairs.ndjson"
    script = """
import sys
from pathlib import Path
sys.path.insert(0,sys.argv.pop(1))
from fertile_finance.data_layer.macro_archive import MacroArchive
from fertile_finance.runtime.history import main
events=MacroArchive(Path(sys.argv.pop(1)))
assert events.resume('events')['status']=='restored'
assert next(events.read('events', cutoff_ns=sys.argv.pop(1), visibility='public'))['value']=='2.00'
raise SystemExit(main())
"""
    subprocess.run(
        [
            sys.executable,
            "-IB",
            "-c",
            script,
            root / "release/finance/python",
            events,
            str(T),
            "--config",
            reader,
            "study",
            "--kind",
            "study",
            "--series",
            "flow",
            "--instrument",
            SYN,
            "--day",
            DAY,
            "--table",
            "pairs",
            "--output",
            output,
        ],
        cwd=root,
        env={"PATH": os.defpath, "LANG": "C.UTF-8"},
        timeout=90,
        check=True,
    )
    (line,) = output.read_text().splitlines()
    assert json.loads(line)["table"] == "pairs" and "1.000007" in line
    print("PASS offline worker restored macro and historical option flow in empty caches")


def launch(role):
    root, _, _, _, env, argv = role
    return subprocess.Popen(
        [*argv, "run"],
        env=env,
        cwd=root,
        stdout=subprocess.DEVNULL,
        stdin=subprocess.DEVNULL,
    )


def accepted(role):
    root, remote, key, original, _, _ = role
    output = remote / "exampleOutput"
    inputs = remote / "exampleInput"
    assert original == {item.name: item.read_bytes() for item in inputs.iterdir() if item.is_file()}
    assert not list(output.glob("v2-open-*"))
    events = list(output.glob("v2-event-*"))
    assert all(item.name.startswith("v2-event-" + key + "-") for item in events)
    if not any(json.loads(item.read_bytes())["kind"] == "accepted" for item in events):
        return False
    assert (remote / "read-by-id").exists()
    assert (root / "worker/state/charges.sqlite").is_file()
    return True


def main():
    os.umask(0o077)
    sys.path.insert(0, str(ROOT / "finance/python"))
    with tempfile.TemporaryDirectory(prefix="offline-nodes.") as work:
        roles = [install(Path(work), i) for i in (1, 2)]
        assert roles[0][2] != roles[1][2]
        sys.path.insert(0, str(ROOT / "finance/tests"))
        check_history(roles[0][0])
        processes = []
        try:
            for role in roles:
                processes.append(launch(role))
            end = time.monotonic() + 240
            while not all(accepted(role) for role in roles):
                if time.monotonic() > end or any(p.poll() is not None for p in processes):
                    for root, *_ in roles:
                        status = root / "worker/status.json"
                        if status.is_file():
                            data = json.loads(status.read_bytes())
                            print(data.get("status"), data.get("reason"))
                    raise AssertionError("offline worker did not publish an accepted result")
                time.sleep(1)
            print("PASS two isolated workers received different plans and uploaded results by ID")
        finally:
            for proc in processes:
                if proc.poll() is None:
                    proc.terminate()
            for proc in processes:
                proc.wait(timeout=45)


if __name__ == "__main__":
    main()
