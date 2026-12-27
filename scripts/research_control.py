#!/usr/bin/env python3
"""Local installation owner only. Read one bounded control from stdin, never from Drive."""

import argparse
from contextlib import closing
from importlib import import_module
from dataclasses import asdict
import json
from pathlib import Path
import sqlite3
import sys
import time

sys.path.insert(0, str(Path(__file__).resolve().parent))

from research_admission import (
    V1,
    Refused,
    Request,
    enroll,
    installation,
    name_hash,
    require,
    verified,
)


def legacy_stop(
    root: Path, protocol: str, digest: str, action: str, *, now: int, expected=None
) -> dict:
    """Tighten an existing local v2/v3 request. Never publish or resume from this path."""
    require(action in ("status", "pause", "cancel"), "legacy_restrictions_only")
    require(
        (action == "status" and expected is None)
        or (action != "status" and type(expected) is int and 0 <= expected < 128),
        "invalid_revision",
    )
    verified(digest)
    storage = import_module("fertile_finance.runtime.research.storage")
    ledger = import_module("fertile_finance.runtime.research.ledger")
    evidence = import_module("fertile_finance.core.study_evidence")
    model = import_module("fertile_finance.core.study_request")
    registry = storage.Local(root / "data/research/research-v2", create=False)
    path = registry.root / "requests.sqlite"
    with registry.locked(), closing(ledger.protected_db(path, existing=True)) as db, db:
        db.execute("BEGIN IMMEDIATE" if action != "status" else "BEGIN")
        record = db.execute(
            "SELECT canonical,research_id,version,created FROM requests WHERE digest=?", (digest,)
        ).fetchone()
        require(record is not None, "unknown_request")
        request = evidence.load_request(record[0].encode("utf-8"), digest)
        require(
            request.schema == protocol and (request.research_id, request.version) == record[1:3],
            "identity_conflict",
        )
        changes = [
            model.Control(*row)
            for row in db.execute(
                "SELECT revision,action,value,created FROM controls WHERE digest=? ORDER BY revision",
                (digest,),
            )
        ]
        current = model.Directive.replay(request, changes)
        if expected is not None:
            retry = current.revision == expected + 1 and changes[-1].action == action
            if not retry:
                require(current.revision == expected, "stale_revision")
                require(now >= record[3], "clock_rollback")
                current = model.Directive.replay(
                    request, [*changes, model.Control(expected + 1, action, 0, now)]
                )
                db.execute(
                    "INSERT INTO controls(digest,revision,action,value,created) VALUES(?,?,?,0,?)",
                    (digest, current.revision, action, now),
                )
        return dict(
            state=current.state,
            revision=current.revision,
            scope="local_registry",
            remote_confirmation="unknown",
        )


def unique(pairs):
    require(len(pairs) == len(dict(pairs)), "invalid_control")
    return dict(pairs)


def apply(root: Path, raw: bytes, *, now: int) -> dict:
    require(len(raw) <= 4096, "invalid_control")
    fields = json.loads(raw.decode("utf8"), object_pairs_hook=unique)
    require(isinstance(fields, dict), "invalid_control")
    action = fields.pop("action")
    if fields.get("protocol") in ("research.v2", "research.v3"):
        expected_fields = {"protocol", "sha256"}
        if action != "status":
            expected_fields.add("expected_revision")
        require(fields.keys() == expected_fields, "invalid_control")
        return legacy_stop(
            root,
            fields["protocol"],
            fields["sha256"],
            action,
            now=now,
            expected=fields.get("expected_revision"),
        )
    expected = {
        "initialize": {"limit"},
        "balance": set(),
        "publish": {"limit", "expires", "hosted_use"}
        if fields.get("protocol") == V1
        else {"limit", "expires"},
        "status": set(),
        "pause": set(),
        "resume": set(),
        "cancel": set(),
        "revoke": set(),
        "released": {"generation", "receipt_sha"},
        "settle": {"generation", "receipt_sha", "meter_sha", "charged"},
    }
    require(action in expected, "unknown_control")
    owner = installation(root)
    if action in ("initialize", "balance"):
        require(fields.keys() == expected[action], "invalid_control")
        if action == "initialize":
            owner = enroll(root, fields["limit"], now=now)
        balance = owner.balance(now=now)
        return {**asdict(balance), "available_micro_cu": balance.available_micro_cu}
    request = Request(fields.pop("protocol"), name_hash(fields.pop("id")), fields.pop("sha256"))
    require(fields.keys() == expected[action], "invalid_control")
    if action == "publish":
        owner.publish(request, now=now, **fields)
    elif action == "released":
        owner.released(request, now=now, **fields)
    elif action == "settle":
        owner.settle(request, now=now, **fields)
    elif action != "status":
        owner.control(request, action, now=now)
    return dict(owner.status(request, now=now))


def main():
    parser = argparse.ArgumentParser(description=__doc__, allow_abbrev=False)
    parser.add_argument("--root", type=Path, required=True)
    args = parser.parse_args()
    try:
        result = apply(args.root, sys.stdin.buffer.read(4097), now=time.time_ns() // 1_000_000_000)
    except Refused as exc:
        print(json.dumps({"error": str(exc)}))
        return 2
    except (OSError, ValueError, TypeError, KeyError, RuntimeError, ImportError, sqlite3.Error):
        print('{"error":"control_unavailable"}')
        return 2
    print(json.dumps(result, sort_keys=True))
    return 0


if __name__ == "__main__":
    repo = Path(__file__).resolve().parents[1]
    base = repo if (repo / ".git").exists() else repo.parent
    sys.path.insert(0, str(base / "finance/python"))
    raise SystemExit(main())
