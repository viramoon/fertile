"""Run the active manifest's core services inside their systemd units."""

from concurrent.futures import ThreadPoolExecutor
import argparse
import json
import os
from pathlib import Path
import subprocess
import sys

from handoff_start import require_start
import supervision as ctl
from systemd_units import (
    SYSTEMD_ROWS,
    TARGET,
    UNIT_DIR,
    host_rows,
    installed_observation,
    service_unit,
    unit_state,
    validate_configured_roots,
)


STATES = {
    "active": "RUNNING",
    "activating": "STARTING",
    "deactivating": "STOPPING",
    "reloading": "RUNNING",
    "inactive": "STOPPED",
    "failed": "FATAL",
}


def plan_for_release(*, dispatcher_only=False):
    release = ctl.SCRIPTS.parents[1]
    if release.parent != ctl.ROOT / "releases":
        raise ValueError("systemd launcher must be in a built release under FERTILE_ROOT/releases")
    if dispatcher_only:
        # The private mount namespace deliberately has no account configuration,
        # market data or Web credentials. Do not construct plans for those readers.
        return ctl.build_plan(
            release=release, names=("finance-research-dispatcher",), use_pins=False
        )
    available = {row["name"] for row in host_rows(release)}
    # An installed worker may still be publishing after exec even if its
    # launcher is later lost. Keep it in status and check the real unit.
    sync = "finance-strategy-sync"
    if sync in SYSTEMD_ROWS and (UNIT_DIR / service_unit(sync)).is_file():
        available.add(sync)
    if sync not in available:
        settings = ctl.runtime_settings()
        mode = ctl.strategy_mode(settings)
        if mode in ("pull", "publish") and sync not in SYSTEMD_ROWS:
            raise ValueError("strategy sync service is missing from this release")
        if sync in SYSTEMD_ROWS:
            # A missing optional launcher must not silently hide a configured
            # worker, or prevent unrelated units from starting.
            if mode in ("pull", "publish") or (
                mode == "auto_pull"
                and ctl.strategy_skip(mode, ctl.market_data(settings)[1]) != "disabled"
            ):
                available.add(sync)
    names = tuple(name for name in SYSTEMD_ROWS if name in available)
    plan = ctl.build_plan(release=release, names=names, use_pins=True)
    if (
        plan["services"].get("finance-api", {}).get("option_generation")
        and "finance-options" not in names
    ):
        raise ValueError("option history service is missing from this release")
    if (
        plan["services"].get("finance-api", {}).get("accounts_generation")
        and "finance-accounts" not in names
    ):
        raise ValueError("account service is missing from this release")
    if tuple(plan["services"]) != names:
        raise ValueError("the release manifest disagrees with the systemd core service order")
    return plan


def start(plan, action, name):
    if (ctl.RUN / "restore-journal.json").exists():
        raise RuntimeError(
            "unfinished restore; run scripts/restore.sh to recover before starting services"
        )
    dispatcher = name == "finance-research-dispatcher"
    # This unit cannot open Unix sockets. Its unit conditions check the host's
    # manager socket before entering the private mount namespace.
    if not dispatcher and ctl.daemon_pid():
        raise RuntimeError("stop the existing supervisord stack before starting systemd units")
    service = plan["services"][name]
    release = Path(service["release"]).name
    require_start(ctl.ROOT, name, release, "systemd")
    if action == "condition":
        if service["skip"]:
            return 1
        validate_configured_roots(plan, name)
        return 0
    if service["skip"]:
        raise ValueError(f"{name}: {service['skip']}")
    validate_configured_roots(plan, name)
    if action == "preflight":
        ctl.preflight_account_worker(plan)
        return 0
    if action == "prepare":
        if not dispatcher:
            ctl.check_queue_compatibility(plan)
            ctl.prepare_data_root(plan)
        ctl.preflight_observer(name, service)
        if service["env"].get("FERTILE_ENABLE_ACCOUNTS") == "1":
            ctl.preflight_account_worker(plan)
        if name == "finance-api":
            ctl.preflight_market_radar(service)
            if service.get("option_generation"):
                ctl.preflight_observer("finance-options", plan["services"]["finance-options"])
        if name == "finance-options":
            ctl.preflight_option_radar(plan)
        if name == "postgres":
            subprocess.run([service["command"][0], "init"], env=service["env"], check=True)
        if name == "web":
            ctl.prepare_web(plan)
        elif service["role"] == "notifier":
            ctl.prepare_notifier(plan)
    elif action == "ready":
        if service["startup"] != "postgres":
            raise ValueError(f"no systemd startup readiness command for {name}")
        ctl.await_postgres(service)
    else:
        env = ctl.local_environment(service)
        os.chdir(service["directory"])
        require_start(ctl.ROOT, name, release, "systemd", launch=True)
        os.execvpe(service["command"][0], service["command"], env)


def strategy_mode_matches(pid, service):
    # systemd rebuilds the plan on every status request. Check the worker
    # actually running with this PID before reporting a change of mode.
    if pid <= 0:
        return False
    expected = [os.fsencode(arg) for arg in service["command"][1:]]
    try:
        args = (Path("/proc") / str(pid) / "cmdline").read_bytes().split(b"\0")
    except OSError:
        return False
    return args[-len(expected) - 1 :] == [*expected, b""]


def report(plan):
    states = unit_state(TARGET, *(service_unit(name) for name in plan["services"]))
    services = {}
    user_agent = "fertile-supervision/" + (ctl.SCRIPTS.parent / "VERSION").read_text().strip()
    with ThreadPoolExecutor(max_workers=6) as pool:
        pending = {}
        for name, service in plan["services"].items():
            unit = service_unit(name)
            state = states[unit]
            absent_sync = (
                name == "finance-strategy-sync"
                and state.get("LoadState") == "not-found"
                and not state["FragmentPath"]
                and state["ActiveState"] == "inactive"
                and not int(state.get("MainPID", 0))
            )
            if not absent_sync and state["FragmentPath"] != str(UNIT_DIR / unit):
                raise RuntimeError(f"unexpected systemd unit file for {unit}")
            item = services[name] = {
                "enabled": service["enabled"],
                "state": service["skip"] or STATES.get(state["ActiveState"], state["ActiveState"]),
                "pid": 0 if absent_sync else int(state["MainPID"]),
                "live": None,
                "ready": None,
                "live_url": service["live_url"],
                "ready_url": service["ready_url"],
                "release": service["release"],
            }
            if "strategy_mode" in service:
                item["strategy_mode"] = service["strategy_mode"]
            if absent_sync:
                item["state"] = service["skip"] or "missing_unit"
                continue
            if item["pid"] or state["ActiveState"] in ("active", "activating", "reloading"):
                if service["skip"]:
                    item.update(enabled=True, state="CONFIG_DRIFT")
                elif (
                    name == "finance-strategy-sync"
                    and item["state"] == "RUNNING"
                    and not strategy_mode_matches(item["pid"], service)
                ):
                    item.update(state="CONFIG_DRIFT")
                elif name in (
                    "finance-accounts",
                    "finance-api",
                    "finance-options",
                    "finance-research-dispatcher",
                    "finance-strategy-sync",
                    "web",
                ) and (
                    name == "finance-strategy-sync"
                    or service.get("accounts_generation")
                    or (UNIT_DIR / unit).is_file()
                ):
                    try:
                        installed_observation(ctl.ROOT, unit, name)
                    except (OSError, RuntimeError, ValueError, KeyError, TypeError):
                        item.update(enabled=True, state="CONFIG_DRIFT")
            if item["state"] == "RUNNING":
                for check in ("live", "ready"):
                    pending[name, check] = pool.submit(
                        ctl.http_status, item[check + "_url"], user_agent
                    )
        for (name, check), result in pending.items():
            services[name][check] = result.result()
    target = states[TARGET]["ActiveState"]
    return {
        "manager": "systemd",
        "systemd": target,
        "supervisor": STATES.get(target, target),
        "supervisor_pid": 0,
        "services": services,
        "deployment": ctl.observation_source(plan, services),
    }


def main():
    parser = argparse.ArgumentParser(prog="fertile")
    commands = parser.add_subparsers(dest="action", required=True)
    commands.add_parser("status").add_argument("--json", action="store_true")
    for action in ("prepare", "preflight", "run", "ready", "condition"):
        commands.add_parser(action).add_argument("name", choices=SYSTEMD_ROWS)
    args = parser.parse_args()
    # Unit configuration comes from runtime.env. An interactive status call
    # must not probe different ports because its caller exported overrides.
    for key in ctl.SUPPORTED:
        os.environ.pop(key, None)
    plan = plan_for_release(
        dispatcher_only=getattr(args, "name", None) == "finance-research-dispatcher"
    )
    if args.action == "status":
        data = report(plan)
        if args.json:
            print(json.dumps(data))
        else:
            print(f"systemd {TARGET} {data['systemd']}")
            for name, item in data["services"].items():
                extra = " strategy_mode=" + item["strategy_mode"] if "strategy_mode" in item else ""
                print(
                    f"{name:24} {item['state']:24} pid={item['pid']} live={item['live']} ready={item['ready']}{extra}"
                )
    else:
        return start(plan, args.action, args.name)


if __name__ == "__main__":
    try:
        sys.exit(main())
    except (OSError, ValueError, RuntimeError, KeyError, subprocess.CalledProcessError) as error:
        sys.exit(f"fertile: {error}")
