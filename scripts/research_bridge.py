"""Run private policy and exchange checks under the pinned Finance interpreter."""

from collections import Counter
from contextlib import closing, contextmanager
from dataclasses import asdict
from importlib import import_module
import json
import os
from pathlib import Path
import secrets
import sqlite3
import subprocess
import sys
import time

sys.path.insert(0, str(Path(__file__).resolve().parent))
from research_account import interrupted, written_by
from research_service_config import (
    Blocked,
    DRIVES,
    KEY,
    check,
    decode,
    digest,
    encode,
    load,
    private,
    record,
    save,
)
from research_signals import admission, authorization, sample


def research(module):
    return import_module("fertile_finance.runtime.research." + module)


def check_runtime(role):
    parser = research("distributed").parser()
    key = "0" * 64
    # Negotiate closed options before connecting. Never retry with a broader worker.
    try:
        parser.parse_args(["worker", "--root", ".", "--phase", "candidate", "--request", key])
        if role.role in ("publisher", "evaluator"):
            parser.parse_args(["sync", "--registry", ".", "--root", ".", "--stops-only"])
            parser.parse_args(
                [
                    "sync",
                    "--registry",
                    ".",
                    "--root",
                    ".",
                    "--verify",
                    "--verify-existing",
                    "--request",
                    key,
                ]
            )
    except SystemExit:
        raise Blocked("incompatible_runtime") from None
    if role.role != "observer":
        if role.signals_owner is not None:
            check(
                "valid_until" in research("resources").Sample.__dataclass_fields__,
                "incompatible_runtime",
            )
        policy = research("resources").Policy(**record(role.policy))
        check(
            5 <= policy.max_sample_age <= 900
            and (policy.healthy_samples - 1) * 2 < policy.max_sample_age,
            "sample_cadence",
        )
        if policy.protect_market:
            try:
                import_module("exchange_calendars").get_calendar("XNYS")
            except (ImportError, ValueError, OSError):
                raise Blocked("calendar_unavailable") from None
    help_text = subprocess.check_output(
        [str(role.rclone), "--config", "/dev/null", "backend", "help", "drive"],
        timeout=15,
        stdin=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
    )
    check(b"### copyid" in help_text.splitlines(), "rclone_copyid")
    return {"status": "compatible"}


def probe(role, state, key, *, write):
    """List both roots. Prove writes with fresh, read-by-ID challenges on approved roots only."""
    ids = role.transport()

    def authorized():
        check(role.transport() == ids, "drive_changed")
        role.approve(key, ids)
        if role.role != "observer":
            admission(role, sample(role, key, ids))

    for remote in DRIVES:
        area = research("storage").Drive(state, role.drive, remote)
        area.check = authorized
        try:
            result = json.loads(area._call("lsjson", area.remote, "--stat", "--metadata"))
            # rclone StatJSON synthesizes the remote root after listing it. Its
            # root ID can be omitted. Drive.put still verifies the new file by ID.
            check(
                result["IsDir"] is True and result.get("ID", "") in ("", area.folder_id),
                "drive_root",
            )
            # An empty listing alone does not demonstrate readable file contents.
            # Read an existing challenge by ID, without probing writes on read-only roots.
            proofs = research("exchange").names(area, "research-access-")
            if proofs:
                name = min(proofs)
                value = name.removeprefix("research-access-").removesuffix(".json")
                check(
                    len(value) == 32
                    and area.require(name)
                    == encode({"schema": "research-access.v1", "challenge": value}),
                    "drive_probe",
                )
            if write and remote in role.writes():
                value = secrets.token_hex(16)
                name = "research-access-" + value + ".json"
                area.put(name, encode({"schema": "research-access.v1", "challenge": value}))
        except (OSError, ValueError, KeyError, RuntimeError, TypeError):
            raise Blocked("drive_probe") from None
    return {"status": "connected" if write else "readable"}


def verified_replay(ex, manifest, grant, directive):
    """A stopped study may re-attest a sealed local replay, never start one."""
    check(
        directive.state == "paused" or (directive.state == "active" and not directive.limit),
        "stopped",
    )
    key = manifest.request.key
    ledger = ex.state.root / "charges.sqlite"
    try:
        with audit_db(ledger) as db:
            check_costs(db)
            check(
                db.execute(
                    "SELECT 1 FROM checks WHERE request=? AND outcome='verified' "
                    "AND elapsed_ms IS NOT NULL LIMIT 1",
                    (key,),
                ).fetchone(),
                "stopped",
            )
            view = research("events").View.read(ex, manifest, int(time.time()))
            check(view.directive == directive, "control_changed")
            check(
                view.status == "complete" and view.freeze and view.final_key and view.final,
                "missing_final_receipt",
            )
            disclosure = research("disclosure").disclosure(ex, manifest, view.freeze, grant)
            check(
                db.execute(
                    "SELECT cohort,partition,after,through FROM reveals WHERE key=?",
                    (digest(encode(disclosure)),),
                ).fetchone()
                == tuple(disclosure[k] for k in ("cohort", "partition", "after", "through")),
                "audit_conflict",
            )
            check(
                any(
                    accepted_here(db, key, attempt)
                    for attempt in view.attempts.values()
                    if attempt.state == "accepted"
                    and attempt.last.job.phase == "holdout"
                    and attempt.last.job.branch == view.freeze
                    and attempt.last.result == view.final_key
                ),
                "audit_conflict",
            )
        identity = digest(encode([manifest.key, view.freeze, view.final_key]))
        cached = ex.state.get(f"replayed-{identity}.json")
        check(cached is not None, "stopped")
        # Finance checks the engine, current grant, remote disclosure, receipts
        # and report bytes. A stopped directive forbids its replay fallback.
        report, verdict = research("reporting").verify_final(ex, view, grant, None, None)
        check(cached == encode({"report": report}), "audit_conflict")
        return report, verdict
    except PermissionError:
        raise Blocked("permission") from None
    except (KeyError, ValueError, TypeError, OSError, sqlite3.Error) as error:
        # A changed installation also stops cached verification. Match only
        # the pinned runtime's exception type, never a string in the receipt.
        if type(error) is getattr(research("package"), "EngineChanged", None):
            raise Blocked("restart_required") from None
        raise Blocked("audit_conflict") from None


def accepted_here(db, key, attempt):
    event = attempt.last
    charge = db.execute(
        "SELECT started,device,experiment,state,elapsed_ms,cached FROM charges "
        "WHERE digest=? AND attempt=?",
        (key, event.attempt),
    ).fetchone()
    sent = db.execute(
        "SELECT payload,hash,sent,purpose FROM outbox WHERE digest=? AND name=?",
        (key, f"v2-event-{key}-{event.key}.json"),
    ).fetchone()
    return charge == (
        attempt.first.at,
        event.device,
        event.job.experiment,
        "accepted",
        event.elapsed_ms,
        event.cached,
    ) and sent == (encode(asdict(event)), event.key, 1, "holdout")


def prepare_projection(role, ex, key):
    """Only published requests and their verified control prefix reach this private mirror."""
    check(role.replica and role.role == "evaluator" and not role.observe_only, "role_scope")
    path, approval = role.approve(key, role.transport())
    m = ex.manifests(isolate=True).get(key)
    check(
        m
        and approval["snapshot"] == m.request.snapshot
        and approval["expires_at"] >= m.request.expires_at,
        "publication_missing",
    )
    request = m.request
    registry = role.projection
    with ex.authorized(request, path, "research", "report", "holdout", "publish"):
        directive = ex.directive(request)
        body = encode(asdict(request)).decode()
        proof = None
        if directive.state != "active" or not directive.limit:
            proof = verified_replay(ex, m, path, directive)
        check(digest(body.encode()) == key, "registry_mismatch")
        # This is an evaluator-owned mirror of a verified publication. It
        # cannot accept an arbitrary document or grant a publication.
        directory = research("storage").Local(registry / "research-v2", create=proof is None)
        database = directory.root / "requests.sqlite"
        changes = [(c.revision, c.action, c.value, c.created) for c in directive.changes]
        # Re-issuing historical controls via the API would replace their timestamps.
        # Append only the verified missing suffix to this evaluator-owned projection.
        with (
            closing(research("ledger").protected_db(database, existing=proof is not None)) as db,
            db,
        ):
            if proof is None:
                # The schema is part of the verified release. Never create an
                # inbox on a stopped replica or replace an existing binding.
                schema = role.release / "finance/sql/research-requests.sql"
                db.executescript(schema.read_text(encoding="utf-8"))
            db.execute("BEGIN IMMEDIATE")
            identity = (request.research_id, request.version, body)
            existing = db.execute(
                "SELECT research_id,version,canonical FROM requests WHERE digest=?", (key,)
            ).fetchone()
            if existing is None:
                check(proof is None, "registry_mismatch")
                now = int(time.time())
                check(now < request.expires_at, "publication_missing")
                check(
                    db.execute("SELECT COUNT(*) FROM requests").fetchone()[0] < 64,
                    "registry_mismatch",
                )
                check(
                    db.execute(
                        "SELECT 1 FROM requests WHERE research_id=? AND version=?", identity[:2]
                    ).fetchone()
                    is None,
                    "projection_conflict",
                )
                db.execute(
                    "INSERT INTO requests(digest,research_id,version,canonical,created) VALUES(?,?,?,?,?)",
                    (key, *identity, now),
                )
            else:
                check(existing == identity, "registry_mismatch")
            prior = db.execute(
                "SELECT revision,action,value,created FROM controls WHERE digest=? ORDER BY revision",
                (key,),
            ).fetchall()
            check(prior == changes[: len(prior)], "projection_conflict")
            if proof is not None:
                row = db.execute(
                    "SELECT revision,snapshot FROM summaries WHERE digest=?", (key,)
                ).fetchone()
                if row:
                    summary = decode(row[1])
                    check(
                        summary["revision"] == row[0] <= len(prior)
                        and (summary.get("report"), summary.get("verdict")) == proof
                        and summary["status"] == "complete",
                        "projection_conflict",
                    )
            check(role.approve(key, role.transport()) == (path, approval), "grant_binding")
            check(ex.directive(request) == directive, "control_changed")
            db.executemany(
                "INSERT INTO controls(digest,revision,action,value,created) VALUES(?,?,?,?,?)",
                [(key, *row) for row in changes[len(prior) :]],
            )
        check(ex.directive(request) == directive, "control_changed")
    return {"revision": directive.revision}


@contextmanager
def audit_db(path):
    private(path)
    for suffix in ("-wal", "-shm", "-journal"):
        if os.path.lexists(str(path) + suffix):
            private(Path(str(path) + suffix))
    with closing(sqlite3.connect(path.as_uri() + "?mode=ro", uri=True, timeout=2)) as db:
        db.execute("PRAGMA trusted_schema=OFF")
        db.execute("PRAGMA query_only=ON")
        db.execute("BEGIN")
        check(db.execute("PRAGMA quick_check").fetchall() == [("ok",)], "audit_conflict")
        yield db


def check_costs(db):
    check(research("ledger").reservation_usage(db, require_all=True) is not None, "audit_conflict")
    # Unfinished reservations can retain NULL costs. A credit, malformed
    # value or discarded reservation must never enlarge the remaining cap.
    for query in (
        "SELECT started, elapsed_ms, cpu_ms, gpu_wall_ms FROM charges",
        "SELECT started, elapsed_ms FROM checks",
        "SELECT reserved, started, transferred FROM inputs",
    ):
        for row in db.execute(query):
            check(
                all(item is None or (type(item) is int and 0 <= item <= 2**60) for item in row),
                "audit_conflict",
            )


def acceptance(db, events, event, sent, manifest, directive, through):
    """Match a terminal intent with its charge and, for -1, the actual failed lease."""
    charge = db.execute(
        "SELECT state,elapsed_ms,cached FROM charges WHERE digest=? AND attempt=?",
        (manifest.request.key, event.attempt),
    ).fetchone()
    expected = {-1: "expired", 0: "pending_acceptance", 1: "accepted"}[sent]
    check(charge == (expected, event.elapsed_ms, event.cached), "audit_conflict")
    if sent != -1:
        return
    # Finance first reads back the acceptance and only then considers
    # expiry. Rebuild the entire same-attempt ancestry, including renewals.
    check(
        all(e.sequence == i and delivered == 1 for i, (e, delivered) in enumerate(events[:-1]))
        and event.at <= through
        and all(event.key not in change.observed for change in directive.changes),
        "audit_conflict",
    )
    chain = [e for e, _ in events]
    end = manifest.request.expires_at
    attempt = research("events").Attempt.rebuild(chain, through, directive, end)
    check(attempt.last == event, "audit_conflict")
    # Ledger.deadline uses the last renewal, even for a stale chain. Do
    # not open a writable Ledger or infer expiry from today's wall clock.
    lease = next(e for e in reversed(chain) if e.kind in {"claimed", "renewed"})
    changed = (
        directive.revision > event.revision and directive.changes[event.revision].created <= through
    ) or (
        directive.revision == event.revision
        and directive.state != "active"
        and directive.changes
        and directive.changes[-1].created <= through
    )
    check(changed or through >= min(end, lease.at + lease.lease), "audit_conflict")


def reconcile(role, ex):
    """Read back every witnessed exchange prefix before allowing a cold recovery."""
    ids = role.transport()
    approvals = role.approvals()
    known = set()
    inbox = role.projection / "research-v2/requests.sqlite" if role.projection else None
    if inbox and not os.path.lexists(inbox):
        check(role.replica, "registry_missing")
        # A cold evaluator may have observed the exchange but never seen
        # a final receipt. A projection is created only for verification.
        # The caller separately enforces the archive's exact SQLite inventory.
        inbox = None
    if inbox:
        with audit_db(inbox) as db:
            known.update(key for (key,) in db.execute("SELECT digest FROM requests"))
    charges = role.root / "charges.sqlite"
    through = int(time.time())
    if charges.exists():
        private(charges)
        if os.path.lexists(role.home / "accounting.json"):
            through = written_by(charges, interrupted(role))
        with audit_db(charges) as db:
            check_costs(db)
            if role.replica and inbox is None:
                # A recorded verification implies an earlier projection.
                check(not db.execute("SELECT 1 FROM checks LIMIT 1").fetchone(), "registry_missing")
            known.update(
                key
                for (key,) in db.execute(
                    "SELECT digest FROM charges UNION SELECT digest FROM outbox "
                    "UNION SELECT digest FROM seen UNION SELECT request FROM checks"
                )
            )
    check(known.issubset(approvals), "history_grant_missing")

    def approved():
        authorization(role, approvals, ids)

    approved()
    ex.inputs.check = approved
    ex.outputs.check = approved
    manifests = ex.manifests()
    for key in approvals:
        path, grant = role.approve(key, ids)
        m = manifests.get(key)
        check(m is not None and grant["snapshot"] == m.request.snapshot, "missing_publication")
        with ex.authorized(m.request, path, *grant["purposes"]):
            remote = ex.directive(m.request)
            if "report" in grant["purposes"] or "research" in grant["purposes"]:
                view = research("events").View.read(ex, m, int(time.time()))
                check(view.status != "review", "review_required")
            if "report" in grant["purposes"]:
                summary = research("brief").latest(ex, m)
                check(not summary or summary["revision"] <= remote.revision, "control_conflict")
            if charges.exists():
                with audit_db(charges) as db:
                    claims = {}
                    attempts = {}
                    for name, payload, sha, sent, failures, after in db.execute(
                        "SELECT name,payload,hash,sent,failures,after FROM outbox "
                        "WHERE digest=? ORDER BY id",
                        (key,),
                    ):
                        check(
                            digest(payload) == sha
                            and name.endswith(sha + ".json")
                            and type(sent) is int
                            and sent in (-1, 0, 1)
                            and type(failures) is int
                            and failures >= 0
                            and type(after) is int
                            and after >= 0,
                            "audit_conflict",
                        )
                        terminal = None
                        if name.startswith("v2-event-"):
                            event = research("events").Event.load(decode(payload))
                            check(
                                name == f"v2-event-{key}-{event.key}.json"
                                and event.job.release == m.key
                                and event.lease <= m.plan.attempt_seconds
                                and event.job.phase
                                == ("holdout" if role.role == "evaluator" else "candidate"),
                                "audit_conflict",
                            )
                            chain = attempts.setdefault(event.attempt, [])
                            check(not chain or chain[-1][0].kind != "accepted", "audit_conflict")
                            chain.append((event, sent))
                            if event.kind == "claimed":
                                check(event.attempt not in claims, "audit_conflict")
                                claims[event.attempt] = (
                                    event.at,
                                    event.device,
                                    event.job.experiment,
                                    event.lease,
                                )
                            if event.kind == "accepted":
                                terminal = (chain, event)
                        else:
                            check(name == f"v2-result-{sha}.json", "audit_conflict")
                        check(sent != -1 or terminal is not None, "audit_conflict")
                        other = ex.outputs.get(name)
                        check(
                            (other is None and sent != 1) or (sent != -1 and other == payload),
                            "audit_conflict",
                        )
                        if terminal:
                            acceptance(db, *terminal, sent, m, remote, through)
                    charges_by_attempt = {
                        attempt: (started, device, experiment, seconds)
                        for attempt, started, device, experiment, seconds in db.execute(
                            "SELECT c.attempt,c.started,c.device,c.experiment,r.seconds FROM charges c "
                            "JOIN reservations r ON c.attempt=r.attempt WHERE c.digest=?",
                            (key,),
                        )
                    }
                    check(
                        claims == charges_by_attempt and attempts.keys() == claims.keys(),
                        "audit_conflict",
                    )
            if inbox:
                with audit_db(inbox) as db:
                    rows = db.execute(
                        "SELECT revision,action,value,created FROM controls WHERE digest=? ORDER BY revision",
                        (key,),
                    ).fetchall()
                    changes = [(c.revision, c.action, c.value, c.created) for c in remote.changes]
                    # A private replica may have stopped before a later pause.
                    # It cannot write controls and must extend this exact prefix
                    # before a future verification. The primary must match fully.
                    check(
                        rows == (changes[: len(rows)] if role.replica else changes),
                        "control_conflict",
                    )
    if role.role == "evaluator":
        prior = set()
        if charges.exists():
            private(charges)
            with audit_db(charges) as db:
                prior = {
                    tuple(row)
                    for row in db.execute("SELECT key,cohort,partition,after,through FROM reveals")
                }
        seen = ex.records(ex.outputs, "v2-open-")
        current = {
            (k, item["cohort"], item["partition"], item["after"], item["through"])
            for k, item in seen.items()
        }
        check(prior == current, "exposure_conflict")
    approved()
    return {"status": "reconciled"}


def derive_grants(role, ex, key):
    """Derive request-bound grants for the dedicated publisher's v2/v3 inbox only."""
    ids = role.transport()
    policies = role.active_policy_grants(ids)
    check(any(p.key == key for p in policies), "missing_grant")

    def authorized():
        return authorization(role, [key], ids)

    exchange = research("exchange")
    with exchange.access(ex.inputs, authorized, authorized()):
        manifests = ex.manifests(isolate=True)

    private(role.derived_grants_dir, directory=True)
    known = set(role.approvals())
    limits = record(role.policy)
    denied = Counter()
    with role.policy_ledger() as ledger:
        now = int(time.time())
        # Release expired sessions without erasing any reserved cost from the rolling day.
        with ledger.db:
            ledger.db.execute(
                "UPDATE usage_charges SET state='released', settled_at=? "
                "WHERE state='active' AND derivation_id IN "
                "(SELECT derivation_id FROM derived_grants WHERE expires_at<=?)",
                (now, now),
            )
        for req_key, manifest in sorted(manifests.items()):
            request = manifest.request
            check(KEY.fullmatch(req_key) and req_key == request.key, "grant_binding")
            if req_key in known or request.expires_at <= now:
                continue
            reasons = set()
            for policy in policies:
                # The dedicated exchange's writer is the trusted orchestrator.
                # A remote request cannot supply the submitter or select a grant.
                res = ledger.evaluate_and_derive(
                    policy,
                    request,
                    purpose="research",
                    submitter="research_orchestrator",
                    input_destination=ids[0],
                    output_destination=ids[1],
                    legacy_wall_seconds=limits["attempt_seconds"],
                    now_ts=now,
                )
                if res.approved and res.derived_grant_v2 is not None:
                    save(role.derived_grants_dir / f"{req_key}.json", res.derived_grant_v2)
                    break
                reasons.update(item.split(":", 1)[0] for item in res.missing_items)
            else:
                denied.update(reasons)
    return dict(denied)


def launch(home, operation, key):
    role = load(home, verify=False)
    role.locations()
    sys.path.insert(0, str(role.library))
    if operation == "runtime":
        return check_runtime(role)
    if operation == "recovery-permission":
        authorization(role, role.approvals(), role.transport())
        return {"status": "authorized"}
    state = research("storage").Local(role.root)
    with state.locked():
        if operation == "gate":
            check(not os.path.lexists(role.home / "accounting.json"), "account_unsealed")
            monitor = research("resources").Monitor(
                state, role.policy, role.root / "sample.json", isolated=False
            )
            decision = monitor.check()
            if decision.action == "accept" and role.role in ("worker", "evaluator"):
                # Bind the local cost ledger before any worker can claim, even
                # if the scheduler dies before it receives the worker's result.
                if not os.path.lexists(role.root / "charges.sqlite"):
                    ex = research("exchange").Exchange.connect(state, role.drive, None)
                    research("ledger").Ledger(ex, None).close()
                marker = role.home / "account.json"
                if os.path.lexists(role.root / ".account"):
                    check(
                        role.account(runtime=True, strict=True) == record(marker),
                        "account_unsealed",
                    )
                else:
                    role.account(bind=True, runtime=True, initial=True)
            return asdict(decision)
        if operation in {"read", "connect"}:
            return probe(role, state, key, write=operation == "connect")
        ex = research("exchange").Exchange.connect(state, role.drive, None)
        if operation == "derive":
            return {"denied": derive_grants(role, ex, key)}
        if operation == "projection":
            ids = role.transport()

            def approved():
                authorization(role, [key], ids, work=True)

            approved()
            ex.inputs.check = approved
            ex.outputs.check = approved
            return prepare_projection(role, ex, key)
        if operation == "reconcile":
            return reconcile(role, ex)
    raise Blocked("operation")


if __name__ == "__main__":
    os.umask(0o077)
    try:
        _, operation, home, key = sys.argv
        print(json.dumps(launch(Path(home), operation, key)))
    except Blocked as reason:
        print(json.dumps({"blocked": str(reason)}))
        raise SystemExit(2) from None
    except (
        AttributeError,
        IndexError,
        KeyError,
        ImportError,
        ValueError,
        TypeError,
        OSError,
        RuntimeError,
        ArithmeticError,
        sqlite3.Error,
        subprocess.SubprocessError,
    ):
        print('{"blocked":"bridge_inputs"}')
        raise SystemExit(2) from None
