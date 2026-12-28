"""Observe an installed replay candidate without stopping, restarting or placing orders."""

import argparse
from contextlib import closing, nullcontext
from datetime import datetime, timedelta, UTC
import json
import os
from pathlib import Path
import platform
import pwd
import sqlite3
import subprocess
import sys
import tempfile
import time

sys.path.insert(0, str(Path(__file__).resolve().parent))
import admin_host as host
import admin_transaction as trx
import release_stress as stress
from release_identity import DIGEST, digest, fingerprint, require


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


def restart_counts():
    units = {f"fertile-{name}.service": name for name in trx.CORE}
    status = subprocess.check_output(
        ["/usr/bin/systemctl", "show", "--property=Id,NRestarts", *units],
        timeout=5,
        text=True,
    )
    counts = {}
    for section in status.strip().split("\n\n"):
        fields = dict(line.split("=", 1) for line in section.splitlines())
        counts[units[fields["Id"]]] = int(fields["NRestarts"])
    require(counts.keys() == set(trx.CORE), "missing restart counters")
    return counts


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


def summarize(rows, seconds, interval, *, accelerated=False):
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
    if accelerated:
        proof = rows[-1]["stress"]
        completed = (
            seconds == stress.SECONDS
            and interval == MINUTE
            and stress.SECONDS <= duration <= stress.SECONDS + 65
            and gap <= 70
            and len(rows) in (241, 242)
            and proof["events"] == stress.EVENTS
        )
        coverage = {"completed_4h": completed, "stress": proof}
    else:
        completed = duration >= DAY and seconds >= DAY and gap <= interval * 2
        coverage = {"completed_24h": completed}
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
        **coverage,
        "passed": completed and not errors and not any(starts.values()),
    }


DAY = 86400
MINUTE = 60
NANO = 10**9
OBSERVATION_PLATFORM = {
    "os": "Linux",
    "distribution": "ubuntu",
    "release": "24.04",
    "arch": "x86_64",
}
# The isolated replay starts with no users, queued requests or active executions.
IDLE = {"jobs": 0, "queued": 0, "running": 0, "leases": 0}


def sample_platform():
    """Read the guest independently of the build manifest and runner labels."""
    release = platform.freedesktop_os_release()
    system = os.uname()
    return {
        "os": system.sysname,
        "distribution": release["ID"],
        "release": release["VERSION_ID"],
        "arch": system.machine,
    }


def queue_sample(data):
    path = data / "backtests/jobs.sqlite3"
    require(path.is_file() and path.resolve() == path, "missing replay queue")
    with closing(sqlite3.connect(path.as_uri() + "?mode=ro", uri=True, timeout=5)) as db:
        counts = db.execute(
            "SELECT count(*), count(*) FILTER (WHERE status='queued'), "
            "count(*) FILTER (WHERE status='running'), (SELECT count(*) FROM job_leases) FROM jobs"
        ).fetchone()
    return dict(zip(IDLE, counts, strict=True))


def collector_sample(data):
    directory = data / "collector"
    status = json.loads((directory / "status.json").read_bytes())
    marks = json.loads((directory / "watermarks.json").read_bytes())
    require(
        status["source"] == "replay"
        and status["state"] == "ready"
        and marks
        and set(marks) == {i["instrument"] for i in status["instruments"]}
        and all(i["stale"] is False for i in status["instruments"]),
        "replay collector is not current",
    )
    # Never export instrument identifiers, configuration, jobs, or information about accounts.
    return {fingerprint(name): mark for name, mark in marks.items()}


def binding(metadata):
    identity = metadata["release"]
    return {
        "fertile": identity["fertile"],
        "version": identity["fertile_version"],
        "github_run_id": identity["build_source"]["github_run_id"],
        "github_run_attempt": identity["build_source"]["github_run_attempt"],
        "release_id": identity["release_id"],
        "archive_sha256": metadata["sha256"],
        "wheel_sha256": identity["nautilus"]["sha256"],
        "result_sha256": metadata["acceptance"]["result_sha256"],
        "metadata_sha256": fingerprint(metadata),
    }


def report(metadata, rows, log, seconds, interval, *, accelerated=False):
    return {
        **binding(metadata),
        "platform": rows[0]["platform"],
        "samples_sha256": digest(log),
        "started_at": rows[0]["utc"],
        "finished_at": rows[-1]["utc"],
        **summarize(rows, seconds, interval, accelerated=accelerated),
    }


def timestamp(value):
    instant = datetime.fromisoformat(value)
    require(instant.utcoffset() == timedelta(0), "UTC timestamp required")
    return instant


def validate_sample(row, sequence, previous, identity, origin, instant, *, accelerated=False):
    require(
        row.keys()
        == {
            "utc",
            "seconds",
            "healthy",
            "probe_ns",
            "process",
            "restarts",
            "queue",
            "watermarks_ns",
            "business",
            "candidate",
            "sequence",
            "platform",
        }
        | ({"stress", "batch_ms"} if accelerated else set())
        and (not previous or row["platform"] == previous["platform"])
        and row["utc"] == instant.isoformat()
        and type(row["sequence"]) is int
        and row["sequence"] == sequence
        and row["candidate"] == identity["metadata_sha256"]
        and row["healthy"] is True
        and row["business"] == identity["result_sha256"]
        and row["queue"] == IDLE
        and all(type(count) is int for count in row["queue"].values())
        and type(row["probe_ns"]) is int
        and 0 < row["probe_ns"] < MINUTE * NANO
        and row["restarts"] == dict.fromkeys(trx.CORE, 0)
        and all(type(n) is int for n in row["restarts"].values())
        and set(row["process"]) == set(trx.CORE),
        "invalid or incomplete candidate observation",
    )
    elapsed = (instant - origin).total_seconds()
    require(
        type(row["seconds"]) in (float, int)
        and abs(elapsed - row["seconds"]) <= 2
        and abs(elapsed - sequence * MINUTE) <= 5,
        "clock drift, missing sample or invalid cadence",
    )
    if accelerated:
        stress.validate(row, previous, identity["metadata_sha256"])
    for name, process in row["process"].items():
        require(
            process.keys() == {"pid", "start_ticks", "cpu_ticks", "rss_kib"}
            and all(type(v) is int and v >= 0 for v in process.values())
            and min(process["pid"], process["start_ticks"], process["rss_kib"]) > 0,
            "invalid process counters",
        )
        if previous:
            old = previous["process"][name]
            require(
                old["pid"] == process["pid"]
                and old["start_ticks"] == process["start_ticks"]
                and old["cpu_ticks"] <= process["cpu_ticks"],
                "restarted process or CPU regression",
            )
    marks = row["watermarks_ns"]
    require(
        isinstance(marks, dict)
        and 1 <= len(marks) <= 64
        and (not previous or previous["watermarks_ns"].keys() == marks.keys()),
        "missing replay watermarks or instrument set changed",
    )
    for key, mark in marks.items():
        require(
            DIGEST.fullmatch(key)
            and type(mark) is int
            and -row["probe_ns"] <= int(instant.timestamp() * NANO) - mark <= 120 * NANO
            and (not previous or previous["watermarks_ns"][key] <= mark),
            "stale or regressing replay watermark",
        )


def verify_observation(metadata, folder, *, started_at, completed_at):
    """Recompute the evidence within an independent observation-job time window."""
    start, end = timestamp(started_at), timestamp(completed_at)
    require(
        stress.SECONDS <= (end - start).total_seconds() <= 330 * 60
        and end <= datetime.now(UTC) + timedelta(seconds=5),
        "invalid four-hour stress job window",
    )
    log, summary = folder / "samples.jsonl", folder / "summary.json"
    for path, limit in ((log, 16 * 1024**2), (summary, 64 * 1024)):
        require(
            not path.is_symlink() and path.is_file() and 0 < path.stat().st_size <= limit,
            "missing or oversized observation evidence",
        )
    lines = log.read_bytes().splitlines(keepends=True)
    require(len(lines) in (241, 242), "expected four hours of minute samples")
    rows = []
    identity = binding(metadata)
    origin = timestamp(json.loads(lines[0])["utc"])
    for sequence, line in enumerate(lines):
        row = json.loads(line)
        require(
            line == (json.dumps(row, sort_keys=True, allow_nan=False) + "\n").encode(),
            "invalid or duplicate sample fields",
        )
        instant = timestamp(row["utc"])
        # Ordinary local observations may use either supported distribution.
        # Only the release gate requires the production target on every row.
        require(row.get("platform") == OBSERVATION_PLATFORM, "wrong observation platform")
        validate_sample(
            row, sequence, rows[-1] if rows else None, identity, origin, instant, accelerated=True
        )
        rows.append(row)
    final = timestamp(rows[-1]["utc"])
    require(
        start <= origin
        and final <= end
        and (final - origin).total_seconds() >= stress.SECONDS
        and rows[0]["seconds"] == 0
        and rows[-1]["seconds"] >= stress.SECONDS,
        "samples do not cover four real hours inside this job",
    )
    expected = report(metadata, rows, log, stress.SECONDS, MINUTE, accelerated=True)
    require(
        expected["passed"]
        and summary.read_bytes()
        == (json.dumps(expected, indent=2, sort_keys=True) + "\n").encode(),
        "observation summary does not match original samples and candidate",
    )
    return expected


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
    if args.stress:
        require(
            args.seconds == stress.SECONDS and args.interval == MINUTE,
            "candidate stress requires four hours with one-minute samples",
        )
    path = args.output
    path.mkdir(mode=0o700)
    rows = []
    data = host.ROOT / "data/replay/finance-state"
    selected = binding(approval)
    if args.seconds >= DAY:
        require(args.interval == MINUTE, "a long observation requires one-minute samples")
    log = path / "samples.jsonl"
    workload = (
        stress.worker(trx.release(sha), selected["metadata_sha256"])
        if args.stress
        else nullcontext(None)
    )
    with log.open("x", buffering=1) as stream, workload as worker:
        start = worker[0] if worker else time.monotonic_ns()
        origin = datetime.now(UTC)
        while True:
            if not rows:
                before = start
                utc = origin
            else:
                before = time.monotonic_ns()
                utc = datetime.now(UTC)
            elapsed = (before - start) / NANO
            row = {
                "utc": utc.isoformat(),
                "sequence": len(rows),
                "seconds": elapsed,
                "candidate": selected["metadata_sha256"],
                "platform": sample_platform(),
                "healthy": False,
            }
            try:
                require(trx.current() == sha and not trx.PENDING.exists(), "candidate changed")
                host.helper("safety")
                info = trx.check_running(sha)
                row["process"] = {
                    name: sample_process(info["services"][name]["pid"]) for name in trx.CORE
                }
                row["restarts"] = restart_counts()
                row["queue"] = queue_sample(data)
                row["watermarks_ns"] = collector_sample(data)
                row["probe_ns"] = time.monotonic_ns() - before
                row["business"] = replay(trx.release(sha))
                require(row["business"] == expected, "deterministic trading result changed")
                if worker:
                    row["stress"], row["batch_ms"] = worker[1](
                        len(rows), rows[-1] if rows else None
                    )
                row["healthy"] = True
                if args.stress or args.seconds >= DAY:
                    validate_sample(
                        row,
                        len(rows),
                        rows[-1] if rows else None,
                        selected,
                        origin,
                        utc,
                        accelerated=args.stress,
                    )
            except (
                OSError,
                ValueError,
                RuntimeError,
                KeyError,
                subprocess.SubprocessError,
                sqlite3.Error,
            ) as error:
                row["healthy"] = False
                row["failure"] = type(error).__name__
            rows.append(row)
            stream.write(json.dumps(row, sort_keys=True) + "\n")
            os.fsync(stream.fileno())
            if not row["healthy"]:
                raise ValueError(
                    f"failed observation at sample {len(rows) - 1} ({row['failure']}), "
                    "investigate and restart the full run"
                )
            if elapsed >= args.seconds and (utc - origin).total_seconds() >= args.seconds:
                break
            deadline = start + len(rows) * args.interval * NANO
            time.sleep(max(0, (deadline - time.monotonic_ns()) / NANO))
    require(
        trx.current() == sha
        and not trx.PENDING.exists()
        and json.loads(evidence.read_bytes()) == approval,
        "candidate changed",
    )
    trx.verify(sha)
    summary = report(approval, rows, log, args.seconds, args.interval, accelerated=args.stress)
    encoded = json.dumps(summary, indent=2, sort_keys=True) + "\n"
    (path / "summary.json").write_text(encoded)
    print(encoded)
    if (
        summary["errors"]
        or any(summary["restarts"].values())
        or ((args.stress or args.seconds >= DAY) and not summary["passed"])
    ):
        raise ValueError("unstable observation, retain evidence and investigate")


if __name__ == "__main__":
    cli = argparse.ArgumentParser(description=__doc__)
    cli.add_argument("--root", type=Path, default=Path("/var/lib/fertile"))
    cli.add_argument("--output", type=Path, required=True)
    cli.add_argument(
        "--stress", action="store_true", help="pace 10 days of simulated quotes over 4h"
    )
    cli.add_argument("--seconds", type=int, default=86400)
    cli.add_argument("--interval", type=int, default=60)
    observe(cli.parse_args())
