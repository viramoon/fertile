"""Exercise stopped replica verification with the installed engines and an isolated fixture."""

from contextlib import closing
import json
import os
from pathlib import Path
import sqlite3
import subprocess
import sys
import tempfile
from types import SimpleNamespace
from unittest.mock import patch


def require(value, label):
    if not value:
        raise AssertionError(label)


def exercise(release, base):
    sys.path[:0] = [str(release / "fertile/scripts"), str(release / "finance/python")]
    from fertile_finance.runtime.research import package, reporting
    from fertile_finance.runtime.research.exchange import Exchange
    from fertile_finance.runtime.research.storage import Local
    from research_bridge import prepare_projection
    from research_service_config import Blocked

    def run(*args, body=None, pending_verification=False):
        result = subprocess.run(
            [
                sys.executable,
                "-I",
                "-B",
                release / "fertile/scripts/research.py",
                "--release",
                release,
                *map(str, args),
            ],
            input=json.dumps(body).encode() if body else b"",
            cwd=base,
            env={"PATH": os.defpath, "LANG": "C.UTF-8"},
            timeout=30,
            stdout=subprocess.PIPE,
            check=False,
        )
        require(
            result.returncode == int(pending_verification), "unexpected command outcome"
        )
        payload = json.loads(result.stdout)
        if pending_verification:
            require(
                payload["studies"] == {key: "review"},
                "unverified revision not held for review",
            )
        return payload

    inbox, mirror = base / "publisher-inbox", base / "private-projection"
    inbox.mkdir()
    mirror.mkdir()
    evaluator = base / "evaluator"
    remote = base / "exchange"
    document = run("example", "--template", "intraday-direction-v1")
    spec = json.loads(document["content"])
    sys.path.insert(0, str(Path(__file__).resolve().parent))
    from historical_studies import HistoricalStudies
    history = HistoricalStudies(release, inbox)
    key = history.seed(document)["plan"]["digest"]
    options = ["--fixture", remote, "--request", key]
    role = SimpleNamespace(
        replica=True,
        role="evaluator",
        observe_only=False,
        projection=mirror,
        release=release,
        approve=lambda *_: (None, spec),
        transport=lambda: None,
    )

    def publish(*flags, pending=False):
        run(
            "sync",
            *options,
            "--root",
            base / "publisher",
            "--registry",
            inbox,
            *flags,
            pending_verification=pending,
        )

    def control(revision, action):
        history.append(
            {
                "digest": key,
                "expected_revision": revision - 1,
                "action": action,
                "value": 3 if action == "priority" else 0,
            },
        )
        publish("--stops-only")
        publish(pending=action != "cancel")

    def progress():
        return run("list", inbox)["items"][0]["progress"]

    def verify(revision):
        require(
            prepare_projection(role, ex, key) == {"revision": revision}, "wrong prefix"
        )
        run(
            "sync",
            *options,
            "--registry",
            mirror,
            "--root",
            evaluator,
            "--verify",
            "--verify-existing",
        )
        publish()
        item = progress()
        require(
            item["status"] == "complete" and item["revision"] == revision,
            "stale summary",
        )
        return item["report"]

    def rejected(exchange):
        try:
            prepare_projection(role, exchange, key)
        except Blocked:
            return
        raise AssertionError("stopped projection accepted unverified evidence")

    publish()
    run(
        "worker",
        *options,
        "--root",
        base / "worker",
        "--phase",
        "candidate",
        "--steps",
        3,
    )
    run("worker", *options, "--root", evaluator, "--steps", 1)
    ex = Exchange.connect(Local(evaluator), None, remote)
    report = verify(0)
    ledger = evaluator / "charges.sqlite"
    registry = mirror / "research-v2/requests.sqlite"

    def costs():
        with closing(sqlite3.connect(ledger)) as db:
            return tuple(
                db.execute(f"SELECT * FROM {table} ORDER BY rowid").fetchall()
                for table in ("charges", "checks", "reveals", "inputs", "outbox")
            )

    initial = costs()
    require([len(rows) for rows in initial[:3]] == [1, 1, 1], "initial evaluation")
    control(1, "priority")
    require(verify(1) == report, "active replay")
    control(2, "pause")
    require(progress()["status"] != "complete", "publisher trusted an earlier revision")
    cold = Local(base / "cold")
    rejected(Exchange.connect(cold, None, remote))
    require(
        not (cold.root / "charges.sqlite").exists(), "created a fresh evaluation ledger"
    )
    with patch.object(role, "approve", side_effect=Blocked("missing_grant")):
        rejected(ex)
    # Only a typed signal from the loaded engine can report a restart.
    class EngineChanged(ValueError):
        pass

    changed = getattr(package, "EngineChanged", EngineChanged)
    with patch.object(package, "EngineChanged", changed, create=True):
        for error, reason in (
            (changed("synthetic"), "restart_required"),
            (ValueError("restart_required"), "audit_conflict"),
        ):
            with patch.object(reporting, "verify_final", side_effect=error):
                try:
                    prepare_projection(role, ex, key)
                except Blocked as refusal:
                    require(str(refusal) == reason, "incorrect verification diagnosis")
                else:
                    raise AssertionError("failed replay accepted")
    (marker,) = evaluator.glob("replayed-*.json")
    proof = evaluator / f"report-{report}.json"
    receipt = ex.outputs.root / (
        "v2-result-" + json.loads(proof.read_bytes())["receipt"] + ".json"
    )
    for file in (marker, proof, receipt):
        saved = base / "withheld"
        file.rename(saved)
        try:
            rejected(ex)
            if file != receipt:
                file.write_bytes(b"{}")
                rejected(ex)
        finally:
            saved.replace(file)
    for database, table, field, bad in (
        (ledger, "checks", "outcome", "interrupted"),
        (ledger, "charges", "state", "expired"),
        (ledger, "reveals", "cohort", "0" * 64),
        (registry, "controls", "value", 4),
        (registry, "requests", "canonical", "{}"),
    ):
        with closing(sqlite3.connect(database)) as db:
            (prior,) = db.execute(f"SELECT {field} FROM {table}").fetchall()
            with db:
                db.execute(f"UPDATE {table} SET {field}=?", (bad,))
            try:
                rejected(ex)
            finally:
                with db:
                    db.execute(f"UPDATE {table} SET {field}=?", prior)
    with closing(sqlite3.connect(registry)) as db:
        require(
            db.execute("SELECT revision FROM controls").fetchall() == [(1,)],
            "partial suffix",
        )
    require(verify(2) == report, "paused replay")
    control(3, "resume")
    control(4, "lower_budget")
    require(verify(4) == report, "zero budget replay")
    control(5, "cancel")
    rejected(ex)
    require(progress()["status"] == "cancelled", "cancelled result reappeared")
    require(costs() == initial, "verification added work, spending or disclosure")
    print("PASS paused and zero-budget proofs, receipt and ledger faults, cancellation")


if __name__ == "__main__":
    os.umask(0o077)
    with tempfile.TemporaryDirectory(prefix="stopped-study.") as directory:
        exercise(Path(sys.argv[1]).resolve(strict=True), Path(directory))
