"""Local observations for finite research work. Never infer idle from a failed probe."""

import ctypes
import os
from pathlib import Path
import platform
import stat
import subprocess
import tempfile
import time

from research_service_config import Blocked, check, decode, external, record, save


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


def monitor_directory(path, owner):
    info = external(path).lstat()
    check(
        stat.S_ISDIR(info.st_mode)
        and info.st_uid == owner
        and stat.S_IMODE(info.st_mode) == 0o2750,
        "monitor_permissions",
    )
    return info


def signal_input(role, now):
    if role.signals_owner is None:
        supplied = record(role.signals)
        check(supplied.pop("schema", None) == "research-signals.v1", "signals_schema")
        return supplied
    # This is the only supported group-readable input. Its directory and inode
    # must be owned by the explicitly pinned producer and closed to group writes.
    path = external(role.signals)
    parent = monitor_directory(path.parent, role.signals_owner)
    with os.fdopen(os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK), "rb") as stream:
        info = os.fstat(stream.fileno())
        check(
            stat.S_ISREG(info.st_mode)
            and info.st_nlink == 1
            and info.st_size <= 4096
            and info.st_uid == parent.st_uid
            and info.st_gid == parent.st_gid
            and stat.S_IMODE(info.st_mode) == 0o640,
            "monitor_permissions",
        )
        supplied = decode(stream.read(4097))
    check(
        type(supplied) is dict and supplied.pop("schema", None) == "research-signals.v2",
        "signals_schema",
    )
    if supplied.get("authorized") is False:
        reason = supplied.get("reason")
        raise Blocked(
            reason
            if reason
            in {
                "protection",
                "signals_stale",
                "permission",
                "data_stale",
                "clock_unsynchronized",
                "user_activity_unknown",
            }
            else "monitor_unavailable"
        )
    until = supplied.get("valid_until")
    check(type(until) is int and now < until <= now + 900, "signals_stale")
    return supplied


def sample(role, key, ids, *, validate_locations=True):
    """Refresh from an authorized supervisor feed or a dedicated offline compute host."""
    if validate_locations:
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
            supplied = signal_input(role, now)
        except FileNotFoundError:
            raise Blocked("signals_missing") from None
        check(
            set(supplied)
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
            }
            | ({"valid_until"} if role.signals_owner is not None else set()),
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
    return supplied


def admission(role, current):
    until = current.get("valid_until")
    if until is not None:
        check(type(until) is int and time.time() < until, "signals_stale")
    check(current["authorized"] is True, "permission")
    for veto, code in (
        (current["protected"], "protection"),
        (current["user_active"], "user_active"),
        (not current["fresh"], "data_stale"),
        (current["clock_error"] > record(role.policy)["max_clock_error"], "clock_error"),
    ):
        if veto:
            return code
    return None


def authorization(role, keys, ids, *, work=False):
    """Return the first absolute cutoff, without extending a measured sample."""
    check(keys, "missing_grant")
    check(role.transport() == ids, "drive_changed")
    until = min(role.approve(key, ids)[1]["expires_at"] for key in keys)
    if role.role == "observer":
        return until
    if not role.offline_host:
        current = sample(role, keys[0], ids, validate_locations=False)
        veto = admission(role, current)
        if work and veto:
            raise Blocked(veto)
        until = min(until, current["observed"] + record(role.policy)["max_sample_age"])
        if "valid_until" in current:
            until = min(until, current["valid_until"])
    if work:
        measured = record(role.root / "sample.json")
        veto = admission(role, measured)
        if veto:
            raise Blocked(veto)
        until = min(until, measured["observed"] + record(role.policy)["max_sample_age"])
        if measured.get("valid_until") is not None:
            until = min(until, measured["valid_until"])
    check(time.time() < until, "signals_stale")
    return until


def observe(role, key, ids):
    supplied = sample(role, key, ids)
    supplied.update(
        io_ms=delay(role.root),
        mounted=True,
        role="sync" if role.role == "publisher" else "research",
    )
    dest = role.home / "measured-input.json"
    save(dest, supplied)
    return dest
