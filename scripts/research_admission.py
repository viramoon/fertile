"""Single-installation admission for two isolated research protocols. Local control only."""

from contextlib import closing, contextmanager
from dataclasses import dataclass
from hashlib import sha256
import fcntl
import json
import secrets
import os
from pathlib import Path
import re
import sqlite3
import stat
from typing import Literal, TypedDict

V1 = "colab-task.v1"
V4 = "research.v4"
PROTOCOLS = {V1: {"drive"}, V4: {"managed", "node"}}
DATABASE = "research-admission-v1.sqlite3"
DIRECTORY = Path("data/research-dispatcher/admission-v1")
WITNESS = Path("data/research/drive-colab/admission-v1.id")
SCHEMA = """
CREATE TABLE account(
    id INTEGER PRIMARY KEY CHECK(id=1), ceiling INTEGER NOT NULL, watermark INTEGER NOT NULL, installation TEXT NOT NULL
);
CREATE TABLE approvals(
    name TEXT PRIMARY KEY, digest TEXT NOT NULL UNIQUE, protocol TEXT NOT NULL,
    ceiling INTEGER NOT NULL, expires INTEGER NOT NULL, control TEXT NOT NULL,
    generation INTEGER NOT NULL DEFAULT 0,
    hosted_route TEXT, ibkr TEXT, thetadata TEXT
) WITHOUT ROWID;
CREATE TABLE attempts(
    digest TEXT NOT NULL REFERENCES approvals(digest), generation INTEGER NOT NULL,
    worker TEXT NOT NULL, deadline INTEGER NOT NULL, state TEXT NOT NULL,
    reservation INTEGER NOT NULL, release_sha TEXT, charge INTEGER, meter_sha TEXT UNIQUE,
    PRIMARY KEY(digest,generation), UNIQUE(release_sha)
) WITHOUT ROWID;
CREATE UNIQUE INDEX one_live ON attempts(digest) WHERE state IN ('leased','started','released');
"""


class Refused(ValueError):
    """Fixed diagnostic codes. Never serialize a request body or a filesystem path."""


def require(ok, code):
    if not ok:
        raise Refused(code)


def cu(text: str) -> int:
    """Integrate CU as exact millionths, independent of the ambient Decimal context."""
    require(
        isinstance(text, str) and re.fullmatch(r"(?:0|[1-9][0-9]{0,8})(?:\.[0-9]{1,6})?", text),
        "invalid_cu",
    )
    whole, _, fraction = text.partition(".")
    return int(whole) * 1_000_000 + int(fraction.ljust(6, "0"))


def verified(digest: str) -> str:
    require(isinstance(digest, str) and re.fullmatch("[0-9a-f]{64}", digest), "invalid_digest")
    return digest


def name_hash(identifier: str) -> str:
    require(
        isinstance(identifier, str)
        and re.fullmatch("[A-Za-z0-9][A-Za-z0-9_./-]{0,191}", identifier),
        "invalid_task",
    )
    return sha256(identifier.encode("ascii")).hexdigest()


def _time(v):
    require(type(v) is int and 0 < v < 2**53, "invalid_clock")
    return v


@dataclass(frozen=True)
class Request:
    protocol: str
    name: str
    digest: str

    def __post_init__(self):
        require(self.protocol in PROTOCOLS, "unknown_protocol")
        verified(self.name)
        verified(self.digest)


HOSTED_SOURCES = ("ibkr", "thetadata")


def hosted_route(account_sha256: str, inbox_id: str, data_id: str, outbox_id: str) -> str:
    """Bind the account and all three reviewed destinations without storing their IDs."""
    roots = (inbox_id, data_id, outbox_id)
    for folder in roots:
        require(
            isinstance(folder, str) and re.fullmatch(r"[A-Za-z0-9_-]+", folder), "invalid_route"
        )
    raw = json.dumps([verified(account_sha256), *roots], separators=(",", ":"))
    return sha256(raw.encode("ascii")).hexdigest()


@dataclass(frozen=True)
class HostedTarget:
    """Effective V1 account and sources, derived by the controller, never the payload."""

    route_sha256: str
    sources: frozenset[str]

    def check(self, row: sqlite3.Row):
        # Older draft ledgers and missing proofs must not open the data pool.
        require(
            row["protocol"] == V1
            and "hosted_route" in row.keys()
            and row["hosted_route"] == verified(self.route_sha256),
            "hosted_use_mismatch",
        )
        granted = frozenset(source for source in HOSTED_SOURCES if row[source] is not None)
        require(granted and granted == self.sources, "hosted_use_mismatch")
        for source in granted:
            verified(row[source])


def _hosted_binding(request: Request, hosted_use: dict[str, str] | None):
    """Owner attests to pre-reviewed use, including the complete visible pool and expiry."""
    if request.protocol != V1:
        require(hosted_use is None, "unexpected_hosted_use")
        return (None, None, None)
    if not isinstance(hosted_use, dict):
        raise Refused("hosted_evidence_required")
    providers = hosted_use.keys() - {"route_sha256"}
    require(
        "route_sha256" in hosted_use and providers and providers <= set(HOSTED_SOURCES),
        "hosted_evidence_required",
    )
    route = verified(hosted_use["route_sha256"])
    for name in providers:
        proof = verified(hosted_use[name])
        require(proof not in (request.digest, route, "0" * 64), "hosted_evidence_required")
    return route, hosted_use.get("ibkr"), hosted_use.get("thetadata")


@dataclass(frozen=True)
class Lease:
    request: Request
    generation: int
    worker: str


class Status(TypedDict):
    control: str
    generation: int
    expired: bool
    state: str
    ceiling_micro_cu: int
    release_sha: str | None


@dataclass(frozen=True)
class Balance:
    limit_micro_cu: int
    held_micro_cu: int
    spent_micro_cu: int

    @property
    def available_micro_cu(self):
        return self.limit_micro_cu - self.held_micro_cu - self.spent_micro_cu


def _local(path: Path):
    """Match the Finance journal's persistent local filesystem requirement."""
    mounts = []
    for line in Path("/proc/self/mountinfo").read_text().splitlines():
        left, right = line.split(" - ", 1)
        point = Path(re.sub(r"\\([0-7]{3})", lambda m: chr(int(m[1], 8)), left.split()[4]))
        if path.is_relative_to(point):
            mounts.append((len(point.parts), right.split()[0]))
    require(
        mounts
        and max(mounts)[1] in {"ext2", "ext3", "ext4", "xfs", "btrfs", "overlay", "zfs", "f2fs"},
        "local_disk_required",
    )


@contextmanager
def _maintenance_lock(root: Path):
    _private(root, directory=True)
    _local(root)
    fd = os.open(root, os.O_DIRECTORY | os.O_NOFOLLOW)
    try:
        # A stopped upgrade or rollback holds the incompatible exclusive lock.
        fcntl.flock(fd, fcntl.LOCK_SH | fcntl.LOCK_NB)
        require(os.path.samestat(os.fstat(fd), root.lstat()), "authority_changed")
        yield fd
    finally:
        os.close(fd)


def _private(path: Path, *, directory=False):
    mode = path.lstat()
    require(
        path.is_absolute()
        and path.resolve() == path
        and mode.st_uid == os.getuid()
        and (
            stat.S_ISDIR(mode.st_mode)
            if directory
            else stat.S_ISREG(mode.st_mode) and mode.st_nlink == 1
        )
        and stat.S_IMODE(mode.st_mode) == (0o700 if directory else 0o600),
        "unsafe_authority",
    )


def _balance(db) -> Balance:
    limit = db.execute("SELECT ceiling FROM account WHERE id=1").fetchone()[0]
    held, spent = db.execute("""
        SELECT COALESCE(sum(CASE WHEN state IN ('leased','started','released') THEN reservation ELSE 0 END),0),
               COALESCE(sum(charge),0) FROM attempts
    """).fetchone()
    return Balance(limit, held, spent)


@dataclass(frozen=True)
class Authority:
    """One local Linux owner. No Drive file, worker clock or lease alone proves release."""

    root: Path
    witness: Path | None = None

    @property
    def path(self):
        return self.root / DATABASE

    def initialize(self, limit: str, *, now: int):
        ceiling = cu(limit)
        require(ceiling > 0, "invalid_cu")
        _time(now)
        identity = secrets.token_hex(32)
        with _maintenance_lock(self.root) as fd:
            self.path.touch(mode=0o600, exist_ok=False)
            with closing(sqlite3.connect(self.path)) as db, db:
                db.executescript(SCHEMA)
                db.execute("INSERT INTO account VALUES (1,?,?,?)", (ceiling, now, identity))
            os.fsync(fd)
            if self.witness is not None:
                with _maintenance_lock(self.witness.parent) as directory:
                    marker = os.open(
                        self.witness, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600
                    )
                    with os.fdopen(marker, "wb") as stream:
                        stream.write(identity.encode("ascii"))
                        stream.flush()
                        os.fsync(stream.fileno())
                    os.fsync(directory)

    @contextmanager
    def _transaction(self, now: int):
        with _maintenance_lock(self.root):
            with self._locked(now) as db:
                yield db

    @contextmanager
    def _locked(self, now: int):
        _private(self.path)
        for suffix in ("-wal", "-shm", "-journal"):
            other = Path(str(self.path) + suffix)
            try:
                _private(other)
            except FileNotFoundError:
                pass
        with closing(sqlite3.connect(self.path.as_uri() + "?mode=rw", uri=True)) as db, db:
            db.row_factory = sqlite3.Row
            db.execute("PRAGMA trusted_schema=OFF")
            db.execute("PRAGMA foreign_keys=ON")
            db.execute("PRAGMA synchronous=FULL")
            db.execute("BEGIN IMMEDIATE")
            if self.witness is not None:
                _private(self.witness)
                require(
                    self.witness.stat().st_size == 64
                    and self.witness.read_bytes()
                    == db.execute("SELECT installation FROM account WHERE id=1")
                    .fetchone()[0]
                    .encode("ascii"),
                    "authority_changed",
                )
            count = db.execute(
                "UPDATE account SET watermark=? WHERE id=1 AND watermark<=?", (_time(now), now)
            ).rowcount
            require(count == 1, "clock_rollback")
            # Only a pre-start lease can expire. Never release a grant on missing telemetry.
            db.execute(
                "UPDATE attempts SET state='expired' WHERE state='leased' AND deadline<=?", (now,)
            )
            yield db

    def balance(self, *, now: int) -> Balance:
        with self._transaction(now) as db:
            return _balance(db)

    def publish(
        self,
        request: Request,
        limit: str,
        expires: int,
        *,
        now: int,
        hosted_use: dict[str, str] | None = None,
    ):
        """Administrator action, independent of either worker and submitted code."""
        units = cu(limit)
        require(units > 0 and _time(expires) > now, "invalid_approval")
        binding = (
            request.name,
            request.digest,
            request.protocol,
            units,
            expires,
            *_hosted_binding(request, hosted_use),
        )
        with self._transaction(now) as db:
            existing = db.execute(
                """SELECT name,digest,protocol,ceiling,expires,hosted_route,ibkr,thetadata
                FROM approvals
                WHERE name=? OR digest=?""",
                binding[:2],
            ).fetchone()
            if existing is not None:
                require(tuple(existing) == binding, "identity_conflict")
                return False
            db.execute("INSERT INTO approvals VALUES (?,?,?,?,?,'enabled',0,?,?,?)", binding)
            return True

    @staticmethod
    def _get(db, request: Request):
        row = db.execute("SELECT * FROM approvals WHERE name=?", (request.name,)).fetchone()
        require(row is not None, "approval_required")
        require(
            (row["digest"], row["protocol"]) == (request.digest, request.protocol),
            "identity_conflict",
        )
        return row

    def status(
        self,
        request: Request,
        *,
        now: int,
        target: HostedTarget | None = None,
    ) -> Status:
        with self._transaction(now) as db:
            row = self._get(db, request)
            if target is not None:
                target.check(row)
            a = db.execute(
                "SELECT state,release_sha FROM attempts WHERE digest=? AND generation=?",
                (request.digest, row["generation"]),
            ).fetchone()
            return Status(
                control=row["control"],
                generation=row["generation"],
                expired=row["expires"] <= now,
                state=a[0] if a else "unclaimed",
                ceiling_micro_cu=row["ceiling"],
                release_sha=a[1] if a else None,
            )

    def control(
        self, request: Request, action: Literal["pause", "resume", "cancel", "revoke"], *, now: int
    ):
        states = {
            "pause": "paused",
            "resume": "enabled",
            "cancel": "cancelled",
            "revoke": "revoked",
        }
        require(action in states, "unknown_control")
        with self._transaction(now) as db:
            row = self._get(db, request)
            state = states[action]
            old = row["control"]
            if old == state:
                return
            require(old not in ("revoked", "cancelled"), "terminal_control")
            db.execute("UPDATE approvals SET control=? WHERE digest=?", (state, request.digest))
            if action != "resume":
                db.execute(
                    "UPDATE attempts SET state='withdrawn' WHERE digest=? AND state='leased'",
                    (request.digest,),
                )

    def claim(
        self,
        request: Request,
        role: str,
        worker: str,
        *,
        now: int,
        ttl: int,
        target: HostedTarget | None = None,
    ) -> Lease:
        require(role in PROTOCOLS[request.protocol], "wrong_role")
        require(type(ttl) is int and 1 <= ttl <= 3600, "bad_lease")
        name_hash(worker)
        owner = name_hash(role + "/" + worker)
        with self._transaction(now) as db:
            row = self._get(db, request)
            require(row["expires"] > now and row["control"] == "enabled", "not_enabled")
            if request.protocol == V1:
                if target is None:
                    raise Refused("hosted_evidence_required")
                target.check(row)
            else:
                require(target is None, "unexpected_hosted_use")
            prior = db.execute(
                "SELECT state FROM attempts WHERE digest=? AND generation=?",
                (request.digest, row["generation"]),
            ).fetchone()
            if prior:
                require(prior[0] in ("expired", "withdrawn"), "claimed_or_final")
            require(_balance(db).available_micro_cu >= row["ceiling"], "budget_exhausted")
            lease = Lease(request, row["generation"] + 1, owner)
            db.execute(
                "UPDATE approvals SET generation=? WHERE digest=?",
                (lease.generation, request.digest),
            )
            db.execute(
                """INSERT INTO attempts(digest,generation,worker,deadline,state,reservation)
                VALUES (?,?,?,?,'leased',?)""",
                (
                    request.digest,
                    lease.generation,
                    owner,
                    min(now + ttl, row["expires"]),
                    row["ceiling"],
                ),
            )
            return lease

    def start(self, lease: Lease, *, now: int):
        """Consume the exact generation before an irreversible external operation."""
        _time(lease.generation)
        with self._transaction(now) as db:
            row = self._get(db, lease.request)
            require(row["control"] == "enabled" and row["expires"] > now, "not_enabled")
            count = db.execute(
                """UPDATE attempts SET state='started' WHERE digest=? AND generation=?
                  AND worker=? AND deadline>? AND state='leased'""",
                (lease.request.digest, lease.generation, lease.worker, now),
            ).rowcount
            require(count == 1, "stale_lease")

    def released(self, request: Request, generation: int, receipt_sha: str, *, now: int):
        """Trusted controller only, after independently verifying the last session is gone."""
        with self._transaction(now) as db:
            row = self._get(db, request)
            require(row["generation"] == _time(generation), "stale_lease")
            a = db.execute(
                "SELECT state,release_sha FROM attempts WHERE digest=? AND generation=?",
                (request.digest, generation),
            ).fetchone()
            require(a is not None, "not_started")
            if a["release_sha"]:
                require(a["release_sha"] == receipt_sha, "release_conflict")
                return False
            require(a["state"] == "started", "not_started")
            require(
                not db.execute(
                    "SELECT 1 FROM attempts WHERE release_sha=?", (verified(receipt_sha),)
                ).fetchone(),
                "release_reused",
            )
            db.execute(
                "UPDATE attempts SET state='released',release_sha=? WHERE digest=? AND generation=?",
                (receipt_sha, request.digest, generation),
            )
            return True

    def settle(
        self,
        request: Request,
        generation: int,
        *,
        receipt_sha: str,
        meter_sha: str,
        charged: str,
        now: int,
    ):
        """Exactly one verified metering line per attempt. Record actual overruns as debt."""
        amount = cu(charged)
        with self._transaction(now) as db:
            row = self._get(db, request)
            require(row["generation"] == _time(generation), "stale_lease")
            a = db.execute(
                "SELECT * FROM attempts WHERE digest=? AND generation=?",
                (request.digest, generation),
            ).fetchone()
            require(a is not None and a["release_sha"] == verified(receipt_sha), "release_required")
            if a["state"] == "settled":
                require((a["charge"], a["meter_sha"]) == (amount, meter_sha), "meter_conflict")
                return False
            require(a["state"] == "released", "release_required")
            require(
                not db.execute(
                    "SELECT 1 FROM attempts WHERE meter_sha=?", (verified(meter_sha),)
                ).fetchone(),
                "meter_reused",
            )
            db.execute(
                "UPDATE attempts SET state='settled',charge=?,meter_sha=? WHERE digest=? AND generation=?",
                (amount, meter_sha, request.digest, generation),
            )
            return True


def _require_idle(path: Path, query: str):
    # A missing marker alone cannot prove there is no durable pre-crash attempt.
    for suffix in ("-wal", "-shm", "-journal"):
        other = Path(str(path) + suffix)
        if os.path.lexists(other):
            _private(other)
            require(os.path.lexists(path), "orphan_journal")
    if os.path.lexists(path):
        _private(path)
        with closing(sqlite3.connect(path.as_uri() + "?mode=ro", uri=True)) as db:
            db.execute("PRAGMA trusted_schema=OFF")
            require(db.execute(query).fetchone() is None, "stop_sessions_first")


def enroll(root: Path, limit: str, *, now: int) -> Authority:
    """One explicit, stopped-installation enrollment. Never repair on startup."""
    require(
        root.is_absolute() and root.resolve() == root and (root / "data").is_dir(),
        "unsafe_installation",
    )
    require(cu(limit) > 0, "invalid_cu")
    _time(now)
    witness = root / WITNESS
    directory = root / DIRECTORY
    require(not os.path.lexists(witness) and not os.path.lexists(directory), "already_enrolled")
    for path in (witness.parent.parent, witness.parent, directory.parent):
        if not os.path.lexists(path):
            path.mkdir(mode=0o700)
        _private(path, directory=True)
    require(not os.path.lexists(witness.parent / "active.json"), "stop_sessions_first")
    with _maintenance_lock(witness.parent):
        _require_idle(
            witness.parent / "colab-tasks-v1.sqlite", "SELECT 1 FROM active_session LIMIT 1"
        )
        _require_idle(
            directory.parent / "colab_sessions.sqlite",
            """SELECT 1 FROM colab_sessions WHERE lifecycle_state NOT IN
              ('stopped','aborted_init','reaped','failed') LIMIT 1""",
        )
        directory.mkdir(mode=0o700)
        admission = Authority(directory, witness)
        admission.initialize(limit, now=now)
        return admission


def installation(root: Path) -> Authority:
    return Authority(root / DIRECTORY, root / WITNESS)
