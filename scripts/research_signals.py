"""Local observations for finite research work. Never infer idle from a failed probe."""

import ctypes
import os
from pathlib import Path
import platform
import subprocess
import tempfile
import time

from research_service_config import Blocked, check, record, save


def clock_error():
    """Read Linux kernel NTP error bounds, never issue a clock adjustment."""
    check(platform.system() == "Linux" and platform.machine() == "x86_64", "unsupported_clock")

    # linux/timex.h on the supported Linux x86_64 ABI. modes=0 is read-only.
    class Timex(ctypes.Structure):
        _fields_ = [
            ("modes", ctypes.c_uint),
            ("offset", ctypes.c_long),
            ("freq", ctypes.c_long),
            ("maxerror", ctypes.c_long),
            ("esterror", ctypes.c_long),
            ("status", ctypes.c_int),
            ("reserved", ctypes.c_byte * 256),
        ]

    sample = Timex()
    state = ctypes.CDLL(None).adjtimex(ctypes.byref(sample))
    check(
        0 <= state < 5
        and not sample.status & (0x40 | 0x1000)
        and min(sample.maxerror, sample.esterror) >= 0,
        "clock_unsynchronized",
    )
    return (max(sample.maxerror, sample.esterror) + 999999) // 1000000


def active():
    # Query only the host-wide idle hint. No account, process or session enumeration.
    try:
        value = subprocess.check_output(
            [
                "/usr/bin/busctl",
                "--system",
                "get-property",
                "org.freedesktop.login1",
                "/org/freedesktop/login1",
                "org.freedesktop.login1.Manager",
                "IdleHint",
            ],
            env={"PATH": os.defpath},
            timeout=3,
            stdin=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        ).strip()
    except (OSError, subprocess.SubprocessError):
        raise Blocked("user_activity_unknown") from None
    check(value in {b"b true", b"b false"}, "user_activity_unknown")
    return value != b"b true"


def delay(root):
    start = time.monotonic_ns()
    with tempfile.NamedTemporaryFile(dir=root) as probe:
        probe.write(b"1")
        probe.flush()
        os.fsync(probe.fileno())
    return (time.monotonic_ns() - start + 999999) // 1000000


def observe(role, key, ids):
    """Refresh from an authorized supervisor feed or a dedicated offline compute host."""
    role.locations()
    _, grant = role.approve(key, ids)
    now = int(time.time())
    if role.offline_host:
        # Explicitly dedicated to immutable, expiring historical snapshots. There is
        # no live feed, trading queue or account on this host. Still enforce the
        # market calendar, local I/O, CPU, user activity and the kernel clock.
        check(grant["expires_at"] > now, "grant_expired")
        supplied = {
            "observed": now,
            "clock_error": clock_error(),
            "user_active": active(),
            "protected": False,
            "fresh": True,
            "authorized": True,
            "backlog": 0,
            "decision_ms": 0,
        }
    else:
        # The trusted writer is outside the request/transport boundary. Its original
        # timestamp and vetoes cannot be overwritten by a newer local OS sample.
        try:
            supplied = record(role.signals)
        except FileNotFoundError:
            raise Blocked("signals_missing") from None
        check(
            supplied.pop("schema", None) == "research-signals.v1"
            and set(supplied)
            == {
                "observed",
                "clock_error",
                "user_active",
                "protected",
                "fresh",
                "authorized",
                "backlog",
                "decision_ms",
                "feed_age_ms",
            },
            "signals_schema",
        )
        observed = supplied["observed"]
        check(
            type(observed) is int and 0 <= now - observed <= record(role.policy)["max_sample_age"],
            "signals_stale",
        )
        check(
            all(
                type(supplied[k]) is bool
                for k in ("user_active", "protected", "fresh", "authorized")
            )
            and all(
                type(supplied[k]) is int and 0 <= supplied[k] <= 2**60
                for k in ("feed_age_ms", "backlog", "decision_ms", "clock_error")
            ),
            "signals_schema",
        )
        supplied["feed_age_ms"] += 1000 * (now - observed)
    supplied.update(
        io_ms=delay(role.root),
        mounted=True,
        role="sync" if role.role == "publisher" else "research",
    )
    dest = role.home / "measured-input.json"
    save(dest, supplied)
    return dest
