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
    """Only an existing lease can be settled. No new allocation is possible."""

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

    class AdmissionLedger(api.Ledger):
        def claim(self, *args, **kwargs):
            raise RuntimeError("retired_coordinator")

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
            if super()._cancelled(task):
                return True
            try:
                row = authority.status(bundle(task), now=api.clock(), target=target(task))
            except (Refused, OSError, sqlite3.Error) as exc:
                # A damaged grant cannot authorize migration or erase a pending item.
                raise OSError("admission_unavailable") from exc
            if row["control"] == "paused":
                raise OSError("admission_paused")
            return row["expired"] or row["control"] != "enabled"

    return AdmissionController(
        AdmissionLedger(journal.db), pool, inbox, outbox, machine, health, stop
    )


def settle(controller, api, private, cfg):
    """An older pinned runtime can still recover a lease, but cannot claim work."""
    if not hasattr(controller, "drain"):
        controller.reap()
        controller.flush()
        return
    destination = None
    if cfg.get("market_requests_enabled"):
        destination = api.market_inbox(private / "research-snapshot.json")
    controller.drain(destination)


def run_drive(root: Path, api: Any, private: Path, cfg, *, enrolled=True):
    """Production-only loop for the enrolled, locked release. Same cleanup as Finance."""
    authority = installation(root) if enrolled else None
    account = cfg["colab_account_sha256"]
    require(api.HEX.fullmatch(account), "invalid_research_identity")
    local = api.Local(api.external(root / "data/research") / "drive-colab")
    stop = Event()
    previous = {}
    controller = None

    def shutdown(*_):
        if not stop.is_set():
            stop.set()
            if controller and hasattr(controller, "cancel"):
                controller.cancel.set()

    try:
        for sig in (signal.SIGINT, signal.SIGTERM):
            previous[sig] = signal.signal(sig, shutdown)
        with api.journal(local) as journal:
            api.release(local, confirm_inactive=True)
            machine = api.DriveColab(local, account)
            history = api.History(private / "history.json")
            options = (
                api.Settings.load(private / "options.json")
                if cfg["theta"] != "off" and cfg["archive_theta"]
                else None
            )
            sources = api.Sources(api.radar_root(root / "data"), history, options)
            inbox, data, outbox = api.folders(local, private / "research.conf", history)
            args = (
                journal,
                api.Pool(data, sources),
                inbox,
                outbox,
                machine,
                api.external(root / "run/production/backfill.json"),
                stop,
            )
            controller = (
                admitted_controller(api, authority, *args)
                if authority is not None
                else api.Controller(*args)
            )
            try:
                while not stop.is_set():
                    try:
                        settle(controller, api, private, cfg)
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
