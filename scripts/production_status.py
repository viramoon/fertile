"""Numeric summaries of local evidence. No raw records or driver errors leave this process."""

from contextlib import closing
import os
import shutil
import sqlite3
import stat
import time

from host_config import check

MIB = 1024**2
IB = """SELECT min(CASE WHEN actual>0 THEN day END),max(CASE WHEN actual>0 THEN day END),
    sum(state='complete'),sum(state IN ('waiting','running','retry')),sum(state IN ('retry','sparse')),
    sum(state='blocked'),sum(archive IS NOT NULL) FROM jobs WHERE source='ibkr'"""
OPTIONS = """SELECT min(CASE WHEN state='done' THEN day END),max(CASE WHEN state='done' THEN day END),
    sum(state='done'),sum(state IN ('waiting','running','retry')),sum(state IN ('retry','empty')),
    sum(state='blocked'),0 FROM work"""
TAPE = """SELECT min(day),max(day),count(*),sum(archive IS NULL),
    (SELECT count(*) FROM tape_days WHERE interruptions>0 OR conflicts>0 OR invalid>0),0,
    sum(archive IS NOT NULL) FROM tape_series"""
EVENTS = """SELECT date(min(available)/1000000000,'unixepoch'),
    date(max(available)/1000000000,'unixepoch'),count(*),0,0,0,count(*) FROM events"""


def query(path, sql):
    info = path.lstat()
    check(
        path.resolve() == path
        and stat.S_ISREG(info.st_mode)
        and info.st_nlink == 1
        and info.st_uid == os.getuid(),
        "unsafe",
    )
    deadline = time.monotonic() + 4
    with closing(sqlite3.connect(f"{path.as_uri()}?mode=ro", uri=True, timeout=0.5)) as db:
        db.execute("PRAGMA query_only=ON")
        db.execute("PRAGMA trusted_schema=OFF")
        db.set_progress_handler(lambda: int(time.monotonic() > deadline), 10000)
        row = db.execute(sql).fetchone()
        if (
            sql == OPTIONS
            and db.execute(
                "SELECT 1 FROM sqlite_master WHERE type='table' AND name='cold_study'"
            ).fetchone()
        ):
            # The tape release marker is unrelated to option research inputs.
            (count,) = db.execute("SELECT count(*) FROM cold_study").fetchone()
            return (*row[:-1], count)
        return row


def coverage(product, path, sql):
    first, last, *values = query(path, sql)
    return dict(
        product=product,
        first_day=first,
        last_day=last,
        **dict(
            zip(
                ("completed", "pending", "gaps", "blocked", "archived"),
                (n or 0 for n in values),
                strict=True,
            )
        ),
    )


def storage(cache, budget):
    total, _, free = shutil.disk_usage(cache)
    size = 0
    for parent, _, files in os.walk(cache, followlinks=False):
        for name in files:
            try:
                info = os.stat(os.path.join(parent, name), follow_symlinks=False)
            except FileNotFoundError:
                continue
            if stat.S_ISREG(info.st_mode):
                size += info.st_blocks * 512
    return dict(
        budget_mib=budget * 1024,
        used_mib=(size + MIB - 1) // MIB,
        free_mib=free // MIB,
        total_mib=total // MIB,
    )


def observe(ledger, cache, budget):
    rows = []
    errors = set()
    symbols = 0
    for key, name, sql in (
        ("ibkr", "minutes-v1.sqlite", IB),
        ("theta", "options-v1.sqlite", OPTIONS),
        ("flow", "tape-v1.sqlite", TAPE),
    ):
        try:
            path = ledger / name
            if path.exists():
                if key == "ibkr":
                    symbols = query(path, "SELECT count(*) FROM listings WHERE until_day IS NULL")[
                        0
                    ]
                rows.append(coverage(key, path, sql))
        except (OSError, sqlite3.Error, ValueError):
            errors.add("ibkr" if key == "ibkr" else "options")
    return dict(symbols=symbols, storage=storage(cache, budget), coverage=rows), errors
