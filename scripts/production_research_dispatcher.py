#!/usr/bin/env python3
"""Hard-isolated, unprivileged production Colab GPU research dispatcher and orphan reaper.

Strictly isolated from trading credentials, IBKR/ThetaData secrets, market WALs,
private-accounts, and order gateways. Operates only on research-in / research-out,
read-only dev research snapshots, a dedicated 0700 dispatcher state root, and tools/colab.
"""

import argparse
from collections import Counter
from configparser import ConfigParser, Error as ConfigError
from decimal import Decimal
from importlib import import_module
from hashlib import sha256
from inspect import signature
import json
import os
from pathlib import Path
import re
import signal
import stat
import sys
import threading
import time
from typing import Any

HERE = Path(__file__).resolve()
sys.path.insert(0, str(HERE.parent))
if __name__ == "__main__":
    base = HERE.parents[1] if (HERE.parents[1] / ".git").exists() else HERE.parents[2]
    if (base / "finance/python").is_dir():
        sys.path.insert(0, str(base / "finance/python"))

FORBIDDEN_ENV_PREFIXES: tuple[str, ...] = (
    "RCLONE_",
    "PG",
    "IB_",
    "IBKR_",
    "THETADATA_",
    "FINANCE_ACCOUNTS_",
    "FINANCE_MARKET_RADAR_",
    "WEB_ADMIN_",
    "WEB_SMTP_",
    "WEB_OPENAI_",
)
FORBIDDEN_ENV_EXACT: frozenset[str] = frozenset(
    {
        "DATABASE_URL",
        "FERTILE_DATA_ROOT",
        "FERTILE_POSTGRES_PORT",
        "FINANCE_COLLECTOR_CONFIG",
        "FINANCE_RESEARCH_VIEWS_ROOT",
        "WEB_CREDENTIAL_DIR",
        "FINANCE_EXECUTION_PYTHON",
        "ALERT_WEBHOOK_URL",
    }
)
FORBIDDEN_PATH_TOKENS: tuple[str, ...] = (
    "private-accounts",
    "private-strategies",
    "private-subaccounts",
    "market-wal",
    "finance-state/decisions",
    "ibgateway",
    "ibkr.env",
    "ibkr-paper.env",
    "thetadata",
    "history.conf",
    "history-drive",
    "history-backup",
    "holdout",
    ":4001",
    ":4002",
    ":4003",
    ":4004",
)


class DispatcherIsolationError(PermissionError):
    """Raised when environment, mounts, or configuration violate dispatcher role isolation."""


def _require(condition: object, code: str) -> None:
    if not condition:
        raise DispatcherIsolationError(code)


def _private_regular_file(path: Path, *, max_bytes: int = 131_072) -> bytes:
    _require(path.is_absolute() and not path.is_symlink() and path.resolve() == path, "unsafe_path")
    fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    with os.fdopen(fd, "rb") as stream:
        info = os.fstat(fd)
        _require(
            stat.S_ISREG(info.st_mode)
            and stat.S_IMODE(info.st_mode) == 0o600
            and info.st_uid == os.getuid()
            and info.st_nlink == 1
            and 0 < info.st_size <= max_bytes,
            "unsafe_file_permissions",
        )
        data = stream.read(max_bytes + 1)
    _require(len(data) == info.st_size, "concurrent_file_change")
    return data


def _private_directory(path: Path) -> Path:
    _require(path.is_absolute() and path.resolve() == path, "unsafe_directory_path")
    path.mkdir(parents=True, mode=0o700, exist_ok=True)
    resolved = path.resolve(strict=True)
    _require(resolved == path, "unsafe_directory_symlink")
    info = resolved.lstat()
    _require(
        stat.S_ISDIR(info.st_mode)
        and stat.S_IMODE(info.st_mode) == 0o700
        and info.st_uid == os.getuid(),
        "unsafe_directory_permissions",
    )
    lowered = resolved.as_posix().lower()
    for token in FORBIDDEN_PATH_TOKENS:
        _require(token not in lowered, f"forbidden_directory_scope:{token}")
    return resolved


def require_dispatcher_sandbox(root: Path) -> None:
    """Refuse to start a real CLI without the systemd read-only private installation mount."""
    mounts = Path("/proc/self/mountinfo").read_text().splitlines()
    for line in mounts:
        metadata, _, filesystem = line.partition(" - ")
        fields = metadata.split()
        target = re.sub(r"\\([0-7]{3})", lambda m: chr(int(m[1], 8)), fields[4])
        if target == str(root) and filesystem.startswith("tmpfs ") and "ro" in fields[5].split(","):
            return
    raise DispatcherIsolationError("isolated_systemd_unit_required")


class ProductionHealth:
    """Treat malformed, incomplete or stale health as unsafe; reaping stays enabled."""

    def __init__(self, path: Path, cfg: dict[str, Any], *, offline: bool):
        self.path = path
        self.max_age = cfg.get("health_max_staleness_seconds", 300)
        self.max_pending = cfg.get("max_ingest_backlog_count", 50)
        self.offline = offline
        _require(type(self.max_age) is int and 0 < self.max_age <= 300, "invalid_health_max_age")
        _require(
            type(self.max_pending) is int and 0 <= self.max_pending <= 50, "invalid_backlog_limit"
        )

    def check_health(self, *, now_ts: int) -> Any:
        disp = import_module("fertile_finance.runtime.research.colab_dispatcher")
        now = now_ts if self.offline else int(time.time())
        try:
            raw = disp.decode_strict_json(_private_regular_file(self.path, max_bytes=65536))
            observed = raw.get("observed_at")
            backlog = raw.get("ingest_backlog_count")
            _require(
                type(observed) is int
                and 0 <= now - observed <= self.max_age
                and type(backlog) is int
                and backlog >= 0
                and all(
                    type(raw.get(key)) is bool
                    for key in ("healthy", "ingest_backlog_tripped", "trading_health_alert")
                ),
                "invalid_production_health",
            )
        except (OSError, ValueError):
            return disp.ProductionHealthSnapshot(
                healthy=False,
                trading_health_alert=True,
                observed_at=now,
                reason="invalid_production_health",
            )
        tripped = raw["ingest_backlog_tripped"] or backlog > self.max_pending
        trading = raw["trading_health_alert"]
        return disp.ProductionHealthSnapshot(
            healthy=raw["healthy"] and not (tripped or trading),
            ingest_backlog_tripped=tripped,
            trading_health_alert=trading,
            observed_at=observed,
            reason="ingest_backlog_high"
            if tripped
            else "trading_alert"
            if trading
            else "ok"
            if raw["healthy"]
            else "production_unhealthy",
        )


def validate_environment(environ: dict[str, str]) -> dict[str, str]:
    """Assert zero trading, broker, database, or secret variables exist in dispatcher env."""
    cleaned: dict[str, str] = {}
    for key, val in environ.items():
        upper_key = key.upper()
        if upper_key in FORBIDDEN_ENV_EXACT or upper_key.startswith(FORBIDDEN_ENV_PREFIXES):
            raise DispatcherIsolationError(f"forbidden_env_var:{key}")
        low_val = val.lower()
        for token in FORBIDDEN_PATH_TOKENS:
            if token in low_val:
                raise DispatcherIsolationError(f"forbidden_env_target:{key}")
        cleaned[key] = val
    return cleaned


def validate_rclone_remotes(config_path: Path) -> dict[str, str]:
    """Verify rclone config carries only plain Drive remotes (read-only dev/in, scoped out)."""
    raw = _private_regular_file(config_path).decode("utf-8")
    parser = ConfigParser(interpolation=None, empty_lines_in_values=False)
    try:
        parser.read_string(raw)
    except ConfigError as exc:
        raise DispatcherIsolationError("invalid_rclone_config") from exc
    _require(not parser.defaults(), "invalid_rclone_defaults")
    sections = set(parser.sections())
    expected = {"research-dev", "research-in", "research-out"}
    _require(sections == expected, "unexpected_rclone_remotes")
    folder_ids: dict[str, str] = {}
    for name in sorted(expected):
        sec = dict(parser[name])
        _require(sec.get("type", "").strip().lower() == "drive", f"non_drive_remote:{name}")
        _require(
            sec.keys()
            <= {
                "type",
                "root_folder_id",
                "scope",
                "token",
                "client_id",
                "client_secret",
                "team_drive",
            }
            and bool(sec.get("token")),
            f"unsupported_rclone_config:{name}",
        )
        folder_id = sec.get("root_folder_id", "").strip()
        _require(re.fullmatch(r"[a-zA-Z0-9_-]{10,160}", folder_id), f"invalid_folder_id:{name}")
        _require("holdout" not in folder_id.lower(), f"holdout_forbidden:{name}")
        scope = sec.get("scope", "").strip()
        if name in ("research-dev", "research-in"):
            _require(scope == "drive.readonly", f"readonly_scope_required:{name}")
        else:
            _require(scope in ("drive", "drive.file"), f"scoped_write_required:{name}")
        folder_ids[name] = folder_id
    _require(len(set(folder_ids.values())) == 3, "duplicate_drive_folder_ids")
    return folder_ids


def load_dispatcher_config(
    config_path: Path, environ: dict[str, str], *, offline: bool = False
) -> dict[str, Any]:
    cleaned_env = validate_environment(environ)
    root = Path(cleaned_env.get("FERTILE_ROOT", "/var/lib/fertile"))
    _require(root.is_absolute() and root.resolve() == root, "invalid_fertile_root")
    secrets = root / "secrets"
    _require(config_path == secrets / "research-dispatcher.json", "invalid_dispatcher_config_path")
    v4 = import_module("fertile_finance.core.study_v4")
    cfg = v4.decode_strict_json(_private_regular_file(config_path), max_bytes=131072)
    _require(
        isinstance(cfg, dict) and cfg.get("schema") == "production-research-dispatcher.v1",
        "invalid_dispatcher_schema",
    )
    disp_mod = import_module("fertile_finance.runtime.research.colab_dispatcher")
    disp_mod.assert_dispatcher_role_isolation(cfg, injected_env=cleaned_env)

    # The systemd namespace exposes only the dispatcher paths below. Do not let a
    # private profile redirect even a preflight read or mkdir to another service.
    roots = {
        "fertile_root": root,
        "state_root": root / "data/research-dispatcher",
        "status_dir": root / "run/research-dispatcher",
        "health_status_file": root / "run/production/research-health.json",
        "rclone_config": secrets / "research-dispatcher-rclone.conf",
        "manual_grants_dir": secrets / "research-dispatcher-grants",
        "policy_grant_file": secrets / "research-dispatcher-policy.json",
    }
    _require(
        cfg.keys()
        <= roots.keys()
        | {
            "schema",
            "require_production_health",
            "console_revision",
            "console_remotes_sha256",
            "colab_account_email",
            "local_research_in",
            "local_research_out",
            "local_dev_data",
            "dev_folder_id",
            "allowed_gpu_tiers",
            "max_concurrent_sessions",
            "cu_budget_limit",
            "low_cu_threshold",
            "health_max_staleness_seconds",
            "max_ingest_backlog_count",
            "wheel_manifest_id",
            "wheel_entries",
            "dispatcher_id",
            "lease_ttl_seconds",
            "required_packages",
            "poll_interval_seconds",
        },
        "unknown_dispatcher_setting",
    )
    for key, path in roots.items():
        if key in cfg and not (offline and key == "policy_grant_file"):
            _require(cfg[key] == str(path), f"invalid_dispatcher_path:{key}")

    _require(cfg.get("require_production_health", True) is True, "production_health_required")
    _require(
        isinstance(cfg.get("colab_account_email"), str) and "@" in cfg["colab_account_email"],
        "missing_colab_account",
    )
    local_keys = {"local_research_in", "local_research_out", "local_dev_data"}
    local_mode = bool(local_keys & cfg.keys())
    if local_mode:
        _require(offline and local_keys <= cfg.keys(), "offline_only_transport")
        local_paths = [Path(cfg[key]) for key in sorted(local_keys)]
        for path in local_paths:
            _require(
                path.is_absolute()
                and path.resolve() == path
                and all(token not in str(path).lower() for token in FORBIDDEN_PATH_TOKENS)
                and sum(path.is_relative_to(other) for other in local_paths) == 1,
                "unsafe_local_transport",
            )
        folder_ids = {
            "research-dev": str(cfg.get("dev_folder_id", "local-dev-snapshot-root")),
            "research-in": "local-research-in-root",
            "research-out": "local-research-out-root",
        }
    else:
        folder_ids = validate_rclone_remotes(roots["rclone_config"])
        cfg["rclone_config"] = str(roots["rclone_config"])
        if "console_revision" in cfg:
            _require(
                re.fullmatch("[a-f0-9]{32}", cfg["console_revision"])
                and sha256(_private_regular_file(roots["rclone_config"])).hexdigest()
                == cfg.get("console_remotes_sha256"),
                "console_profile_incomplete",
            )

    state_root = _private_directory(roots["state_root"])
    status_dir = _private_directory(roots["status_dir"])
    health_file = roots["health_status_file"]

    return {
        "cfg": cfg,
        "env": cleaned_env,
        "root": root,
        "state_root": state_root,
        "status_dir": status_dir,
        "status_json_path": status_dir / "dispatcher-status.json",
        "health_file": health_file,
        "folder_ids": folder_ids,
        "local_mode": local_mode,
    }


def projection_options(dispatcher_type, root: Path) -> dict[str, Path]:
    """Older releases have no sanitized view writer. Never give the writer the research root."""
    try:
        if "projection_root" not in signature(dispatcher_type).parameters:
            return {}
        views = import_module("fertile_finance.runtime.research.plan_views")
        if callable(getattr(views, "publish_held_plan", None)) and callable(
            getattr(views, "publish_dispatcher_capacity", None)
        ):
            return {"projection_root": _private_directory(root / "run/research-dispatcher/views")}
    except Exception:
        print("research-dispatcher views unavailable", file=sys.stderr, flush=True)
    return {}


def publish_view(dispatcher, root, now, *, capacity=None, held=None, revision=None):
    """Use the current reaper or admission receipt. Never retry a computation on a view error."""
    target = root / "run/research-dispatcher/views"
    if getattr(dispatcher, "projection_root", None) != target:
        return
    try:
        views = import_module("fertile_finance.runtime.research.plan_views")
        allowed = accepting(root, revision)
        if capacity is not None:
            views.publish_dispatcher_capacity(
                _private_directory(target), capacity, accepting=allowed, now_ts=now
            )
        elif allowed and held is not None:
            plan, outcome = held
            views.publish_held_plan(
                _private_directory(target), plan, reason=outcome.status, now_ts=now
            )
    except Exception:
        # The upstream exception may contain paths, request text or a provider response.
        print("research-dispatcher view unavailable", file=sys.stderr, flush=True)


def build_runtime(
    loaded: dict[str, Any],
    *,
    colab_cli_override: Any = None,
    health_signal_override: Any = None,
    simulated_host_probe: Any = None,
    pip_installer: Any = None,
) -> tuple[Any, Any, Any]:
    snap_mod = import_module("fertile_finance.data_layer.research_drive_snapshot")
    boot_mod = import_module("fertile_finance.runtime.research.colab_bootstrap")
    disp_mod = import_module("fertile_finance.runtime.research.colab_dispatcher")
    reap_mod = import_module("fertile_finance.runtime.research.colab_reaper")
    pol_mod = import_module("fertile_finance.runtime.research.policy_grant")

    cfg = loaded["cfg"]
    state_root: Path = loaded["state_root"]
    status_json_path: Path = loaded["status_json_path"]
    folder_ids: dict[str, str] = loaded["folder_ids"]

    if loaded["local_mode"]:
        research_in = snap_mod.LocalDirectoryTransport(Path(cfg["local_research_in"]))
        research_out = snap_mod.LocalDirectoryTransport(Path(cfg["local_research_out"]))
        dev_transport = snap_mod.LocalDirectoryTransport(Path(cfg["local_dev_data"]))
    else:
        rclone_cfg = Path(cfg["rclone_config"])
        research_in = snap_mod.RcloneScopedDriveTransport(
            "research-in", folder_ids["research-in"], rclone_config=rclone_cfg
        )
        research_out = snap_mod.RcloneScopedDriveTransport(
            "research-out", folder_ids["research-out"], rclone_config=rclone_cfg
        )
        dev_transport = snap_mod.RcloneScopedDriveTransport(
            "research-dev", folder_ids["research-dev"], rclone_config=rclone_cfg
        )

    colab_tools = loaded["root"] / "tools/colab"
    if colab_cli_override is not None:
        colab_cli = colab_cli_override
    else:
        require_dispatcher_sandbox(loaded["root"])
        bins = []
        for pattern in ("cli-*/bin/colab", "rclone-*/rclone"):
            candidates = sorted(colab_tools.glob(pattern))
            _require(len(candidates) == 1, "missing_or_ambiguous_dispatcher_tools")
            tool = candidates[0]
            _require(
                tool.is_file() and tool.resolve() == tool and os.access(tool, os.X_OK),
                "invalid_dispatcher_tool",
            )
            bins.append(str(tool.parent))
        os.environ["PATH"] = os.pathsep.join([*bins, os.defpath])
        os.environ["HOME"] = str(state_root)
        colab_cli = reap_mod.SubprocessColabCli(state_root / "colab-cli")

    policy_grant = None
    if cfg.get("policy_grant_file"):
        p_raw = _private_regular_file(Path(cfg["policy_grant_file"]))
        policy_grant = pol_mod.PolicyGrantV1.from_dict(json.loads(p_raw.decode("utf-8")))
        _require(
            policy_grant.input_root_folder_id == folder_ids["research-in"]
            and policy_grant.output_root_folder_id == folder_ids["research-out"],
            "policy_destination_mismatch",
        )

    manual_grants: dict[str, dict[str, Any]] = {}
    if cfg.get("manual_grants_dir"):
        g_dir = _private_directory(Path(cfg["manual_grants_dir"]))
        for item in sorted(g_dir.glob("*.json")):
            manual_grants[item.stem] = json.loads(_private_regular_file(item).decode("utf-8"))

    max_sessions = cfg.get(
        "max_concurrent_sessions", policy_grant.max_concurrent_sessions if policy_grant else 4
    )
    cu_budget = cfg.get(
        "cu_budget_limit", policy_grant.max_daily_compute_units if policy_grant else "30.0"
    )
    _require(isinstance(cu_budget, str), "exact_cu_budget_required")
    policy_tiers = policy_grant.allowed_gpu_tiers if policy_grant else reap_mod.GPU_TIERS
    allowed_tiers = tuple(cfg.get("allowed_gpu_tiers", policy_tiers))
    _require(set(allowed_tiers).issubset(policy_tiers), "policy_gpu_tier_exceeded")
    if policy_grant:
        _require(
            max_sessions <= policy_grant.max_concurrent_sessions
            and Decimal(cu_budget) <= policy_grant.max_daily_cu_decimal,
            "policy_resource_limits_exceeded",
        )
    policy_ledger = pol_mod.PolicyGrantLedger(state_root / "policy_grants.sqlite")
    if policy_grant:
        policy_ledger.register_policy(policy_grant)
    session_ledger = reap_mod.ColabSessionLedger(
        state_root / "colab_sessions.sqlite",
        max_concurrent_sessions=max_sessions,
        cu_budget_limit=cu_budget,
    )
    recovery_cli = colab_cli
    if colab_cli_override is None:
        from research_routing import OwnedSessions

        recovery_cli = OwnedSessions(colab_cli, session_ledger, reap_mod.ACTIVE_SESSION_STATES)
    reaper = reap_mod.OrphanSessionReaper(
        cli=recovery_cli,
        ledger=session_ledger,
        status_json_path=status_json_path,
        low_cu_threshold=str(cfg.get("low_cu_threshold", "5.0")),
        available_tiers=allowed_tiers,
    )

    health_signal = health_signal_override or ProductionHealth(
        loaded["health_file"], cfg, offline=colab_cli_override is not None
    )

    wheel_manifest = boot_mod.LockedWheelManifest.from_dict(
        {
            "schema": "colab-wheel-manifest.v1",
            "manifest_id": cfg.get("wheel_manifest_id", "production-colab"),
            "entries": cfg.get("wheel_entries", []),
        }
    )

    options = dict(
        state_root=state_root,
        research_in=research_in,
        research_out=research_out,
        dev_data_transport=dev_transport,
        dev_root_folder_id=folder_ids["research-dev"],
        colab_cli=colab_cli,
        colab_account_email=str(cfg["colab_account_email"]),
        wheel_manifest=wheel_manifest,
        wheel_cache_transport=dev_transport,
        wheel_root_folder_id=folder_ids["research-dev"],
        vram_scheduler=disp_mod.VramScheduler(allowed_gpu_tiers=allowed_tiers),
        session_ledger=session_ledger,
        policy_grant=policy_grant,
        policy_ledger=policy_ledger,
        manual_grants_by_request=manual_grants,
        health_signal=health_signal,
        reaper=reaper,
        dispatcher_id=str(cfg.get("dispatcher_id", "prod-colab-dispatcher")),
        lease_ttl_seconds=int(cfg.get("lease_ttl_seconds", 180)),
        required_packages=tuple(cfg.get("required_packages", ("numpy",))),
        simulated_host_probe=simulated_host_probe,
        pip_installer=pip_installer,
        dispatcher_config=cfg,
        injected_env=loaded["env"],
        **(
            projection_options(disp_mod.ParallelColabDispatcher, loaded["root"])
            if colab_cli_override is None and not loaded["local_mode"]
            else {}
        ),
    )
    dispatcher = disp_mod.ParallelColabDispatcher(**options)
    if colab_cli_override is None and not loaded["local_mode"]:
        # Create a fresh scoped arbitrator per approved program. The Finance
        # constructor owns scope selection, proof isolation and policy checks.
        def read_approval(key):
            path = loaded["root"] / "secrets/research-dispatcher-grants" / (key + ".program")
            try:
                raw = _private_regular_file(path, max_bytes=65536)
            except FileNotFoundError:
                return None
            return import_module("fertile_finance.core.study_v4").decode_strict_json(raw)

        dispatcher.folders = folder_ids
        dispatcher.read_approval = read_approval
        dispatcher.bind_approved = lambda program, cli: disp_mod.ParallelColabDispatcher(
            **{**options, "program": program, "colab_cli": cli}
        )
    return dispatcher, reaper, session_ledger


def accepting(root, revision=None):
    state = root / "data/research-dispatcher"
    if os.path.lexists(state / "paused"):
        return False
    if revision is None:
        return True
    try:
        return _private_regular_file(state / "console-enabled", max_bytes=32).decode() == revision
    except (OSError, ValueError):
        return False


PLAN_BLOCKS = {
    "program_required": ("program_required", "program_mismatch", "program_withdrawn"),
    "grant_required": ("approval_required", "not_enabled", "revoked", "cancelled", "expired"),
    "license_required": ("hosted_license_required", "hosted_input_required"),
    "health_or_budget": ("paused_production_health_guard", "budget_exhausted"),
    "reconcile": ("started", "leased", "release_unconfirmed"),
    "paused": ("paused",),
    "verification_failed": (),
}


def acknowledge(loaded, allowed, outcomes=()):
    from host_config import write

    # Only fixed categories may leave the isolated dispatcher. Unknown status
    # strings can contain provider diagnostics and private plan identifiers.
    counts = Counter()
    verified = 0
    for outcome in outcomes:
        if outcome.status == "computation_verified":
            verified += 1
        elif outcome.status not in ("released", "settled"):
            reason = next(
                (key for key, states in PLAN_BLOCKS.items() if outcome.status in states),
                "verification_failed",
            )
            counts[reason] += 1
    receipt = loaded["status_json_path"]
    current = json.loads(_private_regular_file(receipt))
    write(
        receipt.parent / "console-status.json",
        json.dumps(
            dict(
                revision=loaded["cfg"]["console_revision"],
                accepting=allowed,
                verified=verified,
                blocked=counts,
                at=current["last_orphan_reap_at"],
            )
        ).encode(),
    )


def _poll_plans(
    dispatcher: Any, *, root: Path, now_ts: int | None, offline: bool
) -> tuple[list[Any], int]:
    """Admission is separate from offline simulation and from session recovery."""
    from research_managed import route

    v4 = import_module("fertile_finance.core.study_v4")
    grants = import_module("fertile_finance.runtime.research.policy_grant")
    profile = getattr(dispatcher, "console_profile", None)
    revision = profile["cfg"].get("console_revision") if profile and not offline else None
    if not offline and not accepting(root, revision):
        if revision:
            acknowledge(profile, False)
        return [], 0
    outcomes = []
    skipped = 0
    for name in sorted(dispatcher.research_in.list_files("plans")):
        if not offline and not accepting(root, revision):
            break
        if not name.endswith(".json"):
            continue
        try:
            raw = dispatcher.research_in.get_bytes(name, max_bytes=65536)
            payload = v4.decode_strict_json(raw)
            grants.ensure_no_self_authorization(payload)
            plan = v4.StudyRequestV4.from_dict(payload)
            now = int(time.time()) if now_ts is None else now_ts
            if plan.execution_venue != "hosted_colab" or plan.expires_at <= now:
                skipped += 1
                continue
            if offline:
                outcomes.append(dispatcher.dispatch_plan(plan, now_ts=now))
            else:
                outcome = route(dispatcher, root, plan, now, revision=revision)
                outcomes.append(outcome)
                # Host admission can stop before Finance's dispatch_plan is reached.
                if getattr(outcome, "route", None) == "blocked":
                    publish_view(dispatcher, root, now, held=(plan, outcome), revision=revision)
        except (ValueError, grants.PolicyGrantError):
            # Never log a private path, identifier, or the plan body.
            skipped += 1
    if revision:
        acknowledge(profile, accepting(root, revision), outcomes)
    return outcomes, skipped


def _dispatch_scope(outcomes, *, offline: bool) -> str:
    """Summarize verified programs only, without publishing arbitrary plan text."""
    if offline:
        return "validation_only"
    purposes = {
        outcome.result_manifest.purpose for outcome in outcomes if outcome.route != "blocked"
    }
    if not purposes:
        return "recovery_only"
    known = {
        "column_sum": "managed_column",
        "neural_training": "managed_neural",
        "matrix_compute": "managed_matrix",
    }
    if not purposes <= known.keys():
        return "managed_unknown"
    if len(purposes) == 1:
        return known[next(iter(purposes))]
    return "managed_mixed"


def run_once(
    config_path: Path,
    *,
    assume_controller_crashed: bool = False,
    colab_cli_override: Any = None,
    health_signal_override: Any = None,
    simulated_host_probe: Any = None,
    pip_installer: Any = None,
    now_ts: int | None = None,
) -> dict[str, Any]:
    loaded = load_dispatcher_config(
        config_path, dict(os.environ), offline=colab_cli_override is not None
    )
    dispatcher, reaper, session_ledger = build_runtime(
        loaded,
        colab_cli_override=colab_cli_override,
        health_signal_override=health_signal_override,
        simulated_host_probe=simulated_host_probe,
        pip_installer=pip_installer,
    )
    try:
        now = int(time.time()) if now_ts is None else now_ts
        reaper.cli.verify_version_and_account(dispatcher.account_digest)
        reap_report = reaper.reap_once(
            now_ts=now,
            assume_controller_crashed=assume_controller_crashed,
            research_out_transport=dispatcher.research_out,
        )
        offline = colab_cli_override is not None and loaded["local_mode"]
        dispatcher.console_profile = loaded
        if not offline:
            publish_view(
                dispatcher,
                loaded["root"],
                now,
                capacity=getattr(reap_report, "dispatcher_status", None),
                revision=loaded["cfg"].get("console_revision"),
            )
        outcomes, skipped = _poll_plans(
            dispatcher, root=loaded["root"], now_ts=now_ts, offline=offline
        )
        held = [] if offline else [o for o in outcomes if o.route == "blocked"]
        dispatched = len(outcomes) - len(held)
        return {
            "dispatched_plans": dispatched,
            "held_plans": len(held),
            "held_reasons": dict(Counter(o.status for o in held)),
            "scope": _dispatch_scope(outcomes, offline=offline),
            "skipped_plans": skipped,
            "outcomes": [
                {
                    "colab_sessions_allocated": o.colab_sessions_allocated,
                    "completed_shards": o.completed_shards,
                    "plan_digest": o.plan_digest,
                    "route": o.route,
                    "status": o.status,
                    "total_shards": o.total_shards,
                }
                for o in outcomes
            ],
            "reaped_orphans": reap_report.cumulative_reaped_orphans,
            "reaped_sessions": list(reap_report.reaped_sessions),
            "status_file": str(loaded["status_json_path"]),
        }
    finally:
        if dispatcher.policy_ledger is not None:
            dispatcher.policy_ledger.close()
        session_ledger.close()


def serve_loop(config_path: Path) -> int:
    loaded = load_dispatcher_config(config_path, dict(os.environ))
    poll_seconds = max(5, min(900, int(loaded["cfg"].get("poll_interval_seconds", 30))))
    stop_event = threading.Event()
    for sig in (signal.SIGTERM, signal.SIGINT):
        signal.signal(sig, lambda *_: stop_event.set())

    first_pass = True
    while not stop_event.is_set():
        try:
            run_once(config_path, assume_controller_crashed=first_pass)
            first_pass = False
        except DispatcherIsolationError:
            print("research-dispatcher isolation check refused startup", flush=True)
            return 2
        except Exception:
            print("research-dispatcher pass deferred; retrying", flush=True)
        stop_event.wait(poll_seconds)
    return 0


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="production_research_dispatcher.py")
    sub = parser.add_subparsers(dest="action", required=True)
    for name in ("preflight", "check", "reap", "once", "run"):
        cmd = sub.add_parser(name)
        cmd.add_argument("--config", type=Path, required=True)
    return parser


def main(argv: list[str] | None = None) -> int:
    os.umask(0o077)
    _require(os.geteuid() != 0, "unprivileged_user_required")
    args = _parser().parse_args(argv)
    config_path = args.config
    if args.action in ("preflight", "check"):
        loaded = load_dispatcher_config(config_path, dict(os.environ))
        cfg = loaded["cfg"]
        if "console_revision" in cfg:
            _require(
                Decimal(cfg["cu_budget_limit"]) > Decimal(cfg["low_cu_threshold"]) >= 0,
                "invalid_budget",
            )
            if cfg.get("policy_grant_file"):
                grants = import_module("fertile_finance.runtime.research.policy_grant")
                raw = _private_regular_file(Path(cfg["policy_grant_file"]))
                policy = grants.PolicyGrantV1.from_dict(json.loads(raw))
                _require(
                    not policy.revoked
                    and policy.issued_at <= time.time() < policy.expires_at
                    and "research.v4" in policy.allowed_schemas
                    and policy.input_root_folder_id == loaded["folder_ids"]["research-in"]
                    and policy.output_root_folder_id == loaded["folder_ids"]["research-out"]
                    and policy.max_concurrent_sessions >= cfg["max_concurrent_sessions"]
                    and policy.max_daily_cu_decimal >= Decimal(cfg["cu_budget_limit"]),
                    "invalid_policy",
                )
        return 0
    try:
        current_nice = os.nice(0)
        if current_nice < 10:
            os.nice(10 - current_nice)
    except OSError:
        pass
    if args.action == "reap":
        loaded = load_dispatcher_config(config_path, dict(os.environ))
        dispatcher, reaper, session_ledger = build_runtime(loaded)
        try:
            reaper.cli.verify_version_and_account(dispatcher.account_digest)
            reaper.reap_once(
                assume_controller_crashed=True,
                research_out_transport=dispatcher.research_out,
            )
        finally:
            if dispatcher.policy_ledger is not None:
                dispatcher.policy_ledger.close()
            session_ledger.close()
        return 0
    if args.action == "once":
        summary = run_once(config_path)
        print(
            json.dumps(
                {
                    "dispatched": summary["dispatched_plans"],
                    "reaped": summary["reaped_orphans"],
                    "scope": summary["scope"],
                    "held_reasons": summary["held_reasons"],
                }
            )
        )
        return 0
    return serve_loop(config_path)


if __name__ == "__main__":
    try:
        raise SystemExit(main())
    except DispatcherIsolationError as exc:
        sys.exit(f"research-dispatcher refused: {exc}")
    except Exception:
        sys.exit("research-dispatcher unavailable")
