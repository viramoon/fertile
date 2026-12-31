"""Owner-only market preparation. The existing writer remains the sole collector."""

from collections import defaultdict
from importlib import import_module
import os
from pathlib import Path
import time

from host_config import Config, check, decode, fields, private_dir, read, write
from production_listings import published
from production_market import definitions, visible_definitions
from production_policy import current, encode
from runtime_root import isolated_lab, market_data, read_settings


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
    """Return the isolated projection path and whether feedback can be imported."""
    _private = import_module("fertile_finance.runtime.strategy_library")._private

    settings = read_settings(root / "config/runtime.env")
    lab = Path(settings["FERTILE_LAB_ROOT"])
    executable = Path(settings["WEB_STRATEGY_LAB_PYTHON"])
    check(executable.is_absolute() and not executable.resolve().is_relative_to(lab))
    _, data = market_data(root, settings)
    check(isolated_lab(root, data, lab))
    try:
        _private(lab, directory=True)
    except FileNotFoundError:
        # The SDK binds terminal retries to the configured path and both
        # transports. It validates the directory under lock and never creates it.
        return lab, False
    return lab, True


def _host_policy(private):
    """Unmanaged installations have only the snapshot and their manual roster."""
    if os.path.lexists(private.parent / "production.json"):
        return current(Config(private.parents[1]))
    return None


def _active_definitions(private, settings, policy, reserve):
    """Only the host may select a roster. The collector path must agree with that choice."""
    manual = private / "definitions.csv"
    target = settings.get("definitions", str(manual))
    cfg = _host_policy(private)
    if cfg is not None:
        check(
            cfg["data_only_enabled"]
            and (not reserve or cfg["data_only_new_history"])
            and cfg["databento_license"] == policy.license_id
            # Finance writes the entire snapshot license into the development manifest.
            and (not policy.hosted_colab or cfg["eq_hosted_colab"])
            and all(
                cfg["eq_" + alias] and start >= cfg["eq_start"]
                for alias, start in settings["history_start"].items()
                if alias in ("summary", "daily")
            ),
            "market_grant",
        )
        if cfg["eq_official"]:
            path, text, _ = published(private.parents[1], cfg)
            check(target == str(path), "market_range")
            return definitions(text, verified=True)

    # Legacy settings may omit the path. Never open a path supplied by equities.json.
    check(target == str(manual), "market_range")
    rows = definitions(read(manual).decode())
    if cfg is not None:
        check(rows == definitions(cfg["eq_definitions"]), "market_range")
    return rows


def preparer(private, work, sources, publisher, cutoff, policy, reserve):
    source = import_module("fertile_finance.data_layer.source_plan")
    Catalog = import_module("fertile_finance.data_layer.market_requirements").Catalog
    Blocked = import_module("fertile_finance.data_layer.task_demands").Blocked
    MarketPreparer = import_module("fertile_finance.runtime.research.market_inputs").MarketPreparer

    settings = decode(read(private / "equities.json", 1024 * 1024))
    starts = settings["history_start"]
    check(settings["unmetered_only"] is True and type(reserve) is bool)
    access = [
        source.Access(feed, policy, True, operations=("history", "backfill"))
        for alias, feed in (("summary", source.SUMMARY), ("daily", source.SUMMARY_DAILY))
        if alias in settings["series"] and alias in starts
    ]
    check(access, "market_grant")
    # Preserve all listing dates and revisions until the request's as-of time is known.
    scope = defaultdict(list)
    for row in _active_definitions(private, settings, policy, reserve):
        scope[row[0]].append(row)

    class ScopedCatalog(Catalog):
        def resolve(self, part, rule, *, as_of_ns, now_ns, data_only=False):
            if not data_only or part.asset.kind not in ("stock", "etf"):
                raise Blocked("permission")
            day = str(part.day)
            allowed = {
                r[6]
                for r in visible_definitions(scope.get(part.asset.symbol, ()), as_of_ns)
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
    cfg = spec["data_only"]
    fields(cfg, "enabled", "feedback", "new_history", "inbox", "outbox")
    check(all(type(cfg[k]) is bool for k in ("enabled", "feedback", "new_history")))
    check(cfg["feedback"] or cfg["enabled"])
    check(not cfg["new_history"] or cfg["enabled"])
    private = root / "secrets/production"
    # A snapshot can lag behind a settings change. Neither side alone may
    # re-enable a channel, including the lab projection of market progress.
    host = _host_policy(private)
    enabled = cfg["enabled"] and (host is None or host["data_only_enabled"])
    feedback = cfg["feedback"] and (host is None or host["data_only_feedback"])
    if not (enabled or feedback):
        return
    if host is not None:
        check(
            cfg["inbox"] == host["data_only_in"] and cfg["outbox"] == host["data_only_out"],
            "drive_folder",
        )
    work = root / "run/production"
    profile = Path(spec["rclone_config"])
    inbox = snapshot.RcloneScopedDriveTransport("market-in", cfg["inbox"], rclone_config=profile)
    outbox = snapshot.RcloneScopedDriveTransport("market-out", cfg["outbox"], rclone_config=profile)
    publisher.check_exchange(inbox, outbox)
    snapshot.assert_disjoint_targets(inbox, outbox)
    lab, can_import = None, False
    if feedback:
        try:
            lab, can_import = lab_root(root)
        except (OSError, ValueError, KeyError):
            status["projection_failed"] += 1
    # Notes have their own grant and share only the verified exchange. A
    # stale collector license must stop market work without starving notes.
    if lab and can_import:
        try:
            receive = import_module("fertile_finance.runtime.unified.feedback").receive
            result = receive(lab, inbox)
            status.update(imported=result["imported"], invalid_feedback=result["invalid"])
        except Exception:
            status["projection_failed"] += 1
    if enabled:
        History = import_module("fertile_finance.data_layer.history_archive").History
        Sources = import_module("fertile_finance.data_layer.research_bars").Sources
        process_requests = import_module(
            "fertile_finance.runtime.research.data_only"
        ).process_requests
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
    if lab and not can_import:
        # Count an unavailable receiver even on a tick with no market work.
        status["projection_failed"] = max(1, status["projection_failed"])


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
