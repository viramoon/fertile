"""Private, local v4 study projection. Never runs a task, changes a bill or writes to Drive."""

import argparse
from contextlib import closing
from datetime import datetime, timedelta
from hashlib import sha256
from importlib import import_module
import json
import os
from pathlib import Path
import re
import sqlite3
import sys

ROOT = Path(__file__).resolve().parents[1]
if __name__ == "__main__":
    sys.path[:0] = [str(ROOT / "scripts"), str(ROOT / "finance/python")]

from research_admission import require, verified

FINAL = {"failed", "terminated", "succeeded", "cancelled", "timed_out"}
# Measurements bound to an approved program; only these can carry verified proofs.
PROGRAMS = ("column_sum", "neural_training", "matrix_compute")
DDL = """
CREATE TABLE IF NOT EXISTS study(id TEXT, rev INTEGER, digest TEXT, PRIMARY KEY(id, rev));
CREATE TABLE IF NOT EXISTS links(id TEXT, rev INTEGER, plan TEXT, PRIMARY KEY(id, rev, plan));
CREATE TABLE IF NOT EXISTS facts(plan TEXT, event TEXT, value TEXT, PRIMARY KEY(plan,event,value));
CREATE TABLE IF NOT EXISTS attempts(id TEXT PRIMARY KEY, plan TEXT, shard TEXT, kind TEXT,
    stamp TEXT, status TEXT, released INTEGER, output TEXT);
CREATE TABLE IF NOT EXISTS proofs(id TEXT PRIMARY KEY, purpose TEXT, simulated INTEGER,
    program TEXT, inputs TEXT, engine TEXT, confirmed INTEGER);
"""


def unique(items):
    result = dict(items)
    require(len(items) == len(result), "duplicate_field")
    return result


def canonical(raw):
    v4 = import_module("fertile_finance.core.study_v4")
    return v4.StudyRequestV4.from_dict(v4.decode_strict_json(raw)).key


def link(db, record):
    require(record["schema"] in ("research-record.v1", "research-record.v2"), "unknown_study")
    ident, rev = record["research_id"], record["revision"]
    require(re.fullmatch(r"R-[a-f0-9]{32}", ident) and type(rev) is int and rev > 0, "bad_revision")
    key = sha256(json.dumps(record, sort_keys=True, separators=(",", ":")).encode()).hexdigest()
    old = db.execute(
        "SELECT rev,digest FROM study WHERE id=? ORDER BY rev DESC LIMIT 1", (ident,)
    ).fetchone()
    if old and old[0] == rev:
        require(old[1] == key, "forked_study")
    else:
        previous, parent = old or (0, None)
        require(rev == previous + 1 and record["parent"] == parent, "missing_parent")
        db.execute("INSERT INTO study VALUES(?,?,?)", (ident, rev, key))
        for task in record["tasks"]:
            db.execute(
                "INSERT OR IGNORE INTO links VALUES(?,?,?)",
                (ident, rev, verified(task["manifest_sha256"])),
            )
    return ident


def evidence(db, attempt, row):
    """Preserve the purpose of the measurement, not just session completion."""
    purpose = row["compute_type"]
    simulated = row.get("simulated")
    confirmed = row.get("computation_verified", False)
    engine = row.get("engine")
    require(type(confirmed) is bool and (simulated is None or type(simulated) is bool), "bad_proof")
    require(
        engine in (None, "remote_cpu", "remote_gpu")
        or (engine == "local_cpu" and simulated is True and purpose == "neural_training"),
        "bad_engine",
    )
    program = row.get("program_sha256") if purpose in PROGRAMS else None
    inputs = row.get("input_sha256")
    for key in (program, inputs):
        if key is not None:
            verified(key)
    if confirmed:
        require(
            purpose in PROGRAMS
            and simulated is False
            and engine
            and program
            and inputs
            and row.get("output_sha256")
            and row.get("release_confirmed") is True
            and row["status"] == "succeeded",
            "incomplete_proof",
        )
    new = [None if purpose == "matrix_shard" else purpose, simulated, program, inputs, engine]
    old = db.execute(
        "SELECT purpose,simulated,program,inputs,engine,confirmed FROM proofs WHERE id=?",
        (attempt,),
    ).fetchone()
    if old:
        for idx, current in enumerate(new):
            require(old[idx] is None or current is None or old[idx] == current, "proof_conflict")
            if current is None:
                new[idx] = old[idx]
        confirmed = confirmed or bool(old[-1])
    db.execute("INSERT OR REPLACE INTO proofs VALUES(?,?,?,?,?,?,?)", (attempt, *new, confirmed))


def observe(db, row):
    require(
        row["schema"] == "research-execution.v1"
        and row["compute_type"] in ("matrix_shard", "legacy", "validation", *PROGRAMS)
        and row["node"] == "colab_dispatcher",
        "unsupported_receipt",
    )
    plan, shard, attempt = (verified(row[x]) for x in ("manifest_sha256", "task_id", "attempt_id"))
    kind = row["kind"]
    require(kind in ("research", "debug", "synthetic", "acceptance"), "bad_kind")
    moment = datetime.fromisoformat(row["updated_at"])
    require(moment.utcoffset() == timedelta(0), "not_utc")
    stamp = moment.isoformat(timespec="microseconds")
    status = row["status"]
    require(status in FINAL | {"running", "pending"}, "bad_status")
    released, output = row.get("release_confirmed"), row.get("output_sha256")
    require(released is None or type(released) is bool, "bad_release")
    if output is not None:
        verified(output)
    evidence(db, attempt, row)
    prior = db.execute("SELECT * FROM attempts WHERE id=?", (attempt,)).fetchone()
    if prior:
        require(tuple(prior[1:4]) == (plan, shard, kind), "attempt_collision")
        before, previous, release, artifact = prior[4:]
        require(not (artifact and output and artifact != output), "output_conflict")
        output = artifact or output
        if previous in FINAL and status in FINAL:
            require(previous == status, "terminal_conflict")
        if previous in FINAL or (status not in FINAL and (before, previous) > (stamp, status)):
            status = previous
        stamp = max(before, stamp)
        # A shard receipt can predate or follow the same session's release receipt.
        released = (
            True if release or released else False if release == 0 or released is False else None
        )
    db.execute(
        "INSERT OR REPLACE INTO attempts VALUES(?,?,?,?,?,?,?,?)",
        (attempt, plan, shard, kind, stamp, status, released, output),
    )


def snapshot(db, ident):
    rows = db.execute("SELECT rev,digest FROM study WHERE id=? ORDER BY rev", (ident,)).fetchall()
    require(rows, "unknown_study")
    plans = {}
    for key, rev in db.execute("SELECT plan,rev FROM links WHERE id=? ORDER BY rev,plan", (ident,)):
        plans.setdefault(key, dict(revisions=[], evidence={}, shards={}))["revisions"].append(rev)
    for plan, info in plans.items():
        for event, value in db.execute(
            "SELECT event,value FROM facts WHERE plan=? ORDER BY event,value", (plan,)
        ):
            info["evidence"].setdefault(event, []).append(value)
        for row in db.execute(
            """SELECT id,shard,kind,status,released,output,purpose,simulated,program,inputs,engine,confirmed
            FROM attempts LEFT JOIN proofs USING(id) WHERE plan=? ORDER BY shard,id""",
            (plan,),
        ):
            (
                attempt,
                shard,
                kind,
                status,
                released,
                output,
                purpose,
                simulated,
                program,
                inputs,
                engine,
                confirmed,
            ) = row
            info["shards"].setdefault(shard, {})[attempt] = dict(
                kind=kind,
                status=status,
                release_confirmed=None if released is None else bool(released),
                output_sha256=output,
                compute_type=purpose or "matrix_shard",
                simulated=None if simulated is None else bool(simulated),
                program_sha256=program,
                input_sha256=inputs,
                engine=engine,
                computation_verified=bool(confirmed),
            )
    shards = [group for plan in plans.values() for group in plan["shards"].values()]
    return dict(
        study=ident,
        revision=rows[-1][0],
        digest=rows[-1][1],
        plans=plans,
        calculations=sum(
            bool(p["shards"] or {"published", "delivered", "report"} & p["evidence"].keys())
            for p in plans.values()
        ),
        observed_shards=len(shards),
        attempts=sum(map(len, shards)),
    )


def update(root, *, record=None, ident=None, events=(), receipts=()):
    root = root.absolute()
    require(
        root.resolve() == root
        and root.is_dir()
        and not root.is_relative_to(ROOT)
        and root.stat().st_uid == os.getuid()
        and not root.stat().st_mode & 0o077,
        "private_root",
    )
    path = root / "study-index.v1.sqlite"
    require(
        not path.is_symlink()
        and (
            not path.exists()
            or (
                path.is_file()
                and path.stat().st_nlink == 1
                and path.stat().st_uid == os.getuid()
                and not path.stat().st_mode & 0o077
            )
        ),
        "private_index",
    )
    if not path.exists():
        os.close(os.open(path, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600))
    with closing(sqlite3.connect(path)) as db, db:
        db.execute("PRAGMA trusted_schema=OFF")
        db.executescript(DDL)
        db.execute("BEGIN IMMEDIATE")
        if record:
            ident = link(db, record)
        allowed = {x[0] for x in db.execute("SELECT plan FROM links WHERE id=?", (ident,))}
        for event, raw in events:
            value = sha256(raw).hexdigest()
            if event in ("published", "delivered"):
                key = canonical(raw)
            elif event == "cancelled":
                # Caller records an observed plan-scoped cancellation, never sends one.
                key = verified(raw.decode("ascii"))
            else:
                report = json.loads(raw, object_pairs_hook=unique)
                schemas = {
                    "research-v4-result.v1": "request_digest",
                    "dispatch-report.v1": "plan_digest",
                }
                require(event == "report" and report["schema"] in schemas, "bad_report")
                key = verified(report[schemas[report["schema"]]])
            require(key in allowed, "unlinked_plan")
            db.execute("INSERT OR IGNORE INTO facts VALUES(?,?,?)", (key, event, value))
        for row in receipts:
            require(row["manifest_sha256"] in allowed, "unlinked_plan")
            observe(db, row)
        return snapshot(db, ident)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--root", type=Path, required=True)
    subject = parser.add_mutually_exclusive_group(required=True)
    subject.add_argument("--record", type=Path)
    subject.add_argument("--resume")
    for event in ("published", "delivered", "report", "receipts"):
        parser.add_argument("--" + event, type=Path, action="append", default=[])
    parser.add_argument("--cancelled", action="append", default=[])
    args = parser.parse_args()
    events = [
        (event, path.read_bytes())
        for event in ("published", "delivered", "report")
        for path in getattr(args, event)
    ]
    events.extend(("cancelled", key.encode("ascii")) for key in args.cancelled)
    rows = (
        json.loads(line, object_pairs_hook=unique)
        for path in args.receipts
        for line in path.read_text().splitlines()
        if line.strip()
    )
    record = json.loads(args.record.read_text(), object_pairs_hook=unique) if args.record else None
    print(
        json.dumps(
            update(args.root, record=record, ident=args.resume, events=events, receipts=rows),
            sort_keys=True,
        )
    )


if __name__ == "__main__":
    try:
        main()
    except (
        ValueError,
        KeyError,
        TypeError,
        OSError,
        sqlite3.Error,
        ImportError,
        RuntimeError,
        OverflowError,
    ):
        raise SystemExit("研究索引未更新，请核对授权、修订链、规范计划与回执") from None
