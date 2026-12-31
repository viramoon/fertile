"""Bounded operational evidence. Never archive stdout, log text or private payloads."""

from collections import Counter
from dataclasses import dataclass
import fcntl
import json
import os
from pathlib import Path
import re
import stat

from runtime_root import read_settings, market_data

# Independently enforced for every record, including on restore. Keep in sync
# with the pinned finance runtime by contract test, without importing its SDK.
PHASES = frozenset("feed indicator filter decision risk execution account reconciliation".split())
CODES = frozenset(
    """
paper_reference_unavailable invalid_paper_reference paper_reference_wait invalid_minute_sequence
paper_binding_required invalid_paper_binding binding_not_pinned paper_backtest_mismatch
strategy_digest_mismatch strategy_changed paper_version_missing paper_storage
paper_version_conflict paper_library_full missing_subscription_boundary
unknown published no_regular_minute feed_changed minute_gap unconfirmed_minute
collector_changed incomplete_feed invalid_minute invalid_bar invalid_price
feed_baseline_required invalid_collector_time missing_feed_permissions wrong_bar
waiting warmup fast_above fast_not_above evaluated no_target target exposure_flat
recipe_entry recipe_exit target_weight universe_exit portfolio_asset_limit
portfolio_gross_limit sleeve_asset_limit sleeve_gross_limit valuation_price missing_price
zero_volume missing_factor filter_blocked held_or_no_reentry threshold_miss outside_rank
budget_too_small missing_equity no_change permitted checked submitted verified
probe_offline closed closed_skip execution_unavailable decision_failed
checkpoint_regressed inactive_decision incomplete_fill incomplete_reduction
inconsistent_bundle_frame inconsistent_fill inconsistent_target_count inconsistent_target_time
invalid_contract invalid_increment invalid_limit invalid_plan invalid_policy invalid_quote
live_minute_required order_limit order_unconfirmed outside_regular_session
paper_account_required plan_changed position_limit price_deviation route_mismatch
session_changed signal_unavailable stale_signal superseded target_changed unapproved_target
unknown_fill unsupported_position unsupported_quantity invalid_snapshot non_realtime_quote
quote_changed stale_quote wrong_quote_source ambiguous_contract client_id_conflict
contract_mismatch empty_quote gateway_timeout gateway_unavailable disconnected
invalid_order_id missing_market_rule open_orders order_mismatch position_changed
gateway_backlog invalid_gateway_message
unknown_session unsupported_precision ready partial confirmed pending mismatch fee_missing
account_mismatch conflicting_record credentials currency_mismatch decision_mismatch
duplicate_account duplicate_key future_snapshot gateway_error gateway_offline history_limit
instrument_changed invalid_alias invalid_configuration invalid_currency invalid_data
invalid_label invalid_number invalid_opening invalid_size invalid_time missing_multiplier
opening_only permissions provider_response rate_limit read_only_required regressed_snapshot
response_limit sdk_version single_gateway source_changed unsafe_file unsafe_ledger
unsafe_root unsupported_instrument unsupported_margin unsupported_operation
storage private_file unreachable ambiguous_sequence history_backfill price_revision_pending snapshot_changed
invalid_data_root invalid_feed_file missing_instrument no_new_regular_minute paper_feed_unavailable
unsafe_feed_output unsafe_feed_path unsafe_grant wrong_collector duplicate_contract
intraday_policy_required invalid_contracts invalid_probe_interval invalid_venue missing_paper_ledger
no_checkpoint order_permission paper_follow_required unsafe_path unsafe_policy unsupported_venue
broker_error client_id_in_use duplicate_order_id invalid_client_id invalid_open_order invalid_position
order_rejected paper_endpoint_required paper_sdk_version quote_permission unknown_timezone
whole_share_rounding
stop_loss trailing_stop take_profit holding_limit cooldown exit_priority held target_cap entry_limit
opening_window volume_floor range_shock gap_shock session_drawdown session_flatten
entry_votes exit_votes session_buy_count session_buy_budget position_value_limit
inconsistent_minute invalid_paper_strategy minute_policy_required ledger_clock inconsistent_ledger strategy_not_verified
""".split()
)
SOURCES = frozenset("ibkr binance_spot binance_usdm hyperliquid hyperliquid_spot statement".split())
CAP = 32 * 1024 * 1024

HOUR = 3600000
MODES = ("normal", "observation", "debug")
OPTIONS = frozenset(
    (
        "FERTILE_LOG_REMOTE",
        "FERTILE_LOG_RETENTION_DAYS",
        "FERTILE_LOG_AGE",
        "FERTILE_LOG_RCLONE",
    )
)
RUNTIME = {
    "FERTILE_MARKET_SOURCE",
    "FERTILE_DATA_ROOT",
    "FERTILE_ENABLE_ACCOUNTS",
    "FERTILE_RUN_MODE",
    *OPTIONS,
}
SEGMENT = re.compile(r"(finance|system)-([1-9][0-9]{0,7})\.jsonl")
TRACE = re.compile(r"[a-f0-9]{32}")
DIGEST = re.compile(r"[a-f0-9]{64}")
SERVICES = frozenset(
    """
    postgres finance-api web web-notifier finance-accounts finance-options finance-collector
    finance-collector-hyperliquid finance-backtest-worker finance-projector
    finance-live-decision ib-gateway xvfb healthwatch diagnostics
""".split()
)
PROBES = frozenset(
    {
        "supervisor:process",
        "public:ready",
        "disk:free",
        "market:fresh",
        "webhook:delivery",
        "healthwatch:runtime",
        "service:ib-gateway:ib-key",
        "service:finance-strategy-sync:process",
        "accounts:fresh",
        "accounts:reconciliation",
        "options:collection",
        "diagnostics:heartbeat",
        "diagnostics:finance",
        "diagnostics:sync",
        "diagnostics:recording",
        *(f"service:{name}:{kind}" for name in SERVICES for kind in ("process", "live", "ready")),
        *(
            "paper:" + s
            for s in (
                "decision",
                "executor",
                "account",
                "pending",
                "binding",
                "storage",
                "radar",
                "lines",
                "factors",
                "scanners",
                "theta",
                "input",
            )
        ),
        *(
            "backup:" + s
            for s in (
                "age",
                "schedule",
                "remote_age",
                "remote_coverage",
                "remote_publication",
                "disaster_age",
                "remote_full",
                "remote_hourly",
            )
        ),
    }
)
STATES = frozenset(("ok", "skipped", "failed"))
COUNTERS = ("count", "total", "age_ms", "elapsed_us")
COMMON_FIELDS = frozenset(("v", "at_ms", "mode", "phase", "code", *COUNTERS))
FINANCE_FIELDS = COMMON_FIELDS | {"trace", "source"}
SYSTEM_FIELDS = COMMON_FIELDS | {"probe"}


class EvidenceError(ValueError):
    """Code must be from program text, never external data."""


def require(valid, code="invalid_record"):
    if not valid:
        raise EvidenceError(code)


def encoded(obj):
    return (json.dumps(obj, sort_keys=True, separators=(",", ":"), allow_nan=False) + "\n").encode()


def secure_dir(path, *, create=False):
    if create:
        path.mkdir(mode=0o700, exist_ok=True)
    info = path.lstat()
    require(
        path.is_absolute()
        and path.resolve(strict=True) == path
        and stat.S_ISDIR(info.st_mode)
        and info.st_uid == os.geteuid()
        and stat.S_IMODE(info.st_mode) == 0o700,
        "unsafe_directory",
    )
    return path


def secure_open(path, flags=os.O_RDONLY, *, maximum=CAP):
    fd = os.open(path, flags | os.O_NOFOLLOW | os.O_NONBLOCK, 0o600)
    try:
        info = os.fstat(fd)
        require(
            stat.S_ISREG(info.st_mode)
            and info.st_nlink == 1
            and stat.S_IMODE(info.st_mode) == 0o600
            and info.st_uid == os.geteuid()
            and 0 <= info.st_size <= maximum,
            "unsafe_file",
        )
        return os.fdopen(
            fd, "rb" if flags == os.O_RDONLY else "wb", buffering=-1 if flags == os.O_RDONLY else 0
        )
    except BaseException:
        os.close(fd)
        raise


def _unique_pairs(items):
    obj = dict(items)
    require(len(obj) == len(items))
    return obj


_DECODER = json.JSONDecoder(object_pairs_hook=_unique_pairs)


def strict_json(raw):
    return _DECODER.decode(raw.decode("utf-8"))


def bounded(value, limit=10**12):
    return type(value) is int and 0 <= value <= limit


@dataclass(frozen=True)
class Settings:
    root: Path
    data: Path
    mode: str
    remote: str
    retention: int
    accounts: bool
    age: str
    rclone: str

    @property
    def directory(self):
        return self.data / "private-diagnostics"

    @property
    def enabled(self):
        return self.mode != "normal" or bool(self.remote)


def load(root, settings=None):
    if settings is None:
        settings = read_settings(root / "config/runtime.env")
        settings.update({k: os.environ[k] for k in RUNTIME if k in os.environ})
    _, data = market_data(root, settings)
    mode = settings.get("FERTILE_RUN_MODE", "normal")
    keep = settings.get("FERTILE_LOG_RETENTION_DAYS", "45")
    accounts = settings.get("FERTILE_ENABLE_ACCOUNTS", "0")
    require(
        mode in MODES
        and re.fullmatch("[1-9][0-9]{0,2}", keep)
        and int(keep) <= 365
        and accounts in ("0", "1"),
        "configuration",
    )
    return Settings(
        root,
        data,
        mode,
        settings.get("FERTILE_LOG_REMOTE", ""),
        int(keep),
        accounts == "1",
        settings.get("FERTILE_LOG_AGE", "/usr/bin/age"),
        settings.get("FERTILE_LOG_RCLONE", "/usr/bin/rclone"),
    )


def validate(row, source, hour):
    require(isinstance(row, dict) and type(row.get("v")) is int and row["v"] == 1)
    require(bounded(row.get("at_ms"), 10**15) and row["at_ms"] // HOUR == hour)
    require(row.get("mode") in MODES)
    if row["mode"] != "debug":
        require("age_ms" not in row and "elapsed_us" not in row)
    if source == "finance":
        require(row["mode"] != "normal" and row.get("phase") in PHASES and row.get("code") in CODES)
        require(row.keys() <= FINANCE_FIELDS)
        if "trace" in row:
            require(isinstance(row["trace"], str) and TRACE.fullmatch(row["trace"]))
        if "source" in row:
            require(row["source"] in SOURCES)
    else:
        require(source == "system" and row.get("phase") == "health" and row.get("code") in STATES)
        require(row.keys() <= SYSTEM_FIELDS and row.get("probe") in PROBES)
    for key in COUNTERS:
        if key in row:
            require(bounded(row[key]))
    return row


def records(stream, source, hour):
    size = 0
    while True:
        raw = stream.readline(1025)
        if not raw:
            break
        size += len(raw)
        require(len(raw) <= 1024 and raw.endswith(b"\n") and size <= CAP)
        try:
            yield validate(strict_json(raw), source, hour)
        except (ValueError, TypeError, RecursionError, KeyError, OverflowError):
            raise EvidenceError("invalid_record") from None


def segments(directory):
    for path in sorted(directory.iterdir(), key=lambda p: p.name):
        if match := SEGMENT.fullmatch(path.name):
            yield int(match[2]), match[1], path


def record_checks(conf, checks, at_ms, elapsed_us):
    if not conf.enabled:
        return
    # Normal only stores a heartbeat, failures and archival status. Observation
    # retains the state of every known probe. Never include the detail field.
    base = secure_dir(conf.directory, create=True)
    hour = at_ms // HOUR
    data = bytearray()
    summary = Counter(v.get("state") for k, v in checks.items() if k in PROBES)
    for name, check in sorted(checks.items()):
        if name not in PROBES:
            continue
        state = check.get("state")
        if (
            conf.mode == "normal"
            and state != "failed"
            and name not in {"healthwatch:runtime", "diagnostics:sync", "diagnostics:heartbeat"}
        ):
            continue
        event = dict(v=1, at_ms=at_ms, mode=conf.mode, phase="health", probe=name, code=state)
        if name == "healthwatch:runtime":
            event.update(count=summary["failed"], total=summary["ok"] + summary["failed"])
            if conf.mode == "debug":
                event["elapsed_us"] = elapsed_us
        data.extend(encoded(validate(event, "system", hour)))
    if data:
        with secure_open(
            base / f"system-{hour}.jsonl", os.O_WRONLY | os.O_CREAT | os.O_APPEND
        ) as fd:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            require(os.fstat(fd.fileno()).st_size + len(data) <= CAP, "log_full")
            require(fd.write(data) == len(data), "short_write")


def finance_evidence(
    conf, now, *, decision_start=None, minute=False, account_start=None, reconcile=False
):
    """Find real producers in bounded tails. Never use system health events as strategy evidence."""
    times = [t for t in (decision_start, account_start) if t is not None]
    if not times:
        return None
    missing = set()
    if account_start is not None:
        missing.add("account")
        if reconcile:
            missing.add("reconciliation")
    # One bit per required stage keeps incomplete traces small across hourly files.
    stages = {"decision": 1, "execution": 2, "indicator": 4} if decision_start is not None else {}
    if stages and minute:
        stages["feed"] = 8
    required = sum(stages.values())
    traces = {}
    complete = not stages
    require(0 <= now - min(times) <= 14 * HOUR, "clock_skew")
    for hour in range(now // HOUR, min(times) // HOUR - 1, -1):
        try:
            with secure_open(secure_dir(conf.directory) / f"finance-{hour}.jsonl") as stream:
                offset = max(0, os.fstat(stream.fileno()).st_size - 512 * 1024)
                if offset:
                    # The tail may already start on a complete JSON record.
                    stream.seek(offset - 1)
                    if stream.read(1) != b"\n":
                        fragment = stream.readline(1024)
                        require(len(fragment) < 1024 and fragment.endswith(b"\n"))
                for event in records(stream, "finance", hour):
                    at = event["at_ms"]
                    if event["mode"] != conf.mode or at > now + 10000:
                        continue
                    phase = event["phase"]
                    if account_start is not None and at >= account_start:
                        if phase == "account" or (
                            phase == "reconciliation" and event["code"] == "checked"
                        ):
                            missing.discard(phase)
                    if (
                        complete
                        or not event.get("trace")
                        or decision_start is None
                        or at < decision_start
                    ):
                        continue
                    # Idle probes share the latest trace with a decision. A
                    # probe (even a successful one) cannot verify that target.
                    if phase == "execution" and event["code"] not in {
                        "checked",
                        "submitted",
                        "no_change",
                        "no_target",
                        "filter_blocked",
                    }:
                        continue
                    if phase == "risk" and event["code"] in ("closed_skip", "closed", "checked"):
                        phase = "execution"
                    if phase not in stages or (phase == "feed" and event["code"] != "published"):
                        continue
                    trace = event["trace"]
                    traces[trace] = traces.get(trace, 0) | stages[phase]
                    complete = traces[trace] == required
            if complete and not missing:
                break
        except FileNotFoundError:
            continue
    return dict(
        complete=bool(complete and not missing),
        paper_required=bool(stages),
        paper_recorded=bool(stages and complete),
        account_recorded=account_start is not None and "account" not in missing,
        reconciliation_recorded=bool(reconcile and "reconciliation" not in missing),
    )
