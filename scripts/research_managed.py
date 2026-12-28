"""Admit one operator-bound v4 computation, without a legacy execution fallback."""

from hashlib import sha256
from importlib import import_module
import json
import sqlite3
import threading
import time

from research_admission import Refused, cu, hosted_route, installation, require, verified
from research_routing import HeldPlan, hold_plan, managed


def bind(plan, body, route):
    """Select an exact input in the reviewed plan. Never import code from a request."""
    require(isinstance(body, dict), "program_mismatch")
    if body.get("schema") == "approved-neural.v1":
        require(
            set(body)
            == {
                "schema",
                "plan",
                "input",
                "worker_sha256",
                "probe_sha256",
                "manifest_sha256",
                "route_sha256",
                "metadata",
            }
            and plan.execution_venue == "hosted_colab"
            and plan.task_type == "deep_learning_factor"
            and body["route_sha256"] == route
            and body["plan"] == plan.key
            and len(plan.dataset_refs) == 1
            and body["input"] == plan.dataset_refs[0].canonical_uri
            and body["metadata"] == [],
            "program_mismatch",
        )
        try:
            neural = import_module("fertile_finance.runtime.research.neural_shard")
        except ImportError:
            raise Refused("program_required") from None
        return neural.NeuralProgram(
            plan,
            verified(body["worker_sha256"]),
            verified(body["manifest_sha256"]),
            verified(body["probe_sha256"]),
        )
    require(
        set(body)
        == {"schema", "plan", "input", "column", "worker_sha256", "route_sha256", "metadata"}
        and body["schema"] == "approved-column.v1"
        and body["route_sha256"] == route
        and body["plan"] == plan.key,
        "program_mismatch",
    )
    inputs = [ref for ref in plan.all_input_refs() if ref.canonical_uri == body["input"]]
    require(len(inputs) == 1, "program_input_required")
    try:
        calc = import_module("fertile_finance.runtime.research.shard_compute")
    except ImportError:
        raise Refused("program_required") from None
    return calc.ColumnProgram(plan.key, inputs[0], body["column"], verified(body["worker_sha256"]))


def metadata(plan, items):
    # The dev snapshot transport resolves data partitions. Reference-only
    # objects such as the universe come from the owner's approved catalog.
    snapshot = import_module("fertile_finance.data_layer.research_drive_snapshot")
    refs = import_module("fertile_finance.core.object_ref")
    expected = {
        ref.identity_slot: ref
        for ref in plan.all_input_refs()
        if ref.kind not in snapshot.SNAPSHOT_ALLOWED_KINDS
    }
    found = {}
    for raw in items:
        envelope = refs.Envelope.from_dict(raw)
        slot = envelope.ref.identity_slot
        require(slot not in found and expected.get(slot) == envelope.ref, "metadata_mismatch")
        found[slot] = envelope
    require(found.keys() == expected.keys(), "missing_metadata")
    return found


class GuardedCli:
    """Serialize the first irreversible start. Teardown stays available on revocation."""

    def __init__(self, cli, owner, plan, worker, check):
        self.cli = cli
        self.owner = owner
        self.plan = plan
        self.request = managed(plan)
        self.worker = worker
        self.check = check
        self.lock = threading.Lock()
        self.lease = None

    def __getattr__(self, name):
        return getattr(self.cli, name)

    def authorize(self, first=False):
        with self.lock:
            now = int(time.time())
            require(now < self.plan.expires_at, "expired")
            self.check()
            row = self.owner.status(self.request, now=now)
            require(row["control"] == "enabled" and not row["expired"], "not_enabled")
            require(
                row["ceiling_micro_cu"] >= cu(self.plan.budget.max_compute_units),
                "budget_exhausted",
            )
            if self.lease is None:
                require(first, "unclaimed")
                lease = self.owner.claim(self.request, "managed", self.worker, now=now, ttl=60)
                self.owner.start(lease, now=int(time.time()))
                self.lease = lease
            else:
                require(
                    row["generation"] == self.lease.generation and row["state"] == "started",
                    "stale_lease",
                )

    def create_session(self, *args, **kwargs):
        self.authorize(first=True)
        return self.cli.create_session(*args, **kwargs)

    def confirm_neural_output(self):
        self.authorize()

    def upload_file(self, *args, **kwargs):
        self.authorize()
        return self.cli.upload_file(*args, **kwargs)

    def exec_script(self, *args, **kwargs):
        self.authorize()
        return self.cli.exec_script(*args, **kwargs)


def evidence(runtime, plan, outcome):
    """Check the read-back against the full report and each local proof of teardown."""
    program = runtime.program
    report = outcome.result_manifest
    neural = getattr(program, "purpose", None) == "neural_training"
    require(
        not runtime.simulation
        and not runtime.validation_only
        and not plan.is_synthetic
        and outcome.status == "computation_verified"
        and outcome.route == "hosted_colab"
        and outcome.plan_digest == plan.key
        and report
        and report.plan_digest == plan.key
        and report.program == program.key
        and report.purpose == ("neural_training" if neural else "column_sum")
        and report.observations > 0
        and (report.total_units is None) == neural
        and 0
        < outcome.total_shards
        == outcome.completed_shards
        == len(outcome.shard_receipts)
        == report.completed_shards,
        "unverified_result",
    )
    api = import_module("fertile_finance.core.research_plan")
    raw = runtime.research_out.get_bytes(
        f"computations/{program.key}/reports/{plan.key}.json", max_bytes=131072
    )
    require(raw == api.encode({**report.to_dict(), "simulated": False}), "report_changed")
    attempts = set()
    for shard, row in outcome.shard_receipts.items():
        calc = row.computation
        require(
            row.plan_digest == plan.key
            and row.shard_id == shard
            and calc
            and calc.program == program.key
            and calc.engine in ("remote_cpu", "remote_gpu")
            and calc.attempt not in attempts,
            "unverified_attempt",
        )
        verified(calc.input_sha256)
        verified(calc.output_sha256)
        runtime._check_computation(row)
        attempts.add(verified(calc.attempt))
    if neural:
        api = import_module("fertile_finance.runtime.research.neural_shard")
        require(isinstance(program, api.NeuralProgram), "program_mismatch")
        api.read_model(runtime, plan, outcome)
    return sha256(raw).hexdigest()


def release(cli, runtime, proof):
    # Check the server in addition to terminal journal entries. Session charges
    # remain reserved for independent metering, even after confirmed release.
    require(cli.lease is not None, "release_unconfirmed")
    cli.verify_version_and_account(runtime.account_digest)
    live, _ = cli.checked_sessions()
    rows = [s for s in runtime.session_ledger.list_sessions() if s.plan_digest == cli.plan.key]
    require(
        rows
        and all(
            s.account_digest == runtime.account_digest
            and s.stopped_at is not None
            and s.lifecycle_state in ("stopped", "failed", "reaped", "aborted_init")
            and s.endpoint not in live
            and s.session_name not in {x.session_name for x in live.values()}
            for s in rows
        ),
        "release_unconfirmed",
    )
    statement = json.dumps(
        [cli.plan.key, cli.lease.generation, proof, sorted(s.session_name for s in rows)]
    )
    cli.owner.released(
        cli.request,
        cli.lease.generation,
        sha256(statement.encode()).hexdigest(),
        now=int(time.time()),
    )


def route(dispatcher, root, plan, now, *, revision=None):
    """The only possible hosted entry, apart from injected local test fixtures."""
    from production_research_dispatcher import accepting

    held = hold_plan(root, plan, now=now)
    if held.status != "program_required" or not hasattr(dispatcher, "bind_approved"):
        return held
    try:
        require(
            not plan.is_synthetic
            and plan.execution_venue == "hosted_colab"
            and not any(r.id.startswith("synthetic/") for r in plan.all_input_refs()),
            "hosted_input_required",
        )
        approval = dispatcher.read_approval(plan.key)
        if approval is None:
            return held
        folders = dispatcher.folders
        route_key = hosted_route(
            dispatcher.account_digest,
            folders["research-in"],
            folders["research-dev"],
            folders["research-out"],
        )
        program = bind(plan, approval, route_key)
        owner = installation(root)
        row = owner.status(managed(plan), now=now)
        require(row["ceiling_micro_cu"] >= cu(plan.budget.max_compute_units), "budget_exhausted")

        def check():
            require(dispatcher.read_approval(plan.key) == approval, "program_withdrawn")
            require(accepting(root, revision), "paused")
            health = dispatcher.health_signal.check_health(now_ts=int(time.time()))
            require(not health.should_pause_new_allocations, "paused_production_health_guard")

        cli = GuardedCli(dispatcher.colab_cli, owner, plan, dispatcher.dispatcher_id, check)
        check()
        runtime = dispatcher.bind_approved(program, cli)
        require(not runtime.simulation and not runtime.validation_only, "simulation_forbidden")
        # Avoid creating even the historical local-node routing record on denied input.
        envelopes = runtime._resolve_envelopes(plan, metadata(plan, approval["metadata"]))
        eligible, _ = runtime._check_licenses_and_route(plan, envelopes, now_ts=now)
        require(eligible, "hosted_license_required")
        try:
            outcome = runtime.dispatch_plan(plan, catalog_envelopes=envelopes, now_ts=now)
            if outcome.status != "computation_verified":
                return HeldPlan(
                    plan.key,
                    outcome.status,
                    colab_sessions_allocated=outcome.colab_sessions_allocated,
                )
            proof = evidence(runtime, plan, outcome)
        except Exception:
            # A failed neural run may still have incurred charges. Confirm
            # all stops independently and retain the reservation for metering.
            if cli.lease is not None and getattr(program, "purpose", None) == "neural_training":
                failure = sha256(("failed-neural:" + program.key).encode("ascii")).hexdigest()
                release(cli, runtime, failure)
            raise
        release(cli, runtime, proof)
        check()
        current = int(time.time())
        state = owner.status(cli.request, now=current)
        require(
            current < plan.expires_at
            and state["control"] == "enabled"
            and not state["expired"]
            and cli.lease is not None
            and state["generation"] == cli.lease.generation
            and state["state"] in ("released", "settled"),
            "not_enabled",
        )
        return outcome
    except Refused as exc:
        return HeldPlan(plan.key, str(exc))
    except (
        OSError,
        ValueError,
        TypeError,
        RuntimeError,
        KeyError,
        ImportError,
        sqlite3.Error,
        AttributeError,
    ):
        return HeldPlan(plan.key, "verification_or_recovery_required")
