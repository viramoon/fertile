"""One private source per short-lived production job, with a durable attempt receipt."""

from calendar import timegm
from datetime import date, datetime, timedelta, UTC
from functools import partial
from hashlib import sha256
from pathlib import Path
from time import monotonic
import re
import subprocess
import sys
from urllib.parse import urlsplit
from zoneinfo import ZoneInfo

from host_config import check, decode, exclusive, private_dir, read, sync, write
from production_policy import encode, TOKEN

NY = ZoneInfo("America/New_York")
WINDOWS = ("pre_release", "pre_market", "after_close", "follow_up", "weekly")
TERMINAL = {"ready", "missing", "budget_exhausted", "deferred", "binding_conflict", "late"}
NAME = re.compile("[a-z][a-z0-9_-]{0,40}")


def clock(text):
    value = datetime.fromisoformat(text)
    check(value.utcoffset() is not None, "timezone")
    return value.astimezone(UTC)


def _utc(when):
    return when.astimezone(UTC).isoformat().replace("+00:00", "Z")


def _settings(root):
    cfg = decode(read(root / "secrets/macro-schedule.json"))
    check(
        cfg["schema"] == "macro-schedule.v1"
        and isinstance(cfg["sources"], dict)
        and len(cfg["sources"]) <= 32
        and isinstance(cfg["events"], list)
        and len(cfg["events"]) <= 256
        and type(cfg["web"]) is bool
    )
    return cfg


def schedule(root):
    """Absence keeps the single macro_source Drive job unchanged."""
    try:
        cfg = _settings(root)
    except FileNotFoundError:
        return ()
    names = [
        k
        for k, v in cfg["sources"].items()
        if NAME.fullmatch(k)
        and k not in {"web", "report"}
        and isinstance(v, dict)
        and v.get("enabled") is True
    ]
    if cfg["web"] is True:
        names.append("web")
    return tuple(sorted(names))


def health(root, name, process):
    """A polling worker can exit cleanly while its source is cooling down."""
    if name in {"web", "report"} or process in {"retrying", "disabled"}:
        return process
    folder = root / "macro-jobs" / name
    try:
        # The collector can stop before the first receipt or leave an old success.
        pending = (folder / "pending").exists()
        status = decode(read(folder / "health.json"))["status"]
    except FileNotFoundError:
        status = None
    except (OSError, KeyError, ValueError):
        return "attention"
    if status in ("expired", "limited"):
        return "attention"
    if pending or status in ("failed", "pending"):
        return "retrying"
    return process


def due(event, now, session):
    planned = clock(event["scheduled_at"])
    cutoff = min(planned, clock(event.get("released_at", event["scheduled_at"])))
    local = now.astimezone(NY)
    minutes = local.hour * 60 + local.minute
    days = (local.date() - planned.astimezone(NY).date()).days
    windows = event["windows"]
    check(isinstance(windows, list) and set(windows) <= set(WINDOWS))
    if (
        "pre_release" in windows
        and now < cutoff
        and timedelta(minutes=15) <= planned - now <= timedelta(minutes=30)
    ):
        yield "pre_release"
    if not session(local.date()):
        return
    if -7 <= days <= 0 and now < cutoff:
        if "pre_market" in windows and 8 * 60 + 30 <= minutes < 9 * 60 + 30:
            yield "pre_market"
        if "after_close" in windows and 16 * 60 <= minutes < 17 * 60:
            yield "after_close"
    if (
        "follow_up" in windows
        and 1 <= days <= 7
        and minutes >= 8 * 60
        and not any(session(local.date() - timedelta(days=n)) for n in range(1, days))
    ):
        yield "follow_up"
    if "weekly" in windows and local.weekday() == 4 and 0 <= days < 7 and minutes >= 17 * 60:
        yield "weekly"


def _invoke(args, env):
    result = subprocess.run(
        args,
        env=env,
        stdin=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
        stdout=subprocess.PIPE,
        timeout=240,
        check=True,
    )
    check(len(result.stdout) <= 65536)
    return decode(result.stdout)


def _resolve(root, event, now):
    """Bind the host-reviewed event to the latest *recorded* official calendar UID."""
    ref = urlsplit(event["source_ref"])
    check(
        ref.scheme == "https"
        and ref.hostname
        in ("www.bls.gov", "www.bea.gov", "www.federalreserve.gov", "www.sec.gov", "data.sec.gov")
    )
    if "calendar" not in event:
        return event
    from importlib import import_module

    MacroArchive = import_module("fertile_finance.data_layer.macro_archive").MacroArchive
    alias = event["calendar"]
    check(NAME.fullmatch(alias))
    archive = MacroArchive(root / "secrets" / f"macro-{alias}.json")
    check(archive.source(alias) in ("bea-calendar", "bls-calendar", "fomc-calendar"))
    rows = archive.read(
        alias,
        cutoff_ns=str(timegm(now.utctimetuple()) * 10**9),
        visibility="recorded",
        series=event["uid"],
        latest=True,
    )
    rows = [row for row in rows if row["release_id"] == event.get("release_id", event["uid"])]
    # Changes and cancellations may have different archive lanes.
    newest = max(int(row["available_ns"]) for row in rows)
    rows = [row for row in rows if int(row["available_ns"]) == newest]
    check(len(rows) == 1 and rows[0]["kind"] in {"capture", "schedule_moved"}, "unconfirmed")
    details = rows[0]["details"]
    # A date-only FOMC meeting never implies an intraday statement time.
    check("scheduled_ns" in details and details.get("status") == "CONFIRMED", "unconfirmed")
    return {
        **event,
        "scheduled_at": _utc(datetime.fromtimestamp(int(details["scheduled_ns"]) // 10**9, UTC)),
    }


def _request(event, window):
    job = {key: event[key] for key in ("event_id", "series", "period", "unit", "allowed_domains")}
    check(job["allowed_domains"] and isinstance(job["allowed_domains"], list))
    check(
        all(
            isinstance(job[key], str) and 0 < len(job[key]) <= 128
            for key in ("event_id", "series", "period", "unit")
        )
    )
    task = {"weekly": "summary", "follow_up": "review"}.get(window, "expectation")
    return dict(job, scheduled_at=_utc(clock(event["scheduled_at"])), window=window, task=task)


def _execute(
    folder,
    now,
    run,
    args,
    env,
    *,
    retry=300,
    limit=24,
    interval=None,
    web=False,
    quota=None,
    before_collect=None,
    resuming=False,
    known_batch=False,
):
    """Write intent before spawning. A crash consumes an attempt, never an ex-ante success."""
    path = folder / "status.json"
    state = decode(read(path)) if path.exists() else {}
    stamp = timegm(now.utctimetuple())
    day = str(now.astimezone(UTC).date())
    attempts = state.get("attempts", 0) if state.get("day") == day else 0
    if (interval is None and state.get("complete")) or stamp < state.get("next", 0):
        return "waiting"
    if attempts >= limit:
        return "limited"
    count = 0
    if quota is not None:
        previous = decode(read(quota)) if quota.exists() else {}
        count = previous.get("attempts", 0) if previous.get("day") == day else 0
        if count >= limit:
            return "limited"
        write(quota, encode({"day": day, "attempts": count + 1}))
    state.update(
        status="started",
        day=day,
        attempts=attempts + 1,
        next=stamp + retry,
        last_attempt=stamp,
        complete=False,
    )
    write(path, encode(state))
    if before_collect is not None:
        # Never start Finance before the host can recover a lost acknowledgement.
        before_collect(stamp + retry)
    try:
        started = monotonic()
        result = run(args, env)
        status = result["status"]
        if not web and not resuming and status == "deferred":
            # A later page can be vetoed after the first used an attempt.
            # Refund only an explicit admission refusal before any I/O.
            if result.get("sent") is False:
                if quota is not None:
                    write(quota, encode({"day": day, "attempts": count}))
                state.update(attempts=attempts, next=stamp)
            ok = False
        elif web:
            check(status in TERMINAL | {"busy", "failed"})
            ok = status in TERMINAL
        elif resuming:
            check(
                status
                in ("published", "current", "restored", "resumed", "unchanged", "empty", "pending")
            )
            check(status != "empty" or not known_batch, "missing_batch")
            ok = status != "pending"
        else:
            check(
                status
                in (
                    "published",
                    "verified",
                    "unchanged",
                    "current",
                    "resumed",
                    "empty",
                    "restored",
                    "staged",
                    "pending",
                    "collected",
                    "complete",
                    "idle",
                )
            )
            ok = status != "pending"
        if ok:
            state.update(complete=True, last_success=stamp, next=stamp + (interval or 0))
        for key in ("rows", "available_microusd", "reserved_microusd"):
            if type(result.get(key)) is int:
                state[key] = result[key]
    except Exception:
        status = "failed"
    state["duration_s"] = int(monotonic() - started)
    state["status"] = status
    write(path, encode(state))
    return status


def _key(day, job):
    return sha256(encode([None if job["window"] == "pre_release" else str(day), job])).hexdigest()


def weekly(root, now):
    """Build a local, credential-free review queue, even if Web is off."""
    day = now.astimezone(NY).date()
    # Report the last completed Saturday-to-Friday week, also after downtime.
    end = day - timedelta(days=(day.weekday() - 5) % 7)
    parent = private_dir(root / "macro-jobs")
    path = private_dir(parent / "report") / f"{end}.json"
    if path.exists():
        return "current"
    cfg = _settings(root)
    sources, events = {}, []
    for name in schedule(root):
        if name == "web":
            continue
        try:
            rule = cfg["sources"][name]
            health = decode(read(parent / name / "health.json"))
            stale = now - clock(health["checked"]) > timedelta(
                seconds=rule["interval"] + rule["retry"]
            )
            sources[name] = dict(
                status=health["status"],
                stale=stale,
                expires_soon=date.fromisoformat(rule["until"]) <= day + timedelta(days=7),
                pending=(parent / name / "pending").exists(),
                duration_s=health.get("duration_s"),
            )
        except (ValueError, KeyError, TypeError, OSError):
            sources[name] = {"status": "unavailable"}
    for index, event in enumerate(cfg["events"]):
        try:
            confirmed = _resolve(root, event, now)
            when = clock(confirmed["scheduled_at"]).astimezone(NY).date()
            if (
                "pre_release" not in confirmed["windows"]
                or not end - timedelta(days=7) <= when < end
            ):
                continue
            key = _key(when, _request(confirmed, "pre_release"))
            receipt = parent / "web" / key / "status.json"
            state = decode(read(receipt)) if receipt.exists() else {}
            grant = confirmed.get("evidence") or {}
            authorized = (
                grant.get("enabled") is True
                and TOKEN.fullmatch(grant.get("license", ""))
                and date.fromisoformat(grant["until"]) >= when
            )
            status = state.get("status", "missed" if authorized else "unlicensed")
            events.append(dict(slot=index, key=key, status=status))
        except (ValueError, KeyError, TypeError, OSError, ImportError, RuntimeError):
            events.append(dict(slot=index, status="unconfirmed"))
    write(
        path,
        encode(dict(until_exclusive=str(end), checked=_utc(now), sources=sources, events=events)),
    )
    return "ready"


def _web(root, release, folder, events, now, run, env, session):
    choices = []
    day = now.astimezone(NY).date()
    for event in events:
        try:
            # Calendar approval covers the clock only. The right to collect from
            # this reviewed set of domains must also be current on every retry.
            grant = event["evidence"]
            check(grant["enabled"] is True and TOKEN.fullmatch(grant["license"]))
            check(day <= date.fromisoformat(grant["until"]))
            event = _resolve(root, event, now)
            for window in due(event, now, session):
                job = _request(event, window)
                key = _key(day, job)
                choices.append((WINDOWS.index(window), job["scheduled_at"], key, job))
        except (ValueError, TypeError, KeyError, OSError, ImportError, RuntimeError):
            continue
    for _, _, key, job in sorted(choices, key=lambda item: item[:3]):
        target = private_dir(folder / key)
        request = target / "job.json"
        out = target / "candidates.json"
        if not request.exists():
            write(request, encode(job))
        check(read(request) == encode(job))
        # A crash can leave a published file before the local success receipt.
        # Let the Web ledger replay its cached result and verify the output.
        result = _execute(
            target,
            now,
            run,
            [release / "bin/web", "macro-evidence", request, out, root / "secrets/web-macro.env"],
            env,
            web=True,
            limit=3,
            retry=90,
        )
        if result not in ("waiting", "limited"):
            return result
    return "waiting"


def dispatch(root, release, name, *, now, run=_invoke, session=None):
    private = root / "secrets"
    cfg = _settings(root)
    check(NAME.fullmatch(name) and now.utcoffset() is not None)
    if name == "report":
        return weekly(root, now)
    if name not in schedule(root):
        return "disabled"
    parent = private_dir(root / "macro-jobs")
    folder = private_dir(parent / name)
    env = {"PATH": "/usr/bin:/bin", "HOME": str(root)}
    with exclusive(folder / "owner.lock", create=True):
        if name == "web":
            if session is None:
                from importlib import import_module

                calendar = import_module("exchange_calendars").get_calendar("XNYS")
                session = lambda day: calendar.is_session(str(day))
            return _web(root, release, folder, cfg["events"], now, run, env, session)
        rule = cfg["sources"][name]
        check(TOKEN.fullmatch(rule["license"]))
        if now.astimezone(NY).date() > date.fromisoformat(rule["until"]):
            write(folder / "health.json", encode({"status": "expired", "checked": _utc(now)}))
            return "expired"
        for field, lo, hi in (
            ("interval", 60, 604800),
            ("retry", 60, 86400),
            ("max_daily", 1, 1440),
        ):
            check(type(rule[field]) is int and lo <= rule[field] <= hi)
        env["FINANCE_PYTHON"] = sys.executable
        env["FINANCE_BACKFILL_HEALTH"] = str(root / "run/production/backfill.json")
        config = private / f"macro-{name}.json"
        settings = private / f"feed-{name}.json"
        base = release / "finance/scripts"
        common = ["--config", config, "--series", name]
        raw = read(config)
        grant = decode(raw)["series"][name]
        check(grant["license"] == rule["license"], "license")
        mode = rule["mode"]
        if mode == "official":
            args = [base / "finance-official", *common, "--settings", settings, "--stage-only"]
        elif mode == "fred":
            args = [base / "finance-macro", *common, "collect-fred", "--settings", settings]
        else:
            raise ValueError("unsupported")
        pending = folder / "pending"
        binding = sha256(encode([name, mode, sha256(raw).hexdigest()])).hexdigest()

        def invoke(command, environment):
            # A slow calendar lookup or an fsync may span a grant change.
            current = _settings(root)["sources"].get(name)
            # JSON booleans and numbers must remain distinct (True == 1 in Python).
            check(encode(current) == encode(rule) and read(config) == raw, "license")
            return run(command, environment)

        def remember(slot, after):
            # Null means the stage was acknowledged. A timestamp means the command
            # might still be running, or its result was lost. Respect its backoff.
            write(pending, encode({"binding": binding, "slot": slot, "retry_at": after}))

        if pending.exists():
            marker = read(pending)
            known_batch = True
            if marker == b"1":  # Original stage-only receipt, before host intent tracking.
                check(mode == "official")
            else:
                recovery = decode(marker)
                check(
                    set(recovery) == {"binding", "retry_at", "slot"}
                    and recovery["binding"] == binding
                )
                after = recovery["retry_at"]
                slot = recovery["slot"]
                check(isinstance(slot, str) and re.fullmatch("daily|[0-9a-f]{64}", slot))
                if after is not None:
                    check(type(after) is int and after > 0)
                    if timegm(now.utctimetuple()) < after:
                        return "waiting"
                    prior = decode(read(folder / slot / "status.json"))
                    known_batch = prior["status"] in ("staged", "pending")
            result = _execute(
                private_dir(folder / "publish"),
                now,
                invoke,
                [base / "finance-macro", *common, "resume"],
                env,
                retry=rule["retry"],
                limit=rule["max_daily"],
                interval=0,
                resuming=True,
                known_batch=known_batch,
            )
            if result in ("published", "unchanged", "resumed", "restored", "empty", "current"):
                pending.unlink()
                sync(folder)
            if result != "waiting":
                write(folder / "health.json", encode({"status": result, "checked": _utc(now)}))
            return result
        # Release checks use an independent key so a daily run cannot suppress them.
        urgent = []
        for event in cfg["events"]:
            try:
                if event["event_id"] not in rule["events"]:
                    continue
                confirmed = _resolve(root, event, now)
                stamp = clock(confirmed.get("released_at", confirmed["scheduled_at"]))
                if timedelta(0) <= now - stamp < timedelta(hours=2):
                    urgent.append(sha256(encode([event["event_id"], _utc(stamp)])).hexdigest())
            except (TypeError, KeyError, ValueError, OSError, ImportError, RuntimeError):
                continue
        for key in [*sorted(set(urgent)), "daily"]:
            target = private_dir(folder / key)
            status = _execute(
                target,
                now,
                invoke,
                args,
                env,
                retry=rule["retry"],
                limit=rule["max_daily"],
                interval=rule["interval"] if key == "daily" else None,
                quota=folder / "quota.json",
                before_collect=partial(remember, key) if mode == "official" else None,
            )
            if status == "waiting" and key != "daily":
                continue
            if status in ("staged", "pending"):
                remember(key, None)
            elif mode == "official" and status not in ("waiting", "limited", "failed"):
                pending.unlink()
                sync(folder)
            if status != "waiting":
                receipt = target / "status.json"
                state = decode(read(receipt)) if receipt.exists() else {}
                write(
                    folder / "health.json",
                    encode(
                        {
                            "status": status,
                            "checked": _utc(now),
                            "duration_s": state.get("duration_s"),
                        }
                    ),
                )
            return status
