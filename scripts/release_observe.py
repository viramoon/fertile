"""Observe an installed replay candidate without stopping, restarting or placing orders."""

import argparse
from datetime import datetime, UTC
import json
import os
from pathlib import Path
import pwd
import subprocess
import sys
import tempfile
import time

sys.path.insert(0, str(Path(__file__).resolve().parent))
import admin_host as host
import admin_transaction as trx
from release_identity import digest, fingerprint, require


def sample_process(pid):
    proc = Path("/proc") / str(pid)
    stats = (proc / "stat").read_text().rsplit(")", 1)[1].split()
    return {
        "pid": pid,
        "start_ticks": int(stats[19]),
        "cpu_ticks": int(stats[11]) + int(stats[12]),
        "rss_kib": int((proc / "statm").read_text().split()[1])
        * os.sysconf("SC_PAGE_SIZE")
        // 1024,
    }


def replay(release):
    runner = release / "finance/scripts/nautilus_replay.py"
    python = release / "runtime/venv/bin/python"
    with tempfile.TemporaryDirectory() as tmp:
        root = Path(tmp)
        for phase in ("record", "restore"):
            subprocess.run(
                [python, "-I", "-B", runner, phase, root / "journal", root / phase],
                check=True,
                timeout=90,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
            )
        business = json.loads((root / "record").read_bytes())
        business["restart"] = json.loads((root / "restore").read_bytes())
        return fingerprint(business)


def summarize(rows, seconds, interval):
    healthy = [row for row in rows if row["healthy"]]
    require(healthy, "no successful service samples, preserve the timeline and investigate")
    starts = {}
    cpu_ticks = {}
    for name in trx.CORE:
        instances = [row["process"][name] for row in healthy]
        starts[name] = len({(p["pid"], p["start_ticks"]) for p in instances}) - 1
        cpu_ticks[name] = sum(
            now["cpu_ticks"] - last["cpu_ticks"]
            for last, now in zip(instances, instances[1:])
            if now["pid"] == last["pid"] and now["start_ticks"] == last["start_ticks"]
        )
        require(cpu_ticks[name] >= 0, "non-monotonic process CPU counter")
    rss = [sum(p["rss_kib"] for p in row["process"].values()) for row in healthy]
    errors = len(rows) - len(healthy)
    recovered = sum(not last["healthy"] and now["healthy"] for last, now in zip(rows, rows[1:]))
    gaps = [now["seconds"] - last["seconds"] for last, now in zip(rows, rows[1:])]
    delay = sorted(row["probe_ns"] for row in healthy)
    gap = max([rows[0]["seconds"], *gaps])
    duration = rows[-1]["seconds"] - rows[0]["seconds"]
    completed = duration >= 86400 and seconds >= 86400 and gap <= interval * 2
    return {
        "seconds": round(duration, 3),
        "samples": len(rows),
        "max_gap": round(gap, 3),
        "interval": interval,
        "errors": errors,
        "recoveries": recovered,
        "restarts": starts,
        "rss_kib": {"first": rss[0], "last": rss[-1], "peak": max(rss)},
        "ticks_per_second": os.sysconf("SC_CLK_TCK"),
        "cpu_ticks": cpu_ticks,
        "probe_ns": {f"p{p}": delay[(len(delay) * p + 99) // 100 - 1] for p in (50, 95, 99)},
        "completed_24h": completed,
        "passed": completed and not errors and not any(starts.values()),
    }


def observe(args):
    require(os.getuid() == pwd.getpwnam(host.USER).pw_uid != 0, "run as the dedicated service user")
    host.ROOT = host.safe_root(args.root)
    host.helper("safety")
    sha = trx.current()
    require(sha and not trx.PENDING.exists(), "requires a stable installation")
    identity = trx.verify(sha)["manifest"]
    require(identity["format"] == 2 and identity["build_mode"] == "release", "release required")
    evidence = host.STATE / (identity["release_id"] + ".bundle.json")
    approval = json.loads(evidence.read_bytes())
    require(approval["release"] == identity, "observe the exact accepted binary distribution")
    expected = approval["acceptance"]["result_sha256"]
    require(1 <= args.interval <= 300 and args.seconds > 0, "invalid sampling plan")
    path = args.output
    path.mkdir(mode=0o700)
    rows = []
    start = time.monotonic()
    log = path / "samples.jsonl"
    with log.open("x", buffering=1) as stream:
        while True:
            before = time.monotonic_ns()
            row = {"utc": datetime.now(UTC).isoformat(), "healthy": False}
            try:
                require(trx.current() == sha and not trx.PENDING.exists(), "candidate changed")
                host.helper("safety")
                info = trx.check_running(sha)
                row["process"] = {
                    name: sample_process(info["services"][name]["pid"]) for name in trx.CORE
                }
                row["probe_ns"] = time.monotonic_ns() - before
                row["business"] = replay(trx.release(sha))
                require(row["business"] == expected, "deterministic trading result changed")
                row["healthy"] = True
            except (
                OSError,
                ValueError,
                RuntimeError,
                KeyError,
                subprocess.SubprocessError,
            ) as error:
                row["failure"] = type(error).__name__
            elapsed = time.monotonic() - start
            row["seconds"] = round(elapsed, 3)
            rows.append(row)
            stream.write(json.dumps(row, sort_keys=True) + "\n")
            os.fsync(stream.fileno())
            if elapsed - rows[0]["seconds"] >= args.seconds:
                break
            time.sleep(args.interval)
    trx.verify(sha)
    summary = {
        "fertile": sha,
        "release_id": identity["release_id"],
        "archive_sha256": approval["sha256"],
        "wheel_sha256": identity["nautilus"]["sha256"],
        "result_sha256": expected,
        "samples_sha256": digest(log),
        **summarize(rows, args.seconds, args.interval),
    }
    encoded = json.dumps(summary, indent=2, sort_keys=True) + "\n"
    (path / "summary.json").write_text(encoded)
    print(encoded)
    if (
        summary["errors"]
        or any(summary["restarts"].values())
        or (args.seconds >= 86400 and not summary["passed"])
    ):
        raise ValueError("unstable observation, retain evidence and investigate")


if __name__ == "__main__":
    cli = argparse.ArgumentParser(description=__doc__)
    cli.add_argument("--root", type=Path, default=Path("/var/lib/fertile"))
    cli.add_argument("--output", type=Path, required=True)
    cli.add_argument("--seconds", type=int, default=86400)
    cli.add_argument("--interval", type=int, default=60)
    observe(cli.parse_args())
