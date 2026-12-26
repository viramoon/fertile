"""Opt-in observation collector. No control of production, accounts or task execution."""

import argparse
from contextlib import closing
import fcntl
from functools import partial
import json
import os
from pathlib import Path
import signal
import sys
import threading
import time

sys.path.insert(0, str(Path(__file__).resolve().parent))
from diagnostic_events import HOUR, load, require, secure_dir, secure_open, strict_json
from observation_drive import Drive, object_key
from observation_inputs import finance_window
from observation_store import connect, context, cycle, get, set_value, status, sync, sync_state
from runtime_root import resolve_root


def millis():
    return time.time_ns() // 1000000


def output(row):
    print(json.dumps(row, sort_keys=True, allow_nan=False), flush=True)


def upload(db, root, now):
    try:
        return sync(db, Drive(root), now)
    except Exception:
        with db:
            set_value(db, "attempt", now)
            set_value(db, "error", "drive_unavailable_or_unbound")
        return sync_state(db)


def worker(conf, budget, stop):
    while not stop.is_set():
        try:
            with closing(connect(conf, budget)) as db:
                state = upload(db, conf.root, millis())
                delay = 10 if state["pending"] and not state["last_error"] else 60
        except Exception:
            output({"error": "sender_unavailable"})
            delay = 60
        stop.wait(delay)


def follow(db, conf, args, sources):
    stop = threading.Event()
    for sig in (signal.SIGTERM, signal.SIGINT):
        signal.signal(sig, lambda *_: stop.set())
    if args.drive:
        threading.Thread(target=worker, args=(conf, args.max_mib, stop), daemon=True).start()
    while not stop.is_set():
        try:
            output(
                cycle(
                    db,
                    conf,
                    millis(),
                    sources=sources,
                    ledger=args.ledger,
                    kind=args.kind,
                    export=args.export,
                )
            )
        except Exception:
            output({"error": "sampling_failed"})
        stop.wait(max(1, 60 - time.time() % 60))


def main(argv=None):
    os.umask(0o077)
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "action", choices=("context", "once", "follow", "status", "list", "show", "sync", "check")
    )
    parser.add_argument(
        "--drive",
        action="store_true",
        help="authorize publication of retained summaries and new data",
    )
    parser.add_argument(
        "--sources",
        action="store_true",
        help="read private-diagnostics/sources with the active Finance release",
    )
    parser.add_argument(
        "--ledger", type=Path, help="authorized Finance execution ledger for aggregate counts"
    )
    parser.add_argument("--kind", choices=("research", "synthetic", "debug", "acceptance"))
    parser.add_argument(
        "--history-cache-root",
        type=Path,
        help="authorized dual archive receipts and dev snapshot state",
    )
    parser.add_argument("--macro-index-path", type=Path, help="authorized macro index SQLite")
    parser.add_argument("--event-id")
    parser.add_argument("--hours", type=int, default=24)
    parser.add_argument("--max-mib", type=int, default=256)
    args = parser.parse_args(argv)
    if (args.history_cache_root or args.macro_index_path) and not args.sources:
        parser.error("watermarks require --sources")
    args.export = partial(
        finance_window,
        history_cache_root=args.history_cache_root,
        macro_index_path=args.macro_index_path,
    )
    if bool(args.ledger) != bool(args.kind):
        parser.error("--ledger and --kind must be supplied together")
    if not 1 <= args.hours <= 24 * 365 or (args.action == "sync" and not args.drive):
        parser.error("hours must be 1..8760 and sync needs --drive")
    try:
        conf = load(resolve_root())
        require(
            conf.root.resolve(strict=True) == conf.root
            and conf.data.resolve(strict=True) == conf.data
        )
        now = millis()
        sources = secure_dir(conf.directory / "sources") if args.sources else None
        if args.action == "check":
            if args.drive:
                Drive(conf.root)
            output(
                {
                    "profile_checked": args.drive,
                    "diagnostics": conf.enabled,
                    "sources": bool(sources),
                }
            )
            return 0
        with closing(connect(conf, args.max_mib)) as db:
            if args.action == "context":
                output(context(db, args.event_id))
                return 0
            if args.action == "status":
                state = status(db, now)
                output(state)
                return int(
                    not state["fresh"]
                    or state["cleanup_failed"]
                    or state["sync"]["failed"]
                    or bool(state["sync"]["last_error"])
                )
            if args.action in ("list", "show"):
                sender = get(db, "sender")
                for digest, kind, at, body, sent, attempts, error in db.execute(
                    "SELECT digest,kind,at,body,sent,attempts,error FROM objects WHERE at>=? ORDER BY at",
                    (now - args.hours * HOUR,),
                ):
                    if args.action == "show":
                        output(strict_json(body))
                    else:
                        output(
                            dict(
                                key=object_key(kind, sender, at, digest),
                                sha256=digest,
                                verified_ms=sent,
                                attempts=attempts,
                                error=error,
                            )
                        )
                return 0
            lock_path = conf.directory / "observations/owner.lock"
            with secure_open(lock_path, os.O_CREAT | os.O_RDWR, maximum=0) as lock:
                fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
                os.nice(10)
                if args.drive:
                    with db:
                        set_value(db, "retain_pending", True)
                if args.action == "follow":
                    follow(db, conf, args, sources)
                    return 0
                if args.action == "once":
                    cycle(
                        db,
                        conf,
                        now,
                        sources=sources,
                        ledger=args.ledger,
                        kind=args.kind,
                        export=args.export,
                    )
                if args.drive:
                    upload(db, conf.root, now)
                state = status(db, now)
                output(state)
                return int(
                    args.drive
                    and (state["sync"]["pending"] > 0 or bool(state["sync"]["last_error"]))
                )
    except Exception:
        output({"error": "observation_unavailable"})
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
