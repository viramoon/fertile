#!/usr/bin/env python3
"""Hard-isolated, unprivileged production Colab GPU research dispatcher and orphan reaper.

Strictly isolated from trading credentials, IBKR/ThetaData secrets, market WALs,
private-accounts, and order gateways. Operates only on research-in / research-out,
read-only dev research snapshots, a dedicated 0700 dispatcher state root, and tools/colab.
"""

import argparse
from configparser import ConfigParser, Error as ConfigError
from importlib import import_module
import json
import os
from pathlib import Path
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
        "PGPASSWORD",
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
    _require(path.is_absolute() and not path.is_symlink(), "unsafe_directory_path")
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
            not ({"password", "password2", "catalog_key"} & {k.lower() for k in sec}),
            f"forbidden_crypt_key:{name}",
        )
        folder_id = sec.get("root_folder_id", "").strip()
        _require(10 <= len(folder_id) <= 160, f"invalid_folder_id:{name}")
        _require("holdout" not in folder_id.lower(), f"holdout_forbidden:{name}")
        scope = sec.get("scope", "").strip()
        if name in ("research-dev", "research-in"):
            _require(scope == "drive.readonly", f"readonly_scope_required:{name}")
        else:
            _require(scope in ("drive", "drive.file"), f"scoped_write_required:{name}")
        folder_ids[name] = folder_id
    _require(len(set(folder_ids.values())) == 3, "duplicate_drive_folder_ids")
    return folder_ids


def load_dispatcher_config(config_path: Path, environ: dict[str, str]) -> dict[str, Any]:
    cleaned_env = validate_environment(environ)
    raw = _private_regular_file(config_path)
    cfg = json.loads(raw.decode("utf-8"))
    _require(
        isinstance(cfg, dict) and cfg.get("schema") == "production-research-dispatcher.v1",
        "invalid_dispatcher_schema",
    )
    disp_mod = import_module("fertile_finance.runtime.research.colab_dispatcher")
    disp_mod.assert_dispatcher_role_isolation(cfg, injected_env=cleaned_env)

    root = Path(cleaned_env.get("FERTILE_ROOT", cfg.get("fertile_root", "/var/lib/fertile")))
    _require(root.is_absolute() and root.resolve() == root, "invalid_fertile_root")

    state_root = _private_directory(
        Path(cfg.get("state_root", root / "data/research-dispatcher"))
    )
    status_dir = _private_directory(
        Path(cfg.get("status_dir", root / "run/research-dispatcher"))
    )
    health_file = Path(
        cfg.get("health_status_file", root / "run/production/research-health.json")
    )
    _require(health_file.is_absolute(), "invalid_health_status_file")

    local_mode = all(
        k in cfg for k in ("local_research_in", "local_research_out", "local_dev_data")
    )
    if local_mode:
        for key in ("local_research_in", "local_research_out", "local_dev_data"):
            p = Path(cfg[key])
            _require(p.is_absolute() and "holdout" not in p.as_posix().lower(), f"unsafe_{key}")
        folder_ids = {
            "research-dev": str(cfg.get("dev_folder_id", "local-dev-snapshot-root")),
            "research-in": "local-research-in-root",
            "research-out": "local-research-out-root",
        }
    else:
        rclone_path = Path(
            cfg.get("rclone_config", root / "secrets/research-dispatcher-rclone.conf")
        )
        folder_ids = validate_rclone_remotes(rclone_path)
        cfg["rclone_config"] = str(rclone_path)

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
        colab_cli = reap_mod.SubprocessColabCli(state_root / "colab-cli")
        if colab_tools.is_dir():
            bins = [str(p.parent) for p in colab_tools.glob("*/bin/colab") if p.is_file()]
            rclone_bins = [
                str(p.parent) for p in colab_tools.glob("rclone-*/rclone") if p.is_file()
            ]
            extra_path = ":".join([*bins, *rclone_bins])
            if extra_path:
                os.environ["PATH"] = f"{extra_path}:{os.environ.get('PATH', os.defpath)}"

    policy_ledger = pol_mod.PolicyGrantLedger(state_root / "policy_grants.sqlite")
    policy_grant = None
    if cfg.get("policy_grant_file"):
        p_raw = _private_regular_file(Path(cfg["policy_grant_file"]))
        policy_grant = pol_mod.PolicyGrantV1.from_dict(json.loads(p_raw.decode("utf-8")))
        policy_ledger.register_policy(policy_grant)

    manual_grants: dict[str, dict[str, Any]] = {}
    if cfg.get("manual_grants_dir"):
        g_dir = _private_directory(Path(cfg["manual_grants_dir"]))
        for item in sorted(g_dir.glob("*.json")):
            manual_grants[item.stem] = json.loads(_private_regular_file(item).decode("utf-8"))

    max_sessions = int(
        cfg.get(
            "max_concurrent_sessions",
            policy_grant.max_concurrent_sessions if policy_grant is not None else 4,
        )
    )
    cu_budget = str(
        cfg.get(
            "cu_budget_limit",
            policy_grant.max_daily_compute_units if policy_grant is not None else "30.0",
        )
    )
    session_ledger = reap_mod.ColabSessionLedger(
        state_root / "colab_sessions.sqlite",
        max_concurrent_sessions=max_sessions,
        cu_budget_limit=cu_budget,
    )
    allowed_tiers = tuple(
        cfg.get(
            "allowed_gpu_tiers",
            policy_grant.allowed_gpu_tiers
            if (policy_grant is not None and policy_grant.allowed_gpu_tiers)
            else ("T4", "L4", "A100", "H100"),
        )
    )
    reaper = reap_mod.OrphanSessionReaper(
        cli=colab_cli,
        ledger=session_ledger,
        status_json_path=status_json_path,
        low_cu_threshold=str(cfg.get("low_cu_threshold", "5.0")),
        available_tiers=allowed_tiers,
    )

    if health_signal_override is not None:
        health_signal = health_signal_override
    elif cfg.get("require_production_health", True):
        health_signal = disp_mod.JsonFileProductionHealthSignal(
            loaded["health_file"],
            max_staleness_seconds=int(cfg.get("health_max_staleness_seconds", 300)),
            max_ingest_backlog_count=int(cfg.get("max_ingest_backlog_count", 50)),
        )
    else:
        health_signal = disp_mod.StaticProductionHealthSignal(healthy=True)

    raw_wheels = cfg.get("wheel_entries", [])
    entries = tuple(
        boot_mod.LockedWheelEntry(
            package=str(w["package"]),
            version=str(w["version"]),
            filename=str(w["filename"]),
            sha256=str(w["sha256"]),
            size_bytes=int(w["size_bytes"]),
        )
        for w in raw_wheels
    )
    wheel_manifest = boot_mod.LockedWheelManifest(
        schema="colab-wheel-manifest.v1",
        python_tag=str(cfg.get("python_tag", "cp312")),
        platform_tag=str(cfg.get("platform_tag", "manylinux_2_28_x86_64")),
        entries=entries,
    )

    dispatcher = disp_mod.ParallelColabDispatcher(
        state_root=state_root,
        research_in=research_in,
        research_out=research_out,
        dev_data_transport=dev_transport,
        dev_root_folder_id=folder_ids["research-dev"],
        colab_cli=colab_cli,
        colab_account_email=str(cfg["colab_account_email"]),
        wheel_manifest=wheel_manifest,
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
    )
    return dispatcher, reaper, session_ledger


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
    loaded = load_dispatcher_config(config_path, dict(os.environ))
    dispatcher, reaper, session_ledger = build_runtime(
        loaded,
        colab_cli_override=colab_cli_override,
        health_signal_override=health_signal_override,
        simulated_host_probe=simulated_host_probe,
        pip_installer=pip_installer,
    )
    try:
        now = int(time.time()) if now_ts is None else now_ts
        reap_report = reaper.reap_once(
            now_ts=now,
            assume_controller_crashed=assume_controller_crashed,
            research_out_transport=dispatcher.research_out,
        )
        outcomes = dispatcher.poll_research_in_queue(now_ts=now)
        return {
            "dispatched_plans": len(outcomes),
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
    config_path = args.config.resolve()
    if args.action in ("preflight", "check"):
        load_dispatcher_config(config_path, dict(os.environ))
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
        print(json.dumps({"dispatched": summary["dispatched_plans"], "reaped": summary["reaped_orphans"]}))
        return 0
    return serve_loop(config_path)


if __name__ == "__main__":
    try:
        raise SystemExit(main())
    except DispatcherIsolationError as exc:
        sys.exit(f"research-dispatcher refused: {exc}")
    except Exception:
        sys.exit("research-dispatcher unavailable")
