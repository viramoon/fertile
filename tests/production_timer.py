"""Verify an opt-in user timer across a real reboot of the offline replay guest."""

from contextlib import closing
from dataclasses import asdict, replace
import json
import os
from pathlib import Path
import pwd
import shutil
import sqlite3
import subprocess
import sys
import time


def read(path):
    return json.loads(path.read_bytes())


def service(release, home, operation, *args, expected=0):
    result = subprocess.run(
        [
            sys.executable,
            "-I",
            "-B",
            release / "fertile/scripts/research_service.py",
            operation,
            "--home",
            home,
            *args,
        ],
        capture_output=True,
        timeout=120,
    )
    value = json.loads(result.stdout)
    assert result.returncode == expected and not result.stderr, (
        operation,
        value.get("reason"),
    )
    return value


def prepare(release, home, signals):
    sys.path.insert(0, str(release / "finance/python"))
    from fertile_finance.core.research_plan import encode
    from fertile_finance.core.study_request import example
    from fertile_finance.runtime.research.exchange import Exchange
    from fertile_finance.runtime.research.resources import fixture_policy
    from fertile_finance.runtime.research.storage import Local

    # Seed only generated inputs. The timer itself never receives the seeder's
    # state, a registry, an evaluator grant, a final partition or a real remote.
    spec = example(int(time.time()) + 3600)
    remote = Local(home.parent / "synthetic").root
    (remote / "synthetic-only").touch()
    binary = remote / "rclone"
    shutil.copyfile(Path(__file__).with_name("research_test_remote.py"), binary)
    binary.chmod(0o700)
    inputs, outputs = Local(remote / "exampleInput"), Local(remote / "exampleOutput")
    exchange = Exchange(inputs, outputs, Local(home.parent / "seeder"))
    exchange.publish(spec)
    assert set(exchange.manifests()) == {spec.key}
    assert service(
        release,
        home,
        "init",
        "--mode",
        "research",
        "--release",
        release,
        "--signals",
        signals,
        "--signals-owner",
        str(signals.stat().st_uid),
        "--rclone",
        binary,
    ) == {"status": "configured", "role": "worker"}
    profile = read(home / "profile.json")["profile"]
    assert profile["release"] == str(release)
    assert not any(
        profile[key]
        for key in (
            "registry",
            "source",
            "coordination",
            "replica",
            "observe_only",
            "offline_host",
        )
    )
    assert profile["drive"] == str(home / "rclone.conf")
    policy = replace(
        fixture_policy(),
        max_sample_age=900,
        max_io_ms=5000,
        max_cpu_bps=10000,
        max_core_bps=10000,
        attempts=1,
    )
    (home / "policy.json").write_bytes(encode(asdict(policy)))
    grant = {
        "schema": "study-grant.v2",
        "request": spec.key,
        "snapshot": spec.snapshot,
        "expires_at": spec.expires_at,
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
    (home / "grants" / f"{spec.key}.json").write_bytes(encode(grant))
    token = json.dumps(dict.fromkeys(("access_token", "refresh_token"), "synthetic"))
    (home / "rclone.conf").write_text(
        "[research-in]\ntype=drive\nroot_folder_id=exampleInput\nscope=drive.readonly\n"
        f"token={token}\n[research-out]\ntype=drive\nroot_folder_id=exampleOutput\n"
        f"scope=drive\ntoken={token}\n"
    )
    assert service(release, home, "doctor")["work_deferred"] == "protection"
    assert service(release, home, "status")["status"] == "disabled"
    assert not (home / "enabled.json").exists()


def wait_for_turn(home, *, protected):
    until = time.monotonic() + 180
    status = home / "status.json"
    last = {}
    while time.monotonic() < until:
        if status.is_file():
            last = read(status)
            if (
                protected
                and last["status"] == "blocked"
                and last["reason"] == "protection"
            ):
                return
            if not protected and last["status"] == "accepted":
                return
        time.sleep(0.5)
    raise AssertionError(
        ("user timer did not make progress", last.get("status"), last.get("reason"))
    )


def unit_state(timer, command):
    return subprocess.check_output(
        ["/usr/bin/systemctl", "--user", command, timer.name], timeout=15, text=True
    ).strip()


def main():
    phase, commit, signal_file = sys.argv[1:]
    assert (
        phase in {"prepare", "resumed"}
        and Path("/run/fertile-disposable-drill").is_file()
    )
    assert os.getuid() != 0 and pwd.getpwuid(os.getuid()).pw_name == "timer-drill"
    os.umask(0o077)
    base = Path.home()
    home = base / "worker-timer"
    release = base / "bundle/releases" / commit
    assert Path(sys.executable) == release / "runtime/venv/bin/python"
    assert (
        read(release / "manifest.json")
        == read(Path("/opt/drill/bundle.json"))["release"]
    )
    assert read(release / "manifest.json")["fertile"] == commit
    signals = Path(signal_file)
    assert signals.stat().st_uid == 0 and not os.access(signals, os.W_OK)
    units = base / ".config/systemd/user"
    receipt = base / "activation"
    remote = base / "synthetic"
    output = remote / "exampleOutput"
    first = phase == "prepare"
    if first:
        prepare(release, home, signals)
        assert not list(units.glob("fertile-research-*"))
        assert service(release, home, "start") == {"status": "timer_enabled"}
        receipt.write_bytes((home / "enabled.json").read_bytes())

    # On the second boot there is no start, tick, init or manual unit launch.
    (timer,) = units.glob("fertile-research-*.timer")
    oneshot = timer.with_suffix(".service")
    assert (
        f"{release}/fertile/scripts/research_service.py tick --home {home}"
        in oneshot.read_text()
    )
    assert (
        unit_state(timer, "is-enabled") == "enabled"
        and unit_state(timer, "is-active") == "active"
    )
    assert receipt.read_bytes() == (home / "enabled.json").read_bytes()
    wait_for_turn(home, protected=first)
    state = service(release, home, "status", expected=2 if first else 0)
    assert state["role"] == "worker" and state["enabled"] and state["mode"] == "timer"
    ledger = home / "state/charges.sqlite"
    if first:
        assert state["status"] == "blocked" and state["reason"] == "protection"
        assert not ledger.exists() and not list(output.glob("v2-event-*"))
        print("PASS unprivileged user timer, shared-host veto prevented any claim")
        return
    assert service(release, home, "stop") == {
        "status": "stopped",
        "history": "retained",
    }
    assert service(release, home, "status")["status"] == "disabled"
    assert not (units / "timers.target.wants" / timer.name).is_symlink()
    assert (remote / "read-by-id").is_file() and not list(output.glob("v2-open-*"))
    assert sum(read(p)["kind"] == "accepted" for p in output.glob("v2-event-*")) == 1
    assert service(release, home, "uninstall")["history"] == "retained"
    assert not timer.exists() and not oneshot.exists()
    with closing(sqlite3.connect(ledger.as_uri() + "?mode=ro", uri=True)) as db:
        assert db.execute("SELECT count(*) FROM charges").fetchone() == (1,)
        assert db.execute("SELECT count(*) FROM reveals").fetchone() == (0,)
    print(
        "PASS boot resumed the same timer, one charged candidate, no holdout, stopped and retained"
    )


if __name__ == "__main__":
    main()
