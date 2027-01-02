"""Owner-only market preparation. The existing writer remains the sole collector."""

from collections import defaultdict
from dataclasses import replace
from datetime import date
from importlib import import_module
import os
import re
from pathlib import Path
import time

from host_config import Config, Refused, check, decode, fields, private_dir, read, write
from production_listings import published
from production_market import definitions, history_ranges, history_starts, visible_definitions
from production_policy import current, encode, market_permissions, option_history_scope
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


KEY = re.compile("[0-9a-f]{64}")
LABEL = re.compile("[A-Za-z0-9@.:_/+-]{1,160}")
MAX_TASKS = 30
MAX_ROWS = 50


def _progress(receipt):
    """Only expose the status projection, never transport settings or object references."""
    key = receipt["request"]
    check(isinstance(key, str) and KEY.fullmatch(key))

    def row(item, metadata):
        result = {}
        for field in metadata:
            value = item.get(field)
            if field == "version" and not value:
                value = (item.get("provenance") or {}).get("version")
            if value is None or value == "":
                continue
            check(isinstance(value, str) and LABEL.fullmatch(value))
            result[field] = value
        for field in ("required", "verified"):
            count = item.get(field, 0)
            check(type(count) is int and 0 <= count < 2**53)
            result[field] = count
        check(result["verified"] <= result["required"] and "state" in result)
        return result

    state = ("code", "state")
    datasets = receipt.get("datasets", [])
    check(type(datasets) is list)
    rows = [
        row(item, (*state, "instrument_id", "dataset", "frequency", "source", "product", "version"))
        for item in datasets[:MAX_ROWS]
    ]
    return dict(request=key, **row(receipt, state), datasets=rows)


def _cancel_path(work, key):
    check(isinstance(key, str) and KEY.fullmatch(key), "market_request")
    return work.parents[1] / "secrets/production/market-cancellations" / (key + ".json")


def summary(work) -> dict:
    try:
        raw = decode(read(work / "market-requests-status.json", 1024 * 1024))
        check(set(raw) <= {*COUNTS, "state", "checked_at", "tasks"})
        check(raw["state"] in STATES)
        check(all(type(raw[k]) is int and 0 <= raw[k] < 2**53 for k in (*COUNTS, "checked_at")))
        if 0 <= int(time.time()) - raw["checked_at"] <= 600:
            tasks = [_progress(row) for row in raw.get("tasks", [])[:MAX_TASKS]]
            for task in tasks:
                task["cancelling"] = (
                    _cancel_path(work, task["request"]).exists() and task["state"] == "pending"
                )
            return {**{k: raw[k] for k in ("state", "checked_at", *COUNTS)}, "tasks": tasks}
    except (OSError, ValueError, TypeError, KeyError):
        pass
    return {"state": "waiting"}


def cancel(work, key):
    path = _cancel_path(work, key)
    check(
        any(
            t["request"] == key and t["state"] == "pending" for t in summary(work).get("tasks", [])
        ),
        "market_request",
    )
    private_dir(path.parent.parent)
    write(path, encode(dict(schema="market-cancel.v2", request=key)))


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


def _active_definitions(private, settings, policy, reserve, cfg):
    """Only the host may select a roster. The collector path must agree with that choice."""
    manual = private / "definitions.csv"
    target = settings.get("definitions", str(manual))
    if cfg is not None:
        permitted = history_starts(cfg)
        check(
            cfg["market_requests_enabled"]
            and (not reserve or cfg["market_requests_new_history"])
            and cfg["databento_license"] == policy.license_id
            and all(
                alias in permitted and start >= permitted[alias]
                for alias, start in settings["history_start"].items()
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
    if cfg is not None and cfg["eq_definitions"]:
        check(rows == definitions(cfg["eq_definitions"]), "market_range")
    return rows


def _backfill_ends(settings, cfg):
    """Intersect the active host and collector limits for each equity product."""
    limits = history_ranges(cfg) if cfg is not None else {}
    modes = settings.get("history_end_mode", {})
    ends = settings.get("history_end", {})
    check(isinstance(modes, dict) and isinstance(ends, dict), "market_grant")
    result = {}
    for alias, start in settings["history_start"].items():
        end = ends.get(alias)
        mode = modes.get(alias)
        check(mode in (None, "fixed", "continuous"), "market_grant")
        if end in (None, "", "continuous") or mode == "continuous":
            check(mode != "fixed", "market_grant")
            end = None
        else:
            check(date.fromisoformat(end).isoformat() == end and start <= end, "market_grant")
        host_end = limits.get(alias, {}).get("effective_end")
        if host_end or end:
            result[alias] = min(value for value in (host_end, end) if value)
    return result


def preparer(private, work, sources, publisher, cutoff, licenses, reserve):
    source = import_module("fertile_finance.data_layer.source_plan")
    Catalog = import_module("fertile_finance.data_layer.market_requirements").Catalog
    Blocked = import_module("fertile_finance.data_layer.task_demands").Blocked
    MarketPreparer = import_module("fertile_finance.runtime.research.market_inputs").MarketPreparer
    check(type(reserve) is bool, "market_grant")
    cfg = _host_policy(private)
    if cfg:
        check(
            cfg["market_requests_enabled"] and (not reserve or cfg["market_requests_new_history"]),
            "market_grant",
        )
    access = []
    starts = {}
    ends = {}
    scope = defaultdict(list)
    failures = []

    def grant(feed, policy):
        access.append(
            source.Access(
                feed, policy, True, operations=("history", "backfill") if reserve else ("history",)
            )
        )

    # Keep listing authority on the host. Failure to load a roster does not
    # prevent a separately licensed index or option request from advancing.
    if "databento" in licenses:
        try:
            settings = decode(read(private / "equities.json", 1024 * 1024))
            check(settings["unmetered_only"] is True, "market_grant")
            policy = licenses["databento"]
            rows = _active_definitions(private, settings, policy, reserve, cfg)
            ends = _backfill_ends(settings, cfg)
            for row in rows:
                scope[row[0]].append(row)
            starts = settings["history_start"]
            for alias, feed in (
                ("mini", source.MINI),
                ("daily", source.SUMMARY_DAILY),
            ):
                if alias in starts and alias in settings["series"]:
                    grant(feed, policy)
        except (OSError, ValueError, KeyError, TypeError) as error:
            failures.append(error)

    if "ibkr" in licenses:
        grant(source.TRADES, licenses["ibkr"])
    # The current host policy and the collector file can be at different
    # revisions during a subscription change. Never expand either one.
    option_limits = {}
    if (
        "thetadata" in licenses
        and sources.options is not None
        and (cfg is None or market_permissions(cfg)["thetadata"])
    ):
        options = sources.options
        items = option_history_scope(cfg["theta"], cfg)["items"] if cfg is not None else {}
        if not isinstance(items, dict):
            raise Refused("market_grant")
        for stream, item in (
            ("chain", "chain"),
            ("open_interest", "daily_oi"),
            ("ohlc", "minute_ohlcv"),
            ("greeks_eod", "eod_greeks"),
            ("greeks_second_order", "minute_greeks"),
            ("trade_quote", "historical_trades_quotes"),
        ):
            if not options.item_enabled(item) or (cfg is not None and not items[item]["enabled"]):
                continue
            if cfg is not None:
                option_limits[stream] = items[item]
            grant(source.Feed("thetadata", "options", stream), licenses["thetadata"])
    if failures and not access:
        raise failures[0]

    class ScopedCatalog(Catalog):
        def resolve(self, part, rule, *, as_of_ns, now_ns, data_only=False):
            resolve = super().resolve
            args = dict(as_of_ns=as_of_ns, now_ns=now_ns, data_only=data_only)
            if part.asset.kind == "option":
                binding = resolve(part, rule, **args)
                limit = option_limits.get(binding.access.feed.stream)
                if limit and (
                    str(part.day) < limit["history_start"]
                    or (limit["history_end"] and str(part.day) > limit["history_end"])
                ):
                    raise Blocked("outside_lifecycle")
                return binding
            if part.asset.kind not in ("stock", "etf"):
                return resolve(part, rule, **args)
            day = str(part.day)
            allowed = {
                r[6]
                for r in visible_definitions(scope.get(part.asset.symbol, ()), as_of_ns)
                if r[:3] == [part.asset.symbol, part.asset.venue, part.asset.kind]
                and r[3] <= day
                and (not r[4] or day <= r[4])
            }
            if not allowed:
                raise Blocked("unlisted" if starts else "permission")
            binding = resolve(part, rule, **args)
            if (
                binding.alias not in starts
                or day < starts[binding.alias]
                or binding.definition not in allowed
            ):
                raise Blocked("permission")
            if binding.alias in ends and day > ends[binding.alias]:
                # The cutoff limits new requests only. Keep verified data readable.
                return replace(binding, access=replace(binding.access, operations=("history",)))
            return binding

    return MarketPreparer(
        ScopedCatalog(sources, access),
        publisher,
        # Preserve prior reservations. Renaming this journal could move an
        # already assigned development day into holdout after an upgrade.
        private_dir=private / "data-only-journal",
        health=work / "backfill.json",
        dev_cutoff_ns=cutoff,
        reserve_new_history=reserve,
    )


def _licenses(spec, host, license_for):
    approved = market_permissions(host) if host is not None else None
    result = {}
    for name, prefix in (("databento", "eq"), ("ibkr", "ib"), ("thetadata", "theta")):
        if approved is not None and not approved[name]:
            continue
        try:
            policy = license_for(name)
            if host is not None:
                key = "databento" if name == "databento" else prefix
                check(policy.license_id == host[key + "_license"], "market_grant")
            result[name] = policy
        except (KeyError, ValueError, TypeError):
            continue
    return result


def process(root, spec, publisher, cutoff, license_for, status):
    snapshot = import_module("fertile_finance.data_layer.research_drive_snapshot")
    cfg = spec["market_requests"]
    fields(
        cfg,
        "enabled",
        "feedback",
        "new_history",
        "inbox",
        "outbox",
        "default_priority",
        "default_ttl_days",
    )
    check(type(cfg["default_priority"]) is int and 0 <= cfg["default_priority"] <= 9)
    check(type(cfg["default_ttl_days"]) is int and 1 <= cfg["default_ttl_days"] <= 7)
    check(all(type(cfg[k]) is bool for k in ("enabled", "feedback", "new_history")))
    check(cfg["feedback"] or cfg["enabled"])
    check(not cfg["new_history"] or cfg["enabled"])
    private = root / "secrets/production"
    # A snapshot can lag behind a settings change. Neither side alone may
    # re-enable a channel, including the lab projection of market progress.
    host = _host_policy(private)
    enabled = cfg["enabled"] and (host is None or host["market_requests_enabled"])
    feedback = cfg["feedback"] and (host is None or host["market_requests_feedback"])
    if not (enabled or feedback):
        return
    if host is not None:
        check(
            cfg["inbox"] == host["market_requests_in"]
            and cfg["outbox"] == host["market_requests_out"],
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
            moved = private / "market-feedback.migrated"
            if not moved.exists():
                engine = import_module("fertile_finance.runtime.research.market_requests")
                write(moved, encode(engine.migrate_feedback(inbox)))
            receive = import_module("fertile_finance.runtime.unified.feedback").receive
            result = receive(lab, inbox)
            status.update(imported=result["imported"], invalid_feedback=result["invalid"])
        except Exception:
            status["projection_failed"] += 1
    if enabled:
        History = import_module("fertile_finance.data_layer.history_archive").History
        Sources = import_module("fertile_finance.data_layer.research_bars").Sources
        engine = import_module("fertile_finance.runtime.research.market_requests")
        licenses = _licenses(spec, host, license_for)
        options = None
        if "thetadata" in licenses:
            try:
                Settings = import_module("fertile_finance.data_layer.option_history.store").Settings
                options = Settings.load(private / "options.json")
                check(
                    options.license == licenses["thetadata"].license_id
                    and options.archive_config == str(private / "history.json"),
                    "license",
                )
            except (OSError, ValueError, KeyError, TypeError):
                options = None
                licenses.pop("thetadata")
        sources = Sources(
            root / "data/market-radar", History(private / "history.json"), options, production=True
        )
        owner = preparer(private, work, sources, publisher, cutoff, licenses, cfg["new_history"])
        journal = private_dir(private / "data-only-queue")
        migrated = journal / "market-v2.migrated"
        if not migrated.exists():
            result = engine.migrate_requests(owner, inbox, outbox, journal)
            if result["complete"]:
                write(migrated, encode(result))
        tasks = {}

        def progress(receipt):
            try:
                item = _progress(receipt)
                tasks[item["request"]] = item
            except (ValueError, TypeError, KeyError):
                status["projection_failed"] += 1

        def cancelled(key):
            path = _cancel_path(work, key)
            return path.exists() and decode(read(path, 512)) == dict(
                schema="market-cancel.v2", request=key
            )

        counts = engine.process_requests(
            owner,
            inbox,
            outbox,
            journal,
            lab_root=lab,
            on_progress=progress,
            cancelled=cancelled,
            default_priority=cfg["default_priority"],
            default_ttl_days=cfg["default_ttl_days"],
        )
        for name in COUNTS:
            status[name] += counts.get(name, 0)
        ordered = sorted(tasks.values(), key=lambda t: t["state"] != "pending")
        status["tasks"] = ordered[:MAX_TASKS]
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
    write(root / "run/production/market-requests-status.json", encode(payload))
    return payload
