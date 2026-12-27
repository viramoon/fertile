"""Bridge pinned Finance journals. Only the trusted local owner ever touches admission."""

from dataclasses import dataclass, replace
from hashlib import sha256
from pathlib import Path
import signal
import sqlite3
from threading import Event
from typing import Any

from research_admission import (
    Authority,
    DIRECTORY,
    HostedTarget,
    Request,
    Refused,
    V1,
    V4,
    hosted_route,
    installation,
    name_hash,
    require,
)


def bundle(task) -> Request:
    return Request(V1, name_hash(task.task_id), task.sha)


def managed(plan) -> Request:
    return Request(V4, name_hash(plan.request_id), plan.key)


@dataclass(frozen=True)
class HeldPlan:
    plan_digest: str
    status: str
    route: str = "blocked"
    colab_sessions_allocated: int = 0
    completed_shards: int = 0
    total_shards: int | None = None


def hold_plan(root: Path, plan, *, now: int) -> HeldPlan:
    """The existing pin has no administrator-bound program or output verifier."""
    request = managed(plan)
    directory = root / DIRECTORY
    reason = "program_required"
    try:
        # The isolated service can only see its own private state. A read cannot grant.
        directory.lstat()
        row = Authority(directory).status(request, now=now)
        if row["expired"]:
            reason = "expired"
        elif row["control"] != "enabled":
            reason = row["control"]
        elif row["state"] not in ("unclaimed", "expired", "withdrawn"):
            reason = row["state"]
    except FileNotFoundError:
        if directory.exists():
            reason = "authority_unavailable"
    except Refused as exc:
        reason = str(exc)
    except (OSError, sqlite3.Error):
        reason = "authority_unavailable"
    return HeldPlan(request.digest, reason)


class OwnedSessions:
    """Narrow the legacy prefix-based reaper to sessions proven to be its own."""

    def __init__(self, cli, ledger, active_states):
        self.cli = cli
        self.ledger = ledger
        self.active_states = active_states
        self.account = None

    def verify_version_and_account(self, expected):
        self.account = None
        self.cli.verify_version_and_account(expected)
        self.account = expected

    def _active(self):
        require(self.account is not None, "unverified_account")
        rows = [r for r in self.ledger.list_sessions() if r.lifecycle_state in self.active_states]
        require(all(r.account_digest == self.account for r in rows), "account_changed")
        return rows

    def checked_sessions(self):
        listed, usage = self.cli.checked_sessions()
        active = self._active()
        names = {r.session_name for r in active}
        # Preserve *all* assignments and the provider's usage. The old reaper
        # interprets any research-* as owned, including a running V1 session.
        return {
            key: replace(s, session_name="external")
            if s.session_name.startswith("research-") and s.session_name not in names
            else s
            for key, s in listed.items()
        }, usage

    def stop_session(self, target):
        # Re-read ownership just before stop. The prefix, stale terminal rows,
        # missing names and a drop in server counts alone do not prove ownership.
        active = self._active()
        self.cli.verify_version_and_account(self.account)
        listed, _ = self.cli.checked_sessions()
        candidates = [s for s in listed.values() if target in (s.endpoint, s.session_name)]
        require(len(candidates) == 1, "session_ambiguous")
        live = candidates[0]
        owners = [
            r
            for r in active
            if (
                (r.session_name == live.session_name and r.endpoint in (None, live.endpoint))
                or (live.session_name == "?" and live.endpoint == r.endpoint)
            )
            and live.endpoint not in r.pre_existing_endpoints
        ]
        require(
            len(owners) == 1 and target in (owners[0].session_name, owners[0].endpoint),
            "ownership_unconfirmed",
        )
        self.cli.stop_session(target)


def admitted_controller(
    api: Any, authority: Authority, journal, pool, inbox, outbox, machine, health, stop
):
    """Preserve Finance's journal, recovery, remote claim, input checks and cancellation."""

    def target(task):
        # The pinned colab-task.v1 maps underlying symbols to IBKR and option roots to Theta.
        # A partial-symbol request may not drop a provider to get past the review.
        sources = set()
        if task.symbols:
            sources.add("ibkr")
        if task.options:
            sources.add("thetadata")
        route = hosted_route(
            machine.account, inbox.folder_id, pool.remote.folder_id, outbox.folder_id
        )
        return HostedTarget(route, frozenset(sources))

    def admission(task, *, running=False):
        try:
            row = authority.status(bundle(task), now=api.clock(), target=target(task))
            if running and row["state"] != "started":
                return "unavailable"
            return "expired" if row["expired"] else row["control"]
        except Refused as exc:
            return "permission" if str(exc) == "hosted_use_mismatch" else "unavailable"
        except (OSError, sqlite3.Error):
            return "unavailable"

    class ReviewedData:
        """Finance's owner thread alone accesses the pool. Recheck even between pointer and body."""

        task: Any = None

        def check(self):
            if (
                self.task is None
                or api.clock() >= self.task.expires
                or admission(self.task) != "enabled"
            ):
                raise RuntimeError("admission_pending")

        def fetch_file(self, name, limit):
            self.check()
            return pool.remote.fetch_file(name, limit)

        def store_file(self, name, data):
            self.check()
            return pool.remote.store_file(name, data)

    data = ReviewedData()

    class ReviewedMachine:
        """Keep Finance's recovery path independent of approval, even after revocation."""

        local = machine.local
        recover = machine.recover

        @property
        def account(self):
            return machine.account

        @account.setter
        def account(self, value):
            machine.account = value

        def run(self, task, name, manifest, payload, cancel, verify_result):
            class LiveGrant:
                def is_set(self):
                    # The remote claim and idle check can both outlive the grant.
                    # Finance checks this signal before allocation, uploads and exec.
                    if stop.is_set() or admission(task, running=True) != "enabled":
                        cancel.set()
                    return cancel.is_set()

                def wait(self, timeout):
                    return cancel.wait(timeout) or self.is_set()

            signal = LiveGrant()
            if signal.is_set():
                raise InterruptedError
            return machine.run(task, name, manifest, payload, signal, verify_result)

    class AdmissionLedger(api.Ledger):
        def claim(self, task, name, body, now):
            try:
                lease = authority.claim(
                    bundle(task), "drive", name, now=now, ttl=60, target=target(task)
                )
                authority.start(lease, now=api.clock())
            except Refused as exc:
                # A second consumer, paused grant or exhausted balance is a wait, not
                # a malformed manifest. No machine request precedes both durable claims.
                raise RuntimeError("admission_pending") from exc
            super().claim(task, name, body, now)

        def finish(self, task, state, reason, now, *, released=False, result=None):
            super().finish(task, state, reason, now, released=released, result=result)
            if released:
                # Finance only emits this transition after recovering the machine.
                # A crash in this gap leaves the reservation held for reconciliation.
                request = bundle(task)
                try:
                    row = authority.status(request, now=now)
                    receipt = self.db.execute(
                        "SELECT body FROM receipts WHERE task=?", (task.sha,)
                    ).fetchone()
                    authority.released(
                        request, row["generation"], sha256(receipt[0]).hexdigest(), now=now
                    )
                except (Refused, OSError, sqlite3.Error):
                    # Never obstruct release/receipt delivery on a stale or damaged grant.
                    # The next claim still sees the durable started state.
                    return

    class AdmissionController(api.Controller):
        def _cancelled(self, task):
            # Also consulted by the live-machine reaper while Drive is unavailable.
            return admission(task) != "enabled" or super()._cancelled(task)

        def advance(self, task, row):
            current = admission(task)
            if current == "permission":
                self.ledger.finish(task, "BLOCKED", "permission", api.clock())
                return
            if current in ("paused", "unavailable") and api.clock() < task.expires:
                if super()._cancelled(task):
                    self.ledger.finish(task, "CANCELLED", "cancelled", api.clock())
                return
            data.task = task
            try:
                super().advance(task, row)
            finally:
                data.task = None

    return AdmissionController(
        AdmissionLedger(journal.db),
        api.Pool(data, pool.sources),
        inbox,
        outbox,
        ReviewedMachine(),
        health,
        stop,
    )


def run_drive(root: Path, api: Any, private: Path, cfg):
    """Production-only loop for the enrolled, locked release. Same cleanup as Finance."""
    authority = installation(root)
    account = cfg["colab_account_sha256"]
    require(api.HEX.fullmatch(account), "invalid_research_identity")
    local = api.Local(api.external(root / "data/research") / "drive-colab")
    stop = Event()
    previous = {}
    controller = None

    def shutdown(*_):
        if not stop.is_set():
            stop.set()
            if controller:
                controller.cancel.set()

    try:
        for sig in (signal.SIGINT, signal.SIGTERM):
            previous[sig] = signal.signal(sig, shutdown)
        with api.journal(local) as journal:
            api.release(local, confirm_inactive=True)
            machine = api.DriveColab(local, account)
            history = api.History(private / "history.json")
            options = api.Settings.load(private / "options.json") if cfg["archive_theta"] else None
            sources = api.Sources(api.radar_root(root / "data"), history, options)
            inbox, data, outbox = api.folders(local, private / "research.conf", history)
            controller = admitted_controller(
                api,
                authority,
                journal,
                api.Pool(data, sources),
                inbox,
                outbox,
                machine,
                api.external(root / "run/production/backfill.json"),
                stop,
            )
            try:
                while not stop.is_set():
                    try:
                        controller.poll()
                    except api.TRANSIENT:
                        pass
                    if stop.wait(10):
                        break
            finally:
                controller.close()
            return int(journal.active() is not None)
    finally:
        for sig, handler in previous.items():
            signal.signal(sig, handler)
