"""Offline cross-check using the three PR worktrees, without changing gitlinks."""

import argparse
from contextlib import closing
from datetime import datetime, timezone, timedelta
from functools import partial
import hashlib
import sqlite3
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))
from diagnostic_events import HOUR, encoded, load, record_checks
from observation_inputs import finance_window
from observation_store import MINUTE, connect, cycle, sync


class MemoryDrive:
    scope = "1" * 64

    def __init__(self):
        self.objects = {}
        self.lost_reply = True

    def put(self, key, data):
        if key in self.objects:
            raise AssertionError("an upload was repeated")
        self.objects[key] = data
        if self.lost_reply:
            self.lost_reply = False
            raise TimeoutError

    def get(self, key):
        return self.objects.get(key)

    def reports(self):
        for name, body in self.objects.items():
            if "/manifests/" in name:
                index = json.loads(body)
                item = self.get(index["key"])
                assert len(item) == index["size"]
                assert hashlib.sha256(item).hexdigest() == index["sha256"]
                yield json.loads(item)


def run(root, sources, receipts, agent):
    def python(*args, module_root=None):
        env = {"PATH": "/usr/bin:/bin", "HOME": str(root), "TMPDIR": str(root)}
        if module_root:
            env["PYTHONPATH"] = str(module_root / "python")
        return subprocess.check_output(
            [sys.executable, "-B", "-S", *args],
            env=env,
            cwd=root,
            text=True,
            timeout=90,
        )

    # Real offline Node CPU demo, in an isolated HOME. Use its actual clock.
    rows = [
        json.loads(line)
        for line in python(
            "-m",
            "fertile_finance.runtime.research.execution_receipts",
            "--demo",
            module_root=receipts,
        ).splitlines()
    ]
    assert len(rows) >= 2 and all(r["kind"] == "synthetic" for r in rows)
    last = max(datetime.fromisoformat(r["updated_at"]) for r in rows)
    end = last.replace(minute=0, second=0, microsecond=0) + timedelta(hours=1)
    if end - last < timedelta(seconds=2):
        end += timedelta(hours=1)
    cutoff = end.isoformat().replace("+00:00", "Z")
    start = int(end.timestamp()) * 1000 - HOUR
    conf = load(root, {"FERTILE_RUN_MODE": "observation"})
    sources_dir = conf.directory / "sources"
    sources_dir.mkdir(mode=0o700, parents=True)
    conf.directory.chmod(0o700)
    # Model the standard release layout with separate source and receipt PRs.
    release = root / "current"
    (release / "runtime/venv/bin").mkdir(parents=True)
    (release / "runtime/venv/bin/python").symlink_to(sys.executable)
    (release / "finance").symlink_to(sources, target_is_directory=True)
    python(
        "-c",
        """
from pathlib import Path
from fertile_finance.core.source_events import record
import sys
for num,outcome in enumerate(('disconnect','timeout','timeout','success','rate_limit','permission')):
    assert record('ibkr_history',outcome,at_ms=int(sys.argv[2])+1000*num,root=Path(sys.argv[1]),backlog=2)
""",
        sources_dir,
        str(start),
        module_root=sources,
    )
    record_checks(
        conf,
        {"market:fresh": {"state": "failed", "detail": "PRIVATE_EXAMPLE"}},
        start + 1000,
        1,
    )
    record_checks(conf, {"market:fresh": {"state": "ok"}}, start + 2000, 1)
    # Synthetic partition observations and two distinct visibility partitions.
    radar = conf.data / "market-radar"
    radar.mkdir(mode=0o700)
    with closing(sqlite3.connect(radar / "minutes-v1.sqlite")) as ledger:
        ledger.executescript((sources / "sql/market-minutes.sql").read_text())
        ledger.executemany(
            """INSERT INTO jobs(day,symbol,venue,asset,source,expected,actual,state,cause,updated_ns,archive)
                VALUES('2026-03-20',?,'TEST','stock','ibkr',390,?,?,?,?,?)""",
            [
                (
                    "PRIVATE_EXAMPLE",
                    390,
                    "complete",
                    None,
                    start * 1000000,
                    "synthetic",
                ),
                ("TEST-B", 12, "retry", "partial", start * 1000000, None),
                ("TEST-C", 0, "blocked", "not_entitled", start * 1000000, None),
            ],
        )
        ledger.commit()
    cache = root / "cache/history"
    state = cache / "research-snapshot"
    state.mkdir(mode=0o700, parents=True)
    with closing(sqlite3.connect(cache / "cache.sqlite3")) as archive:
        archive.execute("CREATE TABLE cache(key,series,day,receipt,touched)")
        archive.execute(
            "INSERT INTO cache VALUES('synthetic','ibkr.underlying.bars.1m',NULL,?,NULL)",
            (encoded({"available": (start + 1) * 1000000}).strip(),),
        )
        archive.commit()
    with closing(sqlite3.connect(state / "publish_watermarks.sqlite3")) as marks:
        marks.execute(
            "CREATE TABLE publish_watermarks(kind,object_id,visibility_partition,updated_at_ns,max_first_available_ts_ns)"
        )
        marks.executemany(
            "INSERT INTO publish_watermarks VALUES('dataset_bars','us/core',?,?,NULL)",
            [("dev", (start + 2) * 1000000), ("holdout", (start + 3) * 1000000)],
        )
        marks.commit()
    export = partial(finance_window, history_cache_root=cache)
    remote = MemoryDrive()

    def sampler(*args):
        return dict(
            host={"queued": 1}, checks={"market:fresh": "ok"}, services={}, coverage={}
        ), {}

    with closing(connect(conf)) as db:
        cycle(
            db,
            conf,
            start + MINUTE * 3,
            sources=sources_dir,
            sampler=sampler,
            export=export,
        )
        cycle(
            db,
            conf,
            start + HOUR + MINUTE * 3,
            sources=sources_dir,
            sampler=sampler,
            export=export,
        )
        assert sync(db, remote, start + HOUR + MINUTE * 4)["failed"] == 1
    with closing(connect(conf)) as db:
        assert sync(db, remote, start + HOUR + MINUTE * 6, limit=100)["pending"] == 0
    observations = list(remote.reports())
    assert b"PRIVATE_EXAMPLE" not in b"".join(remote.objects.values())
    assert any(
        o.get("code") == "timeout" and o["count"] == 2 and o["recovered_ms"]
        for o in observations
    )

    hourly = next(
        o
        for o in observations
        if o.get("period") == "hourly" and o["start_ms"] == start
    )
    item = hourly["collection"][0]
    assert (
        item["verified_archive_ms"] == start + 1
        and item["research_snapshot_ms"] == start + 2
    )
    assert item["states"] == {"verified": 1, "partial": 1, "permission": 1}
    assert item["causes"] == {"partial": 1, "permission": 1}
    review = agent / "scripts/research_review.py"
    journal = agent / "scripts/research_journal.py"
    data = json.loads(python(review, "--example", "--end", cutoff))
    data["observations"] = observations
    data["receipts"] = rows
    studies = data["studies"]
    studies[0]["tasks"] = [
        dict(task_id=t, manifest_sha256=m)
        for t, m in sorted({(r["task_id"], r["manifest_sha256"]) for r in rows})
    ]
    studies[0]["finished_at"] = studies[0]["updated_at"] = (
        (end - timedelta(seconds=1)).isoformat().replace("+00:00", "Z")
    )
    private = root / "journal"
    private.mkdir(mode=0o700)
    for i, study in enumerate(studies):
        path = root / "record.json"
        path.write_bytes(encoded(study))
        python(journal, "--root", private, "--append", path)
        continued = json.loads(
            python(journal, "--root", private, "--resume", study["research_id"])
        )
        assert continued["record"] == study
        studies[i] = continued["record"]
    payload = root / "input.json"
    payload.write_bytes(encoded(data))
    result = json.loads(
        python(review, "--input", payload, "--end", cutoff, "--kind", "synthetic")
    )
    day, week = result["daily"], result["weekly"]
    assert day["hours_observed"] == 1 and day["evidence"] == "partial"
    assert day["sources"]["ibkr_history"]["errors"]["timeout"] == 2
    assert day["system"]["attempts"] == week["system"]["attempts"] == len(rows)
    assert week["studies"]["started"] == 2 and week["studies"]["falsified"] == 1
    assert (
        day["last_collection_by_product"]["ib"]["statistical_validity"]
        == "not_evaluated"
    )
    assert week["studies"]["waiting_ms"] == 10800000
    assert week["recommendations"] and day["recommendations"]
    return result


if __name__ == "__main__":
    os.umask(0o077)
    parser = argparse.ArgumentParser(description=__doc__)
    for name in ("sources", "receipts", "agent"):
        parser.add_argument("--" + name, required=True, type=Path)
    args = parser.parse_args()
    with tempfile.TemporaryDirectory() as tmp:
        result = run(
            Path(tmp),
            args.sources.resolve(),
            args.receipts.resolve(),
            args.agent.resolve(),
        )
    print(json.dumps(result, ensure_ascii=False, indent=2))
