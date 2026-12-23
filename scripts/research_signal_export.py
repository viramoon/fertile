"""Export minimal admission signals on an approved development host.

Run under the local healthwatch journal owner. Never give research roles the
journal, the trading environment, an API token or write access to this feed.
"""

import argparse
from datetime import datetime
import json
import os
from pathlib import Path
import signal
import sys
import tempfile
import threading
import time

sys.path.insert(0, str(Path(__file__).resolve().parent))
from research_service_config import (
    Blocked,
    check,
    encode,
    external,
    flush,
    locked,
    private,
    record,
    reject,
    unique,
)
from research_signals import active, clock_error, monitor_directory

SCHEMA = "research-signals.v2"


def latest(path):
    # Read only one complete, bounded record. Incomplete appends are a veto.
    info = private(path)
    check(path.name == "samples.jsonl" and info.st_size > 0, "journal")
    with os.fdopen(os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK), "rb") as stream:
        check(os.path.samestat(info, os.fstat(stream.fileno())), "journal")
        stream.seek(max(0, info.st_size - 1024**2))
        tail = stream.read(1024**2 + 1)
        check(stream.tell() == info.st_size and tail.endswith(b"\n"), "journal")
    _, separator, line = tail[:-1].rpartition(b"\n")
    check(separator or len(tail) == info.st_size, "journal")
    return json.loads(line, object_pairs_hook=unique, parse_constant=reject)


def project(approval, journal):
    now = int(time.time())
    check(
        set(approval)
        == {"schema", "profile", "authorized", "expires_at", "max_age", "max_feed_age_ms"}
        and approval["schema"] == "research-monitor.v1"
        and approval["profile"] == "development"
        and approval["authorized"] is True
        and all(type(approval[k]) is int for k in ("expires_at", "max_age", "max_feed_age_ms"))
        and now < approval["expires_at"] <= 2**40
        and 5 <= approval["max_age"] <= 900
        and 1000 <= approval["max_feed_age_ms"] <= 86400000,
        "permission",
    )
    item = latest(journal)
    check(item["timestamp"].endswith("Z"), "journal")
    observed = int(datetime.fromisoformat(item["timestamp"]).timestamp())
    period = item["interval_seconds"]
    check(
        type(period) is int
        and 0 < period <= approval["max_age"]
        and 0 <= now - observed < approval["max_age"],
        "signals_stale",
    )
    checks = item["checks"]
    # Never infer inactivity from missing service state. This exporter covers
    # development hosts with no execution queue and no Paper trial.
    for name in ("finance-live-decision", "ib-gateway", "finance-accounts"):
        result = checks["service:" + name + ":process"]
        check(result["state"] == "skipped" and result["detail"] == "disabled", "protection")
    check(not any(k.startswith("paper:") for k in checks), "protection")
    for key in (
        "supervisor:process",
        "healthwatch:runtime",
        "service:finance-api:ready",
        "service:finance-collector:ready",
    ):
        check(checks[key]["state"] == "ok", "protection")
    feed = checks["market:fresh"]
    check(
        feed["state"] == "ok"
        and type(feed["instrument_count"]) is int
        and feed["instrument_count"] > 0
        and feed["stale_count"] == 0
        and type(feed["max_age_seconds"]) is int
        and feed["max_age_seconds"] >= 0,
        "data_stale",
    )
    until = min(
        approval["expires_at"],
        observed + approval["max_age"],
        observed + approval["max_feed_age_ms"] // 1000 - feed["max_age_seconds"],
    )
    check(now < until, "data_stale")
    return {
        "schema": SCHEMA,
        "observed": observed,
        "valid_until": until,
        "user_active": active(),
        "clock_error": clock_error(),
        "authorized": True,
        "protected": False,
        "fresh": True,
        "feed_age_ms": feed["max_age_seconds"] * 1000,
        # The authorized profile requires the decision service explicitly
        # disabled. Backlog is the overrun of the observed healthwatch cycle.
        "decision_ms": 0,
        "backlog": 1000 * max(0, now - observed - period),
    }


def publish(folder, value):
    info = monitor_directory(folder, os.getuid())
    with tempfile.NamedTemporaryFile(dir=folder, delete=False) as temp:
        check(os.fstat(temp.fileno()).st_gid == info.st_gid, "monitor_group")
        temp.write(encode(value))
        temp.flush()
        os.fchmod(temp.fileno(), 0o640)
        os.fsync(temp.fileno())
    Path(temp.name).replace(folder / "signals.json")
    flush(folder)


def veto(reason):
    return {"schema": SCHEMA, "authorized": False, "reason": reason}


def refresh(folder, approval, journal):
    try:
        value = project(record(approval), journal)
    except Blocked as cause:
        value = veto(str(cause))
    except (
        OSError,
        ValueError,
        TypeError,
        KeyError,
        AttributeError,
        ArithmeticError,
        RuntimeError,
    ):
        value = veto("monitor_unavailable")
    publish(folder, value)
    return value["authorized"]


class Parser(argparse.ArgumentParser):
    def error(self, message):
        raise Blocked("arguments")


def run():
    parser = Parser(description=__doc__, allow_abbrev=False)
    for arg in ("samples", "approval", "output"):
        parser.add_argument("--" + arg, type=Path, required=True)
    parser.add_argument("--follow", action="store_true", help="refresh every five seconds")
    args = parser.parse_args()
    folder = external(args.output)
    monitor_directory(folder, os.getuid())
    check(
        all(not external(p).is_relative_to(folder) for p in (args.samples, args.approval)),
        "overlapping_paths",
    )
    stopping = threading.Event()
    for sig in (signal.SIGINT, signal.SIGTERM):
        signal.signal(sig, lambda *_: stopping.set())
    with locked(folder):
        while not stopping.is_set():
            approved = refresh(folder, args.approval, args.samples)
            if not args.follow:
                return 0 if approved else 2
            stopping.wait(5)
        publish(folder, veto("monitor_unavailable"))
    return 0


if __name__ == "__main__":
    os.umask(0o077)
    try:
        raise SystemExit(run())
    except (Blocked, OSError, RuntimeError, ValueError):
        raise SystemExit(2) from None
