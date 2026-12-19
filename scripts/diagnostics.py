"""Manage privacy-limited diagnostic segments independently of database backups."""

import argparse
from collections import Counter
import fcntl
import json
import os
from pathlib import Path
import re
import signal
import tempfile
from threading import Event
import time

from backup_crypt import CryptError
from diagnostic_archive import (
    AGE_HEADER,
    audit,
    bind,
    durable,
    fingerprint,
    local,
    pending,
    publish,
    receipt,
    recover,
    scope,
    transport,
    restore,
    valid_receipt,
)
from diagnostic_events import (
    CAP,
    HOUR,
    TRACE,
    EvidenceError,
    bounded,
    load,
    record_checks,
    records,
    require,
    secure_dir,
    secure_open,
    segments,
)
from runtime_root import resolve_root

SEAL_DELAY = 120000
PER_CYCLE = 8
HEARTBEAT = 15 * 60 * 1000
RECHECK = re.compile(r"(finance|system)-([1-9][0-9]{0,7})\.recheck")
PENDING = re.compile(r"(finance|system)-([1-9][0-9]{0,7})\.pending")
RECEIPT = re.compile(r"(finance|system)-([1-9][0-9]{0,7})\.receipt")


def millis():
    return time.time_ns() // 1000000


def cause(error):
    if isinstance(error, EvidenceError):
        return str(error)
    if isinstance(error, CryptError):
        return error.code
    if isinstance(error, (TimeoutError, ConnectionError)):
        return "unreachable"
    if isinstance(error, OSError):
        return "storage"
    return "invalid_data"


def check(conf):
    require(
        conf.root.is_absolute()
        and conf.root.resolve(strict=True) == conf.root
        and conf.data.resolve(strict=True) == conf.data
        and conf.data.is_dir(),
        "unsafe_root",
    )
    if conf.directory.exists() or conf.directory.is_symlink():
        secure_dir(conf.directory)
    directory = conf.directory / "archive"
    binding = None
    if directory.exists() or directory.is_symlink():
        secure_dir(directory)
        lock = directory / "sync.lock"
        if lock.exists() or lock.is_symlink():
            # Preflight must work while the previous service holds this lock.
            with secure_open(lock, maximum=0):
                pass
        local(directory / "status.json")
        binding = local(directory / "binding.json")
    if conf.remote:
        remote = transport(conf)
        with tempfile.TemporaryDirectory() as folder:
            # Only a public test string. This check never connects to Drive.
            plain = Path(folder) / "probe"
            plain.write_bytes(b"diagnostics-v1\n")
            encrypted = Path(folder) / "probe.age"
            if remote.cipher is None:
                raise EvidenceError("key_missing")
            remote.cipher.encrypt(plain, encrypted)
            require(encrypted.read_bytes().startswith(AGE_HEADER), "encryption")
        require(binding is None or binding.get("scope") == scope(remote), "destination_changed")
    return dict(mode=conf.mode, encrypted_remote=bool(conf.remote), retention_days=conf.retention)


def initial(conf, now) -> dict:
    return dict(
        v=1,
        mode=conf.mode,
        encrypted_remote=bool(conf.remote),
        checked_ms=now,
        last_verified_ms=None,
        enabled_since_ms=now,
        heartbeat_ms=0,
        audit_cursor=0,
        audit_ms=0,
        local_bytes=0,
        pending=0,
        published=0,
        expired=0,
        errors=0,
        oldest_pending_ms=None,
        segments=0,
        cursor=0,
        code="ok",
    )


def delay(status, hour):
    status["pending"] += 1
    end = (hour + 1) * HOUR
    status["oldest_pending_ms"] = min(status["oldest_pending_ms"] or end, end)


def process(conf, directory, now, status):
    remote = transport(conf) if conf.remote else None
    sender = bind(directory, remote) if remote else None
    # If an archive was ever configured, disabling it cannot silently turn
    # undelivered input into disposable local-only logs.
    archived = remote or (directory / "binding.json").exists()
    cutoff = now - conf.retention * 24 * HOUR
    attempts = 0

    # A corrupt or unavailable older file must not starve later hours.
    def offset(item):
        return item[0] * 2 + int(item[1] == "system")

    work = {(hour, source): path for hour, source, path in segments(conf.directory)}
    receipts = []
    outstanding = set()
    for entry in directory.iterdir():
        if match := PENDING.fullmatch(entry.name):
            work.setdefault((int(match[2]), match[1]), None)
        elif match := RECHECK.fullmatch(entry.name):
            outstanding.add((int(match[2]), match[1]))
        elif match := RECEIPT.fullmatch(entry.name):
            receipts.append((int(match[2]), match[1]))
    batch = sorted(
        [(hour, source, path) for (hour, source), path in work.items()],
        key=lambda item: (offset(item) <= status["cursor"], offset(item)),
    )
    for hour, source, path in batch:
        status["segments"] += 1
        end = (hour + 1) * HOUR
        try:
            if path is None:
                if not remote or attempts >= PER_CYCLE:
                    delay(status, hour)
                    continue
                attempts += 1
                status["cursor"] = offset((hour, source))
                require(recover(remote, directory, sender, hour, source, now), "source_missing")
                status["published"] += 1
                status["last_verified_ms"] = now
                continue
            info = fingerprint(path)
            status["local_bytes"] += info[4]
            if info[4] >= CAP - 1024:
                status.update(code="log_full", errors=status["errors"] + 1)
            require(hour * HOUR <= now + 10_000, "clock_skew")
            if end + SEAL_DELAY > now:
                continue
            retire = end <= cutoff
            if remote:
                ack = local(receipt(directory, hour, source))
                if ack:
                    valid_receipt(ack, sender, remote, hour, source)
                if (
                    not ack
                    or not ack["confirmed_ms"]
                    or ack["file"] != info
                    or retire
                    or local(pending(directory, hour, source)) is not None
                ):
                    if attempts >= PER_CYCLE:
                        delay(status, hour)
                        continue
                    attempts += 1
                    status["cursor"] = offset((hour, source, path))
                    ack, new = publish(
                        remote, directory, sender, path, source, hour, now, retire=retire
                    )
                    status["published"] += int(new)
                require(ack["confirmed_ms"] and ack["file"] == info, "invalid_receipt")
                status["last_verified_ms"] = max(
                    status["last_verified_ms"] or 0, ack.get("verified_ms", ack["confirmed_ms"])
                )
            elif archived:
                delay(status, hour)
                continue
            if retire:
                require(fingerprint(path) == info, "segment_changed")
                path.unlink()
                status["expired"] += 1
                status["local_bytes"] -= info[4]
        except Exception as error:
            delay(status, hour)
            status["errors"] += 1
            status["code"] = cause(error)
    # Limit extra cloud reads to the latest receipt per stream and one
    # rotating older object each hour. A failed audit is retried on the next
    # cycle and blocks a healthy state. Retention always performs its own check.
    if outstanding and not remote:
        status.update(code="remote_disabled", errors=status["errors"] + 1)
    if (
        remote
        and not status["errors"]
        and (outstanding or (receipts and now - status["audit_ms"] >= HOUR))
    ):
        recent = {}
        for item in sorted(receipts):
            recent[item[1]] = item
        ordered = sorted(
            receipts, key=lambda item: (offset(item) <= status["audit_cursor"], offset(item))
        )
        selected = outstanding or set(recent.values()) | {ordered[0]}
        require(len(selected) <= 3, "invalid_receipt")
        for hour, source in selected:
            marker = directory / f"{source}-{hour}.recheck"
            try:
                # Retry the failing object, even when a newer hour arrives,
                # the worker restarts or the run mode changes.
                if (hour, source) not in outstanding:
                    durable(marker, {"hour": hour, "source": source})
                if audit(remote, directory, sender, hour, source, now):
                    status["last_verified_ms"] = now
                marker.unlink()
            except Exception as error:
                status["errors"] += 1
                status["code"] = cause(error)
        if not status["errors"] and not outstanding:
            status["audit_cursor"] = offset(ordered[0])
            status["audit_ms"] = now
    if status["pending"] and status["code"] == "ok":
        status["code"] = "backlog" if remote else "remote_disabled"


def cycle(conf, now=None, *, heartbeat=False):
    now = millis() if now is None else now
    require(conf.enabled, "disabled")
    base = secure_dir(conf.directory, create=True)
    directory = secure_dir(base / "archive", create=True)
    with secure_open(directory / "sync.lock", os.O_CREAT | os.O_RDWR, maximum=0) as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            raise EvidenceError("worker_active") from None
        status = initial(conf, now)
        try:
            previous = local(directory / "status.json")
            if (
                previous
                and previous.get("encrypted_remote") is bool(conf.remote)
                and previous.get("mode") == conf.mode
            ):
                for key in ("enabled_since_ms", "last_verified_ms", "heartbeat_ms", "audit_ms"):
                    if bounded(previous.get(key), now):
                        status[key] = previous[key]
                for key in ("cursor", "audit_cursor"):
                    if bounded(previous.get(key), 200000000):
                        status[key] = previous[key]
            if heartbeat and (
                status["heartbeat_ms"] // HOUR != now // HOUR
                or now - status["heartbeat_ms"] >= 300000
            ):
                record_checks(conf, {"diagnostics:heartbeat": {"state": "ok"}}, now, 0)
                status["heartbeat_ms"] = now
            process(conf, directory, now, status)
        except Exception as error:
            status.update(errors=status["errors"] + 1, code=cause(error))
        durable(directory / "status.json", status)
    return status


def health(conf, now):
    """Read local state only. Never block healthwatch on a cloud request."""
    if not conf.enabled:
        return None
    try:
        directory = secure_dir(secure_dir(conf.directory) / "archive")
        row = local(directory / "status.json")
        return (
            isinstance(row, dict)
            and row.get("v") == 1
            and row.get("mode") == conf.mode
            and row.get("encrypted_remote") is bool(conf.remote)
            and bounded(row["checked_ms"], now + 10_000)
            and now - row["checked_ms"] < HEARTBEAT
            and row["errors"] == 0
            and (
                not conf.remote
                or now - (row["last_verified_ms"] or row["enabled_since_ms"])
                < 2 * HOUR + SEAL_DELAY
            )
            and row["code"] in ("ok", "backlog")
            and (
                row["pending"] == 0
                or (
                    bounded(row["oldest_pending_ms"], now)
                    and now - row["oldest_pending_ms"] < HEARTBEAT
                )
            )
        )
    except Exception:
        return False


def report(conf, days, trace, now) -> dict:
    require(1 <= days <= 365 and (trace is None or TRACE.fullmatch(trace)), "invalid_query")
    start = now - days * 24 * HOUR
    counts = Counter()
    failed = Counter()
    events = []
    latest = {}
    lost = 0
    first = last = None
    total = 0
    directory = secure_dir(conf.directory)
    for hour, source, path in sorted(segments(directory)):
        if hour < start // HOUR or hour > now // HOUR or (trace and source != "finance"):
            continue
        try:
            with secure_open(path) as stream:
                for row in records(stream, source, hour):
                    at = row["at_ms"]
                    if not start <= at <= now or (trace is not None and row.get("trace") != trace):
                        continue
                    first = min(first or at, at)
                    last = max(last or at, at)
                    total += 1
                    if source == "finance":
                        event = row["phase"] + ":" + row["code"]
                        counts[event] += 1
                        if row.get("trace") and at >= latest.get(event, {}).get("at_ms", 0):
                            latest[event] = {"at_ms": at, "trace": row["trace"]}
                    elif row["code"] == "failed":
                        failed[row["probe"]] += 1
                    elif row["probe"] == "healthwatch:runtime":
                        counts["health:ok"] += 1
                    if trace and len(events) < 1000:
                        events.append(row)
        except (ValueError, OSError):
            lost += 1
    result = dict(
        from_ms=start,
        until_ms=now,
        first_ms=first,
        last_ms=last,
        records=total,
        counts=dict(counts),
        latest_by_event=latest,
        failed_probes=dict(failed),
        invalid_segments=lost,
    )
    if trace:
        result.update(
            events=sorted(events, key=lambda row: row["at_ms"]), truncated=total > len(events)
        )
    return result


def receipts(conf):
    directory = secure_dir(secure_dir(conf.directory) / "archive")
    remote = transport(conf)
    binding = local(directory / "binding.json")
    if not isinstance(binding, dict) or binding.get("scope") != scope(remote):
        raise EvidenceError("destination_changed")
    sender = binding["sender"]
    for path in sorted(directory.iterdir()):
        match = RECEIPT.fullmatch(path.name)
        if match:
            row = local(path)
            if not isinstance(row, dict):
                raise EvidenceError("invalid_receipt")
            key = valid_receipt(row, sender, remote, int(match[2]), match[1])
            if row["confirmed_ms"]:
                yield dict(
                    object=key,
                    confirmed_ms=row["confirmed_ms"],
                    source=row["source"],
                    events=row["count"],
                )


def output(data):
    print(json.dumps(data, sort_keys=True, allow_nan=False), flush=True)


def follow(conf):
    check(conf)
    stop = Event()
    for sig in (signal.SIGTERM, signal.SIGINT):
        signal.signal(sig, lambda *_: stop.set())
    failures = 0
    while not stop.is_set():
        status = cycle(conf, heartbeat=True)
        output(status)
        if status["errors"]:
            failures = min(4, failures + 1)
            pause = 30 * 2**failures
        else:
            failures = 0
            pause = 5 if status["pending"] and conf.remote else 60
        stop.wait(pause)


def main(argv=None):
    os.umask(0o077)
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(dest="action", required=True)
    for name in ("check", "once", "follow", "status", "list", "trace", "report", "restore"):
        cmd = commands.add_parser(name)
        if name in ("trace", "report"):
            cmd.add_argument("--days", type=int, default=30)
        if name == "trace":
            cmd.add_argument("trace")
        if name == "restore":
            cmd.add_argument("object")
            cmd.add_argument("--identity", required=True, type=Path)
            cmd.add_argument("--output", required=True, type=Path)
    args = parser.parse_args(argv)
    try:
        conf = load(resolve_root())
        if args.action == "check":
            output(check(conf))
        elif args.action == "once":
            state = cycle(conf)
            output(state)
            return int(state["errors"] > 0 or state["pending"] > 0)
        elif args.action == "follow":
            follow(conf)
        elif args.action == "status":
            ok = health(conf, millis())
            status = (
                local(secure_dir(secure_dir(conf.directory) / "archive") / "status.json")
                if ok is not None
                and conf.directory.exists()
                and (conf.directory / "archive").exists()
                else None
            )
            output(dict(enabled=conf.enabled, healthy=ok, status=status))
            return int(ok is False)
        elif args.action == "list":
            for item in receipts(conf):
                output(item)
        elif args.action in ("trace", "report"):
            result = report(conf, args.days, getattr(args, "trace", None), millis())
            output(result)
            return int(result["invalid_segments"] > 0 or not result["records"])
        elif args.action == "restore":
            output(restore(conf, args.object, args.identity, args.output))
        return 0
    except Exception as error:
        output(dict(code=cause(error), ok=False))
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
