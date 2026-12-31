"""Short-lived, owner-only host observations for all provider history queues."""

from contextlib import suppress
import os
from pathlib import Path
import re
import shutil
import sqlite3
import time

from host_config import check, decode, private_dir, read, write
from production_status import query
from production_policy import encode
from research_signals import clock_error, delay

INTERVAL = 10
LIFETIME = 30


def supported(release):
    module = release / "finance/python/fertile_finance/data_layer/backfill.py"
    return module.is_file() and not module.is_symlink()


def option_pressure(ledger):
    """Never count pending historical partitions as real-time pressure."""
    try:
        updated, pending, live, paused = query(
            ledger / "options-v1.sqlite",
            """SELECT updated_ns,pending,(SELECT count(*) FROM
                (SELECT 1 FROM work WHERE kind IN ('ohlc_live','ordered')
                 AND state IN ('waiting','retry') AND next_ns<=unixepoch()*1000000000 LIMIT 51)),
                EXISTS(SELECT 1 FROM terminal_pause WHERE id=1 AND until_ns>unixepoch()*1000000000)
                FROM option_health WHERE id=1""",
        )
        check(0 <= time.time_ns() - updated < 300_000_000_000 and pending >= 0)
        return not paused, pending > 50 or (not paused and live > 50)
    except (OSError, sqlite3.Error, TypeError, ValueError):
        return False, False


def cpu_ticks():
    with Path("/proc/stat").open("rb") as source:
        row = source.readline(1024).split()
    # guest and guest_nice are already included in user and nice. Count
    # iowait and steal as pressure, never as capacity available for backfill.
    check(len(row) >= 9 and row[0] == b"cpu" and all(v.isdigit() for v in row[1:9]))
    return tuple(map(int, row[1:9]))


def busy_bps(previous, current):
    elapsed = [now - old for old, now in zip(previous, current, strict=True)]
    total = sum(elapsed)
    check(len(elapsed) == 8 and min(elapsed) >= 0 and total > 0)
    return 10000 - elapsed[3] * 10000 // total


def load_bps():
    first = Path("/proc/loadavg").read_bytes().split()[0]
    check(re.fullmatch(rb"[0-9]+\.[0-9]{2}", first))
    cores = len(os.sched_getaffinity(0))
    check(cores > 0)
    return (int(first.replace(b".", b"")) * 100 + cores - 1) // cores


def memory_bytes():
    keys = {"MemTotal", "MemAvailable", "SwapTotal", "SwapFree"}
    values = {}
    for row in Path("/proc/meminfo").read_text().splitlines():
        name, _, raw = row.partition(":")
        if name in keys:
            amount, unit = raw.split()
            check(name not in values and amount.isdigit() and unit == "kB")
            values[name] = int(amount) * 1024
    check(values.keys() == keys and 0 < values["MemTotal"] >= values["MemAvailable"])
    check(values["SwapTotal"] >= values["SwapFree"])
    return values["MemAvailable"], values["SwapTotal"] - values["SwapFree"]


def measure(data, cache, cpu_bps):
    memory, swap = memory_bytes()
    return dict(
        cpu_bps=cpu_bps,
        load_bps=load_bps(),
        memory=memory,
        swap=swap,
        disk=shutil.disk_usage(data).free,
        cache_disk=shutil.disk_usage(cache).free,
        io_ms=max(delay(data), delay(cache)),
        clock_error=clock_error(),
    )


class Backfill:
    def __init__(self, run):
        self.path = run / "backfill.json"
        self.previous = None
        self.ready = None
        self.next = 0
        self.observed = 0

    def reset(self):
        self.previous = None
        self.ready = None
        with suppress(OSError, ValueError, RuntimeError):
            private_dir(self.path.parent)
            self.path.unlink(missing_ok=True)

    def sample(self, data, cache, *, ibkr, theta, databento=None, realtime=True):
        """A missing file blocks background requests. Never extend the life of a stale sample."""
        try:
            now = time.monotonic()
            observed = int(time.time())
            check(observed > 0 and type(ibkr) is bool and type(theta) is bool)
            check(databento is None or type(databento) is bool)
            check(type(realtime) is bool)
            ready = ibkr, theta, databento, realtime
            fresh = 0 <= observed - self.observed < LIFETIME
            if now < self.next and ready == self.ready and fresh:
                return
            previous = self.previous
            self.previous = cpu_ticks()
            self.next = now + INTERVAL
            self.ready = ready
            if previous is None or not fresh:
                # The first reading after startup or a lapse has no useful delta.
                self.observed = observed
                private_dir(self.path.parent)
                self.path.unlink(missing_ok=True)
                return
            self.observed = observed
            metrics = measure(data, cache, busy_bps(previous, self.previous))
            check(all(type(n) is int and n >= 0 for n in metrics.values()))
            until = observed + LIFETIME
            record = dict(
                schema="production-backfill.v1",
                observed=observed,
                valid_until=until,
                ibkr_ready=ibkr,
                theta_ready=theta,
                **metrics,
            )
            if databento is not None:
                record.update(
                    schema="production-backfill.v2",
                    databento_ready=databento,
                    realtime_ready=realtime,
                )
            # A stalled disk or clock step cannot turn an old observation into a fresh one.
            check(observed <= int(time.time()) < until)
            check(0 <= time.monotonic() - now < LIFETIME)
            write(self.path, encode(record))
        except Exception:
            self.reset()


def _waiting(record, now):
    if not record:
        return "missing"
    flags = {"ibkr_ready", "theta_ready", "databento_ready", "realtime_ready"}
    metrics = {
        "observed",
        "valid_until",
        "cpu_bps",
        "load_bps",
        "memory",
        "swap",
        "disk",
        "cache_disk",
        "io_ms",
        "clock_error",
    }
    check(record.keys() == flags | metrics | {"schema"})
    check(all(type(record[key]) is bool for key in flags))
    check(all(type(record[key]) is int and 0 <= record[key] < 2**64 for key in metrics))
    if not 0 < record["observed"] <= now < record["valid_until"] <= record["observed"] + LIFETIME:
        return "stale"
    if not record["realtime_ready"]:
        return "realtime"
    gib = 1 << 30
    if (
        record["cpu_bps"] > 7500
        or record["load_bps"] > 8500
        or record["memory"] < gib
        or record["swap"] > gib // 2
        or min(record["disk"], record["cache_disk"]) < 2 * gib
        or record["io_ms"] > 50
        or record["clock_error"] > 1
    ):
        return "overloaded"
    return None


def status(run, detail, states):
    """Private holder summary. Never copy provider text or server paths to the response."""
    now = int(time.time())
    try:
        sample = decode(read(run / "backfill.json", 4096))
        check(sample["schema"] == "production-backfill.v2")
        host = _waiting(sample, now)
    except (OSError, ValueError, TypeError, KeyError):
        sample, host = {}, "missing"
    coverage = {item["product"]: item for item in detail.get("coverage", [])}
    result = {}
    for source in (
        "ibkr",
        "thetadata",
        "databento",
        "fred",
        "bls",
        "bea",
        "sec",
        "nyfed",
        "cleveland",
        "spf",
        "binance",
        "hyperliquid",
    ):
        key = {"ibkr": "ib", "thetadata": "theta"}.get(source, source)
        flag = "theta_ready" if key == "theta" else source + "_ready"
        try:
            event = decode(read(run / "history-slot" / (source + ".json"), 4096))
            check(
                event["reason"]
                in (
                    "success",
                    "unavailable",
                    "rate_limited",
                    "payment_required",
                    "not_entitled",
                    "unreported",
                    "split_required",
                    "overloaded",
                    "realtime",
                    "stale",
                    "missing",
                    "invalid",
                )
            )
            for name in ("observed", "completed", "last_success", "retry_at"):
                check(type(event[name]) is int and 0 <= event[name] < 2**53)
            check(event["last_success"] <= event["observed"] <= now)
        except (OSError, ValueError, TypeError, KeyError):
            event = {}
        try:
            wait = decode(read(run / "history-slot" / (source + ".waiting"), 256))["observed"]
            busy = type(wait) is int and 0 <= now - wait < INTERVAL
        except (OSError, ValueError, TypeError, KeyError):
            busy = False
        if not event and not busy and key not in ("ib", "theta", "databento"):
            continue
        row = coverage.get("theta" if key == "theta" else source, {})
        reason = "ready"
        if states.get(key) in ("unconfigured", "version", "scope_changed"):
            reason = states[key]
        elif host:
            reason = host
        elif event.get("retry_at", 0) > now:
            reason = "rate_limited"
        elif key in ("ib", "theta", "databento") and sample.get(flag) is not True:
            reason = "unavailable"
        elif busy:
            reason = "busy"
        elif event.get("reason") in ("payment_required", "not_entitled", "unavailable"):
            reason = event["reason"]
        elif (
            event.get("reason") in ("realtime", "unreported", "split_required")
            and now - event["observed"] < LIFETIME
        ):
            reason = event["reason"]
        elif row.get("backlog_by_cause", {}).get("not_entitled"):
            reason = "not_entitled"
        elif row.get("backlog_by_cause", {}).get("pacing"):
            reason = "rate_limited"
        elif key == "databento":
            # The latest provider call can succeed for a different product.
            causes = row.get("backlog_by_cause", {})
            for failure in ("not_entitled", "payment_required", "rate_limited", "unavailable"):
                if any(causes.get(f"{alias}_{failure}") for alias in ("mini", "daily")):
                    reason = failure
                    break
        result[source] = dict(
            reason=reason,
            completed=row.get("completed", event.get("completed", 0)),
            pending=row.get("pending"),
            last_success=row.get("latest_data_at") or event.get("last_success") or None,
        )
    return result
