"""Owner-only inputs for the opt-in research scheduler. No trading configuration."""

from configparser import ConfigParser
from contextlib import contextmanager, ExitStack
from dataclasses import asdict, dataclass
import fcntl
import hashlib
import json
import os
from pathlib import Path
from typing import Any
import re
import shutil
import stat
import sys
import tempfile
import time

from release_identity import digest as file_digest, fingerprint, tree_digest


class Blocked(Exception):
    """A short, public reason code. Never use paths, exception text or provider output."""


def check(ok, reason):
    if not ok:
        raise Blocked(reason)


def unique(pairs):
    obj = dict(pairs)
    check(len(obj) == len(pairs), "duplicate_field")
    return obj


def reject(_):
    raise Blocked("unsupported_number")


def decode(data):
    return json.loads(data, object_pairs_hook=unique, parse_constant=reject, parse_float=reject)


def encode(data):
    return json.dumps(data, sort_keys=True, separators=(",", ":"), allow_nan=False).encode()


def digest(data):
    return hashlib.sha256(data).hexdigest()


def external(path):
    check(
        path.is_absolute()
        and path != Path("/")
        and path.resolve() == path
        and not any(
            (p / ".git").is_file() or (p / ".git/HEAD").is_file() for p in (path, *path.parents)
        ),
        "external_real_path_required",
    )
    return path


def private(path, *, directory=False):
    info = external(path).lstat()
    check(
        info.st_uid == os.getuid()
        and info.st_mode & 0o077 == 0
        and (
            stat.S_ISDIR(info.st_mode)
            if directory
            else stat.S_ISREG(info.st_mode) and info.st_nlink == 1
        ),
        "unsafe_owner_or_permissions",
    )
    return info


def read(path, limit=65536):
    info = private(path)
    check(info.st_size <= limit, "record_too_large")
    with os.fdopen(os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK), "rb") as file:
        check(os.path.samestat(info, os.fstat(file.fileno())), "file_changed")
        data = file.read(limit + 1)
        check(len(data) == info.st_size, "file_changed")
        return data


def record(path):
    value = decode(read(path))
    check(type(value) is dict, "invalid_record")
    return value


def flush(path):
    fd = os.open(path, os.O_DIRECTORY | os.O_NOFOLLOW)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


class InitialRecord(dict):
    """Write-once record in the ongoing initialization transaction."""


def initial_stage(path, value):
    # Bind the staging name to this destination and its full intended bytes.
    # Never infer ownership from a random temporary filename in an empty root.
    return path.with_name(".initial-" + digest(encode([path.name, value])))


def create_initial(path, value):
    """Finish an interrupted, write-once record under the home or volume lock."""
    private(path.parent, directory=True)
    stage = initial_stage(path, value)
    payload = encode(value)
    if os.path.lexists(stage):
        info = private(stage)
        prefix = read(stage)
        check(payload.startswith(prefix), "initialization_conflict")
        fd = os.open(stage, os.O_WRONLY | os.O_APPEND | os.O_NOFOLLOW | os.O_NONBLOCK)
    else:
        info = None
        prefix = b""
        fd = os.open(stage, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600)
    with os.fdopen(fd, "ab") as file:
        if info:
            check(os.path.samestat(info, os.fstat(fd)), "initialization_conflict")
        file.write(payload[len(prefix) :])
        file.flush()
        os.fsync(fd)
    check(read(stage) == payload and not os.path.lexists(path), "initialization_conflict")
    stage.replace(path)
    flush(path.parent)


def save(path, value):
    if isinstance(value, InitialRecord):
        create_initial(path, value)
        return
    private(path.parent, directory=True)
    with tempfile.NamedTemporaryFile(dir=path.parent, delete=False) as temp:
        temp.write(encode(value))
        temp.flush()
        os.fsync(temp.fileno())
    Path(temp.name).replace(path)
    flush(path.parent)


@contextmanager
def locked(path, *, wait=False, shared=False):
    """Directory flock outside Finance's state lock. Never lock an SQLite inode."""
    fd = os.open(path, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    try:
        try:
            mode = fcntl.LOCK_SH if shared else fcntl.LOCK_EX
            fcntl.flock(fd, mode | (0 if wait else fcntl.LOCK_NB))
        except BlockingIOError:
            raise Blocked("busy") from None
        yield fd
    finally:
        os.close(fd)


KEY = re.compile("[0-9a-f]{64}")
ROLES = {
    "publisher": {"publish", "report"},
    "worker": {"research"},
    "evaluator": {"research", "report", "holdout", "publish"},
    "observer": {"report"},
}
DRIVES = ("research-in", "research-out")
GRANT_FIELDS = {
    "schema",
    "request",
    "snapshot",
    "expires_at",
    "input",
    "output",
    "cohort",
    "purposes",
    "derive_non_display",
    "retain_outputs",
    "cross_device",
    "redistribute",
    "sole_evaluator",
}
DEFAULT_POLICY = {
    "max_cpu_bps": 7000,
    "max_core_bps": 9800,
    "min_memory": 2**30,
    "min_disk": 2**31,
    "max_io_ms": 250,
    "max_lag_ms": 1000,
    "max_sample_age": 60,
    "healthy_samples": 2,
    "max_clock_error": 2,
    "attempts": 16,
    "attempt_seconds": 600,
    "gpu_allowed": False,
    "require_mount": False,
    "protect_market": True,
    "mode": "load",
    "timezone": "America/New_York",
    "start_minute": 0,
    "stop_minute": 0,
    "guard_minutes": 30,
    "max_gpu_bps": 8000,
    "min_vram": 2**30,
    "max_temperature": 80,
    "max_power": 250,
    "max_local_bytes": 2**31,
    "max_input_bytes": 2**30,
    "max_cpu_seconds": 86400,
}


@dataclass(frozen=True)
class Profile:
    home: Path
    role: str
    root: Path
    grants: Path
    drive: Path
    rclone: Path
    policy: Path
    signals: Path | None
    registry: Path | None
    release: Path | None
    source: Path | None
    coordination: Path | None
    replica: bool
    observe_only: bool
    offline_host: bool
    signals_owner: int | None

    @property
    def library(self):
        base = self.release or Path(__file__).resolve().parents[1]
        return base / "finance/python"

    @property
    def python(self):
        return self.release / "runtime/venv/bin/python" if self.release else Path(sys.executable)

    @property
    def projection(self):
        # Only the evaluator owns this inbox. It is never an API control source.
        return self.home / "projection" if self.replica else self.registry

    def validate(self):
        check(self.role in ROLES, "role")
        check(
            all(type(f) is bool for f in (self.replica, self.observe_only, self.offline_host)),
            "role",
        )
        evaluator = self.role == "evaluator"
        sync = self.role == "publisher" or evaluator
        check(
            (not self.replica or (evaluator and not self.observe_only and self.coordination))
            and (not self.observe_only or evaluator)
            and (self.coordination is None or self.role == "publisher" or self.replica)
            and (self.source is not None) == sync
            and (self.registry is not None) == (sync and not self.replica)
            and (not sync or self.release is not None)
            and (
                self.signals_owner is None
                or (
                    self.signals
                    and self.signals.name == "signals.json"
                    and type(self.signals_owner) is int
                    and 0 <= self.signals_owner < 2**32 - 1
                )
            )
            and (
                (not self.signals and not self.offline_host)
                if self.role == "observer"
                else self.offline_host != bool(self.signals)
            ),
            "role_scope",
        )
        check(
            self.rclone.is_absolute()
            and self.rclone.name == "rclone"
            and os.pathsep not in str(self.rclone)
            and self.rclone.resolve() == self.rclone,
            "rclone_path",
        )
        data = [self.home, self.root, self.grants, self.drive, self.policy]
        for path in (self.source, self.registry, self.signals, self.coordination):
            if path:
                data.append(path)
        for path in data:
            external(path)
        check(len(data) == len(set(data)), "overlapping_paths")
        # Nested defaults are disjoint children of home. The source and registry
        # always live on their own, outside each role's private working directory.
        for left in data:
            for right in data:
                if left == right or not left.is_relative_to(right):
                    continue
                check(
                    right == self.home
                    and left.parent == self.home
                    and left.name
                    in {"state", "grants", "rclone.conf", "policy.json", "signals.json"}
                    and left
                    == {
                        "state": self.root,
                        "grants": self.grants,
                        "rclone.conf": self.drive,
                        "policy.json": self.policy,
                        "signals.json": self.signals,
                    }[left.name],
                    "overlapping_paths",
                )
        if self.release:
            check(
                self.release.is_absolute()
                and self.release.resolve() == self.release
                and all(not p.is_relative_to(self.release) for p in data),
                "unsafe_release",
            )

    def check_package(self):
        # The installation must already have passed release approval. Recheck the
        # local manifest and the subtrees used here before pinning their contents.
        if not self.release:
            return
        manifest = decode((self.release / "manifest.json").read_bytes())
        seal = manifest.pop("release_id", None)
        check(
            manifest.get("format") == 2
            and seal == fingerprint(manifest)
            and manifest["python_binary_sha256"] == file_digest(self.python)
            and all(
                manifest["sha256"][name] == tree_digest(self.release / name)
                for name in ("finance", "bin", "fertile")
            )
            and all(
                file_digest(path) == file_digest(self.release / "fertile/scripts" / path.name)
                for path in Path(__file__).parent.glob("research*.py")
            ),
            "release_identity",
        )

    def identity(self):
        # Pin the already reviewed installation, including the worker's local code.
        paths = list(Path(__file__).parent.glob("research*.py"))
        paths.extend([self.rclone, self.python])
        if self.release:
            paths.extend([self.release / "manifest.json", self.release / "bin/finance-api"])
        check(
            (self.library / "fertile_finance/runtime/research/distributed.py").is_file(),
            "research_runtime_missing",
        )
        hashes = [tree_digest(self.library)]
        for path in sorted(paths):
            check(path.is_file() and not path.stat().st_mode & 0o022, "unsafe_tool")
            with path.open("rb") as file:
                hashes.append(hashlib.file_digest(file, "sha256").hexdigest())
        return digest(encode(hashes))

    def fields(self):
        return {k: str(v) if isinstance(v, Path) else v for k, v in asdict(self).items()}

    def locations(self, *, stops=False):
        self.volumes(stops=stops)
        self.account()

    def volumes(self, *, stops=False):
        for path in (
            (self.home, self.root) if stops else (self.home, self.root, self.grants, self.source)
        ):
            if path is not None:
                private(path, directory=True)
        if self.projection:
            private(self.projection / "research-v2", directory=True)
        if self.coordination and not stops:
            # A common, non-writable lock directory can be opened by separate UIDs.
            info = self.coordination.stat()
            check(stat.S_ISDIR(info.st_mode) and not info.st_mode & 0o022, "coordination")
        if self.role != "observer" and not stops:
            private(self.policy)
        check(record(self.root / ".role-volume") == self.marker(), "volume_changed")

    def account_identity(self, *, bind=False, runtime=False, strict=False):
        if self.role not in ("worker", "evaluator"):
            return
        marker = self.home / "account.json"
        bound = self.root / ".account"
        if not marker.exists() and not bind:
            check(not runtime and not bound.exists(), "account_missing")
            return
        ledger = self.root / "charges.sqlite"
        check(ledger.is_file(), "account_missing")
        info = private(ledger)
        identity = {"inode": info.st_ino, "device": info.st_dev}
        previous = record(marker) if marker.exists() else None
        if previous is not None:
            check(previous["identity"] == identity, "account_changed")
        if strict or (runtime and not bind):
            check(previous and bound.exists(), "account_missing")
        if bound.exists():
            check(previous and record(bound) == identity, "account_changed")
        return ledger, identity, previous

    def account(self, *, bind=False, runtime=False, strict=False, initial=False):
        evidence = self.account_identity(bind=bind, runtime=runtime, strict=strict)
        if evidence is None:
            return
        from research_account import validate

        marker, bound = self.home / "account.json", self.root / ".account"
        ledger, identity, previous = evidence
        current = validate(
            ledger,
            previous,
            runtime=runtime,
            writing=not strict and (self.home / "accounting.json").exists(),
        )
        summary = {"identity": identity, **current}
        if initial:
            # The first gate writes the summary before the volume witness.
            # A retry may finish that pair only for a pristine, matching ledger.
            check(
                bind
                and runtime
                and not os.path.lexists(bound)
                and (previous is None or summary == previous)
                and all(row[0] == 0 for row in current["history"].values()),
                "account_missing",
            )
        if bind:
            save(marker, summary)
            if not bound.exists():
                save(bound, identity)
        return summary

    def marker(self):
        return {"role": self.role, "owner": digest(str(self.home).encode())}

    def transport(self):
        parser = ConfigParser(interpolation=None, empty_lines_in_values=False)
        parser.read_string(read(self.drive).decode())
        check(set(parser.sections()) == set(DRIVES) and not parser.defaults(), "drive_remotes")
        ids = []
        for remote in DRIVES:
            section = dict(parser[remote])
            check(
                section.keys()
                <= {
                    "type",
                    "scope",
                    "root_folder_id",
                    "token",
                    "client_id",
                    "client_secret",
                    "team_drive",
                }
                and section.get("type") == "drive"
                and re.fullmatch("[a-zA-Z0-9_-]{10,160}", section.get("root_folder_id", ""))
                and all("\n" not in v for v in section.values()),
                "drive_config",
            )
            writing = remote in self.writes()
            scope = section.get("scope")
            check(
                scope in (("drive", "drive.file") if writing else ("drive.readonly",)),
                "drive_scope",
            )
            token = decode(section.get("token", "{}"))
            check(
                isinstance(token, dict)
                and token.get("access_token")
                and token.get("refresh_token"),
                "drive_oauth",
            )
            ids.append(section["root_folder_id"])
        check(ids[0] != ids[1], "same_drive_root")
        return ids

    def writes(self):
        if self.role == "publisher":
            return {"research-in"}
        if self.role == "evaluator" and not self.observe_only:
            return set(DRIVES)
        if self.role in {"worker", "evaluator"}:
            return {"research-out"}
        return set()

    @property
    def policy_ledger_dir(self) -> Path:
        return self.home / "policy-ledger"

    @property
    def policy_ledger_db(self) -> Path:
        return self.policy_ledger_dir / "policy_grants.sqlite"

    @property
    def derived_grants_dir(self) -> Path:
        return self.policy_ledger_dir / "derived-grants"

    def _policy_module(self):
        from importlib import import_module

        lib_str = str(self.library)
        if lib_str not in sys.path:
            sys.path.insert(0, lib_str)
        return import_module("fertile_finance.runtime.research.policy_grant")

    def install_policy_grant(
        self, raw_policy: dict[str, Any], ids: list[str], *, now_ts: int | None = None
    ) -> dict[str, Any]:
        check(isinstance(raw_policy, dict), "grant_binding")
        pol_mod = self._policy_module()
        check(raw_policy.get("schema") == pol_mod.POLICY_GRANT_SCHEMA, "grant_binding")
        try:
            policy = pol_mod.PolicyGrantV1.from_dict(raw_policy)
        except (ValueError, TypeError, PermissionError):
            raise Blocked("grant_binding") from None
        now = int(time.time()) if now_ts is None else now_ts
        check(
            [policy.input_folder, policy.output_folder] == ids,
            "grant_binding",
        )
        purposes = ROLES[self.role] - ({"publish"} if self.observe_only else set())
        check(
            not policy.revoked
            and policy.sole_evaluator is (self.role == "evaluator")
            and purposes <= set(policy.allowed_purposes),
            "grant_scope",
        )
        check(now < policy.expires_at <= 2**40, "grant_expired")
        self.policy_ledger_dir.mkdir(mode=0o700, exist_ok=True)
        private(self.policy_ledger_dir, directory=True)
        self.derived_grants_dir.mkdir(mode=0o700, exist_ok=True)
        private(self.derived_grants_dir, directory=True)
        ledger = pol_mod.PolicyGrantLedger(self.policy_ledger_db)
        try:
            check(not ledger.is_policy_revoked(policy.policy_id), "grant_scope")
            policy_key = ledger.register_policy(policy, now_ts=now)
        finally:
            ledger.close()
        return {
            "expires_at": policy.expires_at,
            "policy_digest": policy_key,
            "policy_id": policy.policy_id,
        }

    def revoke_policy_grant(self, policy_id: str, *, now_ts: int | None = None) -> None:
        check(
            isinstance(policy_id, str)
            and bool(re.fullmatch(r"[A-Za-z0-9_.-]{1,96}", policy_id))
            and self.policy_ledger_db.is_file(),
            "missing_grant",
        )
        pol_mod = self._policy_module()
        ledger = pol_mod.PolicyGrantLedger(self.policy_ledger_db)
        try:
            try:
                ledger.revoke_policy(policy_id, now_ts=now_ts)
            except PermissionError:
                raise Blocked("missing_grant") from None
            revoked_keys = [
                str(r[0])
                for r in ledger.db.execute(
                    "SELECT request_key FROM derived_grants WHERE policy_id=?",
                    (policy_id,),
                ).fetchall()
            ]
        finally:
            ledger.close()
        if self.derived_grants_dir.is_dir():
            for req_key in revoked_keys:
                if KEY.fullmatch(req_key) and not (self.grants / f"{req_key}.json").exists():
                    (self.derived_grants_dir / f"{req_key}.json").unlink(missing_ok=True)

    def active_policy_grants(
        self, ids: list[str] | None = None, *, now_ts: int | None = None
    ) -> list[Any]:
        if not self.policy_ledger_db.is_file():
            return []
        private(self.policy_ledger_dir, directory=True)
        private(self.policy_ledger_db)
        pol_mod = self._policy_module()
        now = float(time.time()) if now_ts is None else float(now_ts)
        purposes = ROLES[self.role] - ({"publish"} if self.observe_only else set())
        active_list: list[Any] = []
        ledger = pol_mod.PolicyGrantLedger(self.policy_ledger_db)
        try:
            rows = ledger.db.execute(
                "SELECT canonical_json FROM policies WHERE revoked=0 ORDER BY policy_id ASC"
            ).fetchall()
        finally:
            ledger.close()
        for (raw_json,) in rows:
            try:
                policy = pol_mod.PolicyGrantV1.from_dict(decode(raw_json.encode("ascii")))
            except Exception:
                continue
            if policy.revoked or not (now < policy.expires_at <= 2**40):
                continue
            if policy.sole_evaluator is not (self.role == "evaluator"):
                continue
            if not (purposes <= set(policy.allowed_purposes)):
                continue
            if ids is not None and [policy.input_folder, policy.output_folder] != ids:
                continue
            active_list.append(policy)
        return active_list

    def manual_approvals(self) -> list[str]:
        private(self.grants, directory=True)
        keys = []
        for file in self.grants.iterdir():
            if file.name.startswith("."):
                continue
            check(
                len(keys) < 64 and KEY.fullmatch(file.stem) and file.suffix == ".json",
                "grant_inventory",
            )
            keys.append(file.stem)
        return sorted(keys)

    def request_approvals(self) -> list[str]:
        keys = set(self.manual_approvals())
        if self.derived_grants_dir.is_dir() and self.policy_ledger_db.is_file():
            private(self.derived_grants_dir, directory=True)
            active_ids = {p.policy_id for p in self.active_policy_grants()}
            if active_ids:
                pol_mod = self._policy_module()
                ledger = pol_mod.PolicyGrantLedger(self.policy_ledger_db)
                try:
                    valid_derived = {
                        str(req_k)
                        for (req_k, pol_id) in ledger.db.execute(
                            "SELECT request_key, policy_id FROM derived_grants"
                        ).fetchall()
                        if str(pol_id) in active_ids
                    }
                finally:
                    ledger.close()
                for file in self.derived_grants_dir.iterdir():
                    if file.name.startswith("."):
                        continue
                    if KEY.fullmatch(file.stem) and file.suffix == ".json" and file.stem in valid_derived:
                        keys.add(file.stem)
        return sorted(keys)

    def approvals(self):
        keys = set(self.request_approvals())
        for policy in self.active_policy_grants():
            keys.add(policy.key)
        return sorted(keys)

    def _validate_grant_v2_record(self, path: Path, key: str, ids: list[str]):
        grant = record(path)
        check(
            set(grant) == GRANT_FIELDS
            and grant["schema"] == "study-grant.v2"
            and grant["request"] == key
            and [grant["input"], grant["output"]] == ids
            and KEY.fullmatch(grant["cohort"])
            and (grant["snapshot"] == "synthetic" or KEY.fullmatch(grant["snapshot"])),
            "grant_binding",
        )
        purposes = ROLES[self.role] - ({"publish"} if self.observe_only else set())
        check(
            grant["derive_non_display"] is True
            and grant["cross_device"] is True
            and grant["retain_outputs"] is True
            and grant["redistribute"] is False
            and grant["sole_evaluator"] is (self.role == "evaluator")
            and type(grant["purposes"]) is list
            and set(purposes) <= set(grant["purposes"])
            and set(grant["purposes"]) <= (set(purposes) | {"gpu"}),
            "grant_scope",
        )
        check(
            type(grant["expires_at"]) is int and time.time() < grant["expires_at"] <= 2**40,
            "grant_expired",
        )
        return path, grant

    def approve(self, key, ids):
        check(KEY.fullmatch(key), "grant_digest")
        manual_path = self.grants / (key + ".json")
        if manual_path.exists():
            grant = record(manual_path)
            check(
                set(grant) == GRANT_FIELDS
                and grant["schema"] == "study-grant.v2"
                and grant["request"] == key
                and [grant["input"], grant["output"]] == ids
                and KEY.fullmatch(grant["cohort"])
                and (grant["snapshot"] == "synthetic" or KEY.fullmatch(grant["snapshot"])),
                "grant_binding",
            )
            purposes = ROLES[self.role] - ({"publish"} if self.observe_only else set())
            check(
                grant["derive_non_display"] is True
                and grant["cross_device"] is True
                and grant["retain_outputs"] is True
                and grant["redistribute"] is False
                and grant["sole_evaluator"] is (self.role == "evaluator")
                and type(grant["purposes"]) is list
                and sorted(grant["purposes"]) == sorted(purposes),
                "grant_scope",
            )
            check(
                type(grant["expires_at"]) is int and time.time() < grant["expires_at"] <= 2**40,
                "grant_expired",
            )
            return manual_path, grant

        derived_path = self.derived_grants_dir / (key + ".json")
        if derived_path.exists() and self.policy_ledger_db.is_file():
            active_ids = {p.policy_id for p in self.active_policy_grants(ids)}
            pol_mod = self._policy_module()
            ledger = pol_mod.PolicyGrantLedger(self.policy_ledger_db)
            try:
                rows = ledger.db.execute(
                    "SELECT policy_id FROM derived_grants WHERE request_key=?",
                    (key,),
                ).fetchall()
            finally:
                ledger.close()
            if any(str(r[0]) in active_ids for r in rows):
                return self._validate_grant_v2_record(derived_path, key, ids)

        for policy in self.active_policy_grants(ids):
            if policy.key == key:
                return self.policy_ledger_db, {
                    "expires_at": policy.expires_at,
                    "input": policy.input_folder,
                    "output": policy.output_folder,
                    "policy_id": policy.policy_id,
                    "schema": "study-policy-grant.v1",
                }
        raise Blocked("missing_grant")


def initialize(args):
    home = external(args.home)
    # A choice for this home, never an automatic assignment based on a
    # machine's deployment profile, other services or ambient credentials.
    research = args.mode == "research"
    check(not research or args.role is None, "role_scope")
    drive = args.drive_config
    if (
        not drive
        and not research
        and (configured := os.environ.get("FINANCE_RESEARCH_DRIVE_CONFIG"))
    ):
        drive = Path(configured)
    binary = args.rclone or shutil.which("rclone")
    if not binary or not Path(binary).is_absolute():
        raise Blocked("rclone_path")
    role = Profile(
        home,
        "worker" if research else args.role,
        args.root or home / "state",
        args.grants or home / "grants",
        drive or home / "rclone.conf",
        Path(binary).resolve(strict=True),
        args.policy or home / "policy.json",
        args.signals,
        args.registry,
        args.release.resolve(strict=True) if args.release else None,
        args.source,
        args.coordination,
        args.replica,
        args.observe_only,
        args.offline_host,
        args.signals_owner,
    )
    role.validate()
    check(not args.release or args.release.is_absolute(), "unsafe_release")
    role.check_package()
    identity = role.identity()
    home.mkdir(mode=0o700, parents=True, exist_ok=True)
    private(home, directory=True)
    with ExitStack() as stack:
        stack.enter_context(locked(home))
        profile = home / "profile.json"
        pending = home / "initializing.json"
        expected = InitialRecord(
            {
                "schema": "research-service.v1",
                "profile": role.fields(),
                "installation": identity,
            }
        )
        if profile.exists():
            check(record(profile) == expected, "already_configured")
            check(record(role.root / ".role-volume") == role.marker(), "volume_changed")
            if pending.exists():
                check(record(pending) == expected, "already_configured")
                pending.unlink()
                flush(home)
            return role.role
        retry = pending.exists()
        if retry:
            check(record(pending) == expected, "initialization_in_progress")
            allowed = {
                pending,
                role.root,
                role.grants,
                home / "intent",
                home / "active",
                initial_stage(profile, expected),
            }
            if role.replica:
                allowed.add(home / "projection")
            if not args.policy and role.role != "observer":
                allowed.update({role.policy, initial_stage(role.policy, DEFAULT_POLICY)})
            check(set(home.iterdir()) <= allowed, "home_not_empty")
        else:
            check(set(home.iterdir()) <= {initial_stage(pending, expected)}, "home_not_empty")
        if role.registry:
            private(role.registry / "research-v2", directory=True)
        if role.source:
            private(role.source, directory=True)
        if role.coordination:
            check(
                role.coordination.is_dir() and not role.coordination.stat().st_mode & 0o022,
                "coordination",
            )
        if args.policy:
            private(role.policy)
        if role.grants.parent != home:
            private(role.grants, directory=True)
        local = role.root.parent == home
        if local:
            if not retry:
                save(pending, expected)
            role.root.mkdir(mode=0o700, exist_ok=retry)
        private(role.root, directory=True)
        # Different homes have independent locks. Only the shared volume can
        # serialize the empty check and the complete, durable owner binding.
        stack.enter_context(locked(role.root))
        volume = role.root / ".role-volume"
        entries = set(role.root.iterdir())
        if entries:
            check(
                retry
                and (
                    (entries == {volume} and record(volume) == role.marker())
                    or entries == {initial_stage(volume, role.marker())}
                ),
                "state_not_empty",
            )
        if not local and not retry:
            save(pending, expected)
        if volume not in entries:
            save(volume, InitialRecord(role.marker()))
        for directory in (role.grants, home / "intent", home / "active"):
            if directory.parent == home:
                directory.mkdir(mode=0o700, exist_ok=retry)
                private(directory, directory=True)
                check(not any(directory.iterdir()), "home_not_empty")
        if not args.policy and role.role != "observer":
            if os.path.lexists(role.policy):
                check(retry and record(role.policy) == DEFAULT_POLICY, "initialization_conflict")
            else:
                save(role.policy, InitialRecord(DEFAULT_POLICY))
        if role.replica:
            projection = home / "projection/research-v2"
            projection.mkdir(mode=0o700, parents=True, exist_ok=retry)
            private(projection.parent, directory=True)
            private(projection, directory=True)
            check(
                set(projection.parent.iterdir()) == {projection} and not any(projection.iterdir()),
                "home_not_empty",
            )
        role.locations()
        save(profile, expected)
        pending.unlink()
        flush(home)
        return role.role


def load(home, *, verify=True, control_only=False):
    home = external(home)
    private(home, directory=True)
    data = record(home / "profile.json")
    check(
        set(data) == {"schema", "profile", "installation"}
        and data["schema"] == "research-service.v1",
        "profile",
    )
    values: dict[str, Any] = {
        k: Path(v) if isinstance(v, str) and k != "role" else v for k, v in data["profile"].items()
    }
    role = Profile(**values)
    check(role.home == home, "profile_home")
    if control_only:
        # Read and revoke the activation even when a pinned tool or volume was
        # removed or replaced. These operations need only the private home.
        check(role.role in ROLES, "role")
        return role
    role.validate()
    if verify:
        check(role.identity() == data["installation"], "installation_changed")
    return role
