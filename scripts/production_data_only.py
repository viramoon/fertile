"""Owner-only market preparation. The existing writer remains the sole collector."""

from importlib import import_module
from pathlib import Path
import time

from host_config import check, decode, fields, private_dir, read, write
from production_market import definitions, visible_definitions
from production_policy import encode
from runtime_root import read_settings


COUNTS = (
    "ready",
    "pending",
    "blocked",
    "invalid",
    "unavailable",
    "remaining",
    "projection_failed",
    "imported",
    "invalid_feedback",
)
STATES = ("checked", "waiting", "version", "unavailable")


def summary(work):
    """Expose only recent aggregate counters to the setup console."""
    try:
        raw = decode(read(work / "data-only-status.json", 2048))
        fields(raw, "state", "checked_at", *COUNTS)
        check(raw["state"] in STATES)
        check(all(type(raw[k]) is int and 0 <= raw[k] < 2**53 for k in (*COUNTS, "checked_at")))
        if 0 <= int(time.time()) - raw["checked_at"] <= 600:
            return raw
    except (OSError, ValueError, TypeError, KeyError):
        pass
    return {"state": "waiting"}


def lab_root(root):
    """Never create a lab, use its interpreter or change execution state."""
    _private = import_module("fertile_finance.runtime.strategy_library")._private

    settings = read_settings(root / "config/runtime.env")
    lab = Path(settings["FERTILE_LAB_ROOT"])
    executable = Path(settings["WEB_STRATEGY_LAB_PYTHON"])
    _private(lab, directory=True)
    check(executable.is_absolute() and not executable.resolve().is_relative_to(lab))
    for key in ("secrets", "config", "run", "data/market-radar"):
        other = (root / key).resolve()
        check(not lab.is_relative_to(other) and not other.is_relative_to(lab))
    return lab


def preparer(private, work, sources, publisher, cutoff, policy, reserve):
    source = import_module("fertile_finance.data_layer.source_plan")
    Catalog = import_module("fertile_finance.data_layer.market_requirements").Catalog
    Blocked = import_module("fertile_finance.data_layer.task_demands").Blocked
    MarketPreparer = import_module("fertile_finance.runtime.research.market_inputs").MarketPreparer

    settings = decode(read(private / "equities.json"))
    scope = definitions(read(private / "definitions.csv").decode())
    starts = settings["history_start"]
    check(settings["unmetered_only"] is True and type(reserve) is bool)
    access = [
        source.Access(feed, policy, True, operations=("history", "backfill"))
        for alias, feed in (("summary", source.SUMMARY), ("daily", source.SUMMARY_DAILY))
        if alias in settings["series"] and alias in starts
    ]
    check(access, "market_grant")

    class ScopedCatalog(Catalog):
        def resolve(self, part, rule, *, as_of_ns, now_ns, data_only=False):
            if not data_only or part.asset.kind not in ("stock", "etf"):
                raise Blocked("permission")
            day = str(part.day)
            allowed = {
                r[6]
                for r in visible_definitions(scope, as_of_ns)
                if r[:3] == [part.asset.symbol, part.asset.venue, part.asset.kind]
                and r[3] <= day
                and (not r[4] or day <= r[4])
            }
            if not allowed:
                raise Blocked("unlisted")
            binding = super().resolve(part, rule, as_of_ns=as_of_ns, now_ns=now_ns, data_only=True)
            if (
                binding.alias not in starts
                or day < starts[binding.alias]
                or binding.definition not in allowed
            ):
                raise Blocked("permission")
            return binding

    return MarketPreparer(
        ScopedCatalog(sources, access),
        publisher,
        private_dir=private / "data-only-journal",
        health=work / "backfill.json",
        dev_cutoff_ns=cutoff,
        reserve_new_history=reserve,
    )


def process(root, spec, publisher, cutoff, license_for, status):
    snapshot = import_module("fertile_finance.data_layer.research_drive_snapshot")
    History = import_module("fertile_finance.data_layer.history_archive").History
    Sources = import_module("fertile_finance.data_layer.research_bars").Sources
    process_requests = import_module("fertile_finance.runtime.research.data_only").process_requests
    receive = import_module("fertile_finance.runtime.unified.feedback").receive

    cfg = spec["data_only"]
    fields(cfg, "enabled", "feedback", "new_history", "inbox", "outbox")
    check(all(type(cfg[k]) is bool for k in ("enabled", "feedback", "new_history")))
    check(cfg["feedback"] or cfg["enabled"])
    check(not cfg["new_history"] or cfg["enabled"])
    private = root / "secrets/production"
    work = root / "run/production"
    profile = Path(spec["rclone_config"])
    inbox = snapshot.RcloneScopedDriveTransport("market-in", cfg["inbox"], rclone_config=profile)
    outbox = snapshot.RcloneScopedDriveTransport("market-out", cfg["outbox"], rclone_config=profile)
    publisher.check_exchange(inbox, outbox)
    snapshot.assert_disjoint_targets(inbox, outbox)
    lab = None
    if cfg["feedback"]:
        try:
            lab = lab_root(root)
        except (OSError, ValueError, KeyError):
            status["projection_failed"] += 1
    if cfg["enabled"]:
        sources = Sources(
            root / "data/market-radar", History(private / "history.json"), None, production=True
        )
        owner = preparer(
            private, work, sources, publisher, cutoff, license_for("databento"), cfg["new_history"]
        )
        counts = process_requests(
            owner, inbox, outbox, private_dir(private / "data-only-queue"), lab_root=lab
        )
        for name in COUNTS:
            status[name] += counts.get(name, 0)
    if lab:
        try:
            result = receive(lab, inbox)
            status.update(imported=result["imported"], invalid_feedback=result["invalid"])
        except Exception:
            status["projection_failed"] += 1


def tick(root, spec, publisher, cutoff, license_for):
    """A transport or optional SDK failure cannot interrupt regular publications."""
    status = dict.fromkeys(COUNTS, 0)
    try:
        process(root, spec, publisher, cutoff, license_for, status)
        state = "checked"
    except ImportError:
        state = "version"
    except Exception:
        state = "unavailable"
    payload = {**status, "state": state, "checked_at": int(time.time())}
    write(root / "run/production/data-only-status.json", encode(payload))
    return payload
