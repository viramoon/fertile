"""Short-lived, owner-only host observations for Finance's two history queues."""

from contextlib import suppress
import os
from pathlib import Path
import re
import shutil
import time

from host_config import check, private_dir, write
from production_policy import encode
from research_signals import clock_error, delay

INTERVAL = 10
LIFETIME = 30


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

    def sample(self, data, cache, *, ibkr, theta):
        """A missing file vetoes promotion. Never extend the life of a stale sample."""
        try:
            now = time.monotonic()
            observed = int(time.time())
            check(observed > 0 and type(ibkr) is bool and type(theta) is bool)
            ready = ibkr, theta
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
            # A stalled disk or clock step cannot turn an old observation into a fresh one.
            check(observed <= int(time.time()) < until)
            check(0 <= time.monotonic() - now < LIFETIME)
            write(self.path, encode(record))
        except Exception:
            self.reset()
