"""Bounded local readers. Only numeric measurements and closed vocabularies leave here."""

from collections import defaultdict
from datetime import date, datetime, timezone
import os
from pathlib import Path
import re
import shutil
import sqlite3
import subprocess
import tempfile
import time

from diagnostic_events import PROBES, STATES, bounded, require, secure_open, strict_json
from host_config import read
from production_status import query

MINUTE = 60000
SOURCES = frozenset(
    "ibkr_gateway ibkr_subscription ibkr_history thetadata google_drive colab hyperliquid binance fred sec bls bea fed nasdaq databento macro".split()
)
ERRORS = frozenset(
    "network timeout rate_limit permission rejected not_found format service local data_anomaly unknown".split()
)
PARTITIONS = frozenset(
    "not_collected failed no_trade market_closed permission partial unverified verified unknown".split()
)
METRICS = """requests successes failures success_ppm latency_count p50_ms p95_ms retries disconnects
recovery_ms last_success_ms continuous_failure_since_ms backlog new_rows download_bytes
duplicate_downloads duplicate_writes reused_rows revisions conflicts""".split()
COVERAGE = """expected actual pending blocked archived latest_data_ms verified_archive_ms
research_snapshot_ms freshness_ms completed_in_window""".split()
COMPONENTS = frozenset(
    "gateway terminal drive universe radar ibkr options theta flow macro archive research".split()
)
STATUS = frozenset(
    "unconfigured disabled starting waiting running retrying attention ready completed recovering".split()
)


def numbers(row, keys):
    result = {key: row.get(key) for key in keys}
    require(all(v is None or bounded(v, 2**63 - 1) for v in result.values()))
    return result


def counts(values, allowed):
    require(type(values) is dict and values.keys() <= allowed)
    require(all(bounded(n) for n in values.values()))
    return values


def projection(data, start, end):
    """Treat even the companion exporter as untrusted. Never pass its JSON through."""
    require(
        data["schema"] == "finance.sources.v1"
        and data["start_ms"] == start
        and data["end_ms"] == end
    )
    sources, products = {}, {}
    for entry in data["sources"]:
        name = entry["source"]
        require(name in SOURCES and name not in sources)
        require(entry["connection"] in ("unknown", "connected", "disconnected"))
        sources[name] = dict(
            source=name,
            connection=entry["connection"],
            errors=counts(entry["errors"], ERRORS),
            **numbers(entry, METRICS),
        )
    for entry in data["collection"]:
        product = entry["product"]
        require(product in ("ib", "options", "tape", "events") and product not in products)
        days = {key: entry.get(key) for key in ("first_day", "last_day")}
        require(all(v is None or date.fromisoformat(v).isoformat() == v for v in days.values()))
        require(entry["statistical_validity"] == "not_evaluated")
        products[product] = dict(
            product=product,
            states=counts(entry["states"], PARTITIONS),
            causes=counts(
                entry.get("causes", {}), ERRORS | {"unreported", "partial", "revision", "waiting"}
            ),
            statistical_validity="not_evaluated",
            **days,
            **numbers(entry, COVERAGE),
        )
    audit = numbers(data, ("invalid_records", "missing_hours"))
    return dict(
        sources=list(sources.values()), collection=list(products.values()), source_evidence=audit
    )


def finance_export(conf, module, *args):
    # Same release layout as production_jobs.py. No environment credentials,
    # credentials directory, or arbitrary programs supplied by a task.
    release = (conf.root / "current").resolve(strict=True)
    require(module in ("source_observations", "research.execution_receipts"))
    command = [
        release / "runtime/venv/bin/python",
        "-I",
        "-B",
        "-c",
        "import runpy,sys;sys.path.insert(0,sys.argv.pop(1));runpy.run_module(sys.argv.pop(1),run_name='__main__')",
        release / "finance/python",
        "fertile_finance.runtime." + module,
        *args,
    ]
    with tempfile.TemporaryFile(dir=conf.directory) as spool:
        subprocess.run(
            command,
            timeout=30,
            check=True,
            stdout=spool,
            stdin=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            env={"PATH": "/usr/bin:/bin"},
        )
        require(spool.tell() <= 8 * 1024**2)
        spool.seek(0)
        return spool.read()


def finance_window(conf, directory, start, end, *, history_cache_root=None, macro_index_path=None):
    options = []
    if history_cache_root is not None:
        cache = history_cache_root
        require(cache.is_absolute() and cache.resolve(strict=True) == cache and cache.is_dir())
        state = cache / "research-snapshot"
        require(state.resolve() == state)
        options.extend(["--history-cache-root", cache, "--snapshot-state-dir", state])
    if macro_index_path is not None:
        path = macro_index_path
        require(path.is_absolute() and path.resolve(strict=True) == path and path.is_file())
        options.extend(["--macro-index-path", path])
    reply = finance_export(
        conf,
        "source_observations",
        "--root",
        directory,
        "--data-root",
        conf.data,
        "--start-ms",
        str(start),
        "--end-ms",
        str(end),
        *options,
    )
    return projection(strict_json(reply), start, end)


def task_summary(raw, kind, start, end):
    # No task identifiers, inputs, monetary amounts or result references in
    # the general operations folder. The research reader uses separate grants.
    attempts = {}
    for line in raw.splitlines():
        item = strict_json(line)
        require(item["schema"] == "research-execution.v1" and item["kind"] == kind)
        when = datetime.fromisoformat(item["updated_at"])
        require(when.tzinfo is not None and start <= int(when.timestamp() * 1000) < end)
        require(
            item["status"]
            in (
                "pending",
                "running",
                "succeeded",
                "partial",
                "terminated",
                "cancelled",
                "failed",
                "timed_out",
                "blocked",
                "duplicate",
            )
        )
        key = item["attempt_id"]
        require(re.fullmatch(r"[a-f0-9]{64}", key) and key not in attempts)
        attempts[key] = item
    statuses = defaultdict(int)
    totals = defaultdict(list)
    for item in attempts.values():
        statuses[item["status"]] += 1
        for key, value in numbers(
            item,
            (
                "cpu_ms",
                "gpu_ms",
                "downloaded_bytes",
                "uploaded_bytes",
                "reused_bytes",
                "duration_ms",
                "retry_count",
            ),
        ).items():
            if value is None:
                continue
            if key == "duration_ms":
                basis = item.get("duration_basis")
                require(basis in (None, "worker", "attempt", "discovery", "submission"))
                totals[f"duration_{basis or 'unknown'}_ms"].append(value)
            elif key == "retry_count":
                # This is the attempt ordinal. A third attempt is one retry in
                # the current window, even if the first two predate it.
                totals["retry_attempts"].append(int(value > 0))
            else:
                totals[key].append(value)
    return dict(
        kind=kind,
        attempts=len(attempts),
        statuses=statuses,
        measured={k: dict(n=len(v), sum=sum(v)) for k, v in totals.items()},
    )


def receipt_window(conf, ledger, kind, start, end):
    def utc(ms):
        return datetime.fromtimestamp(ms // 1000, timezone.utc).isoformat()

    require(ledger.is_absolute() and ledger.resolve(strict=True) == ledger)
    raw = finance_export(
        conf,
        "research.execution_receipts",
        "--ledger",
        ledger,
        "--kind",
        kind,
        "--since",
        utc(start),
        "--until",
        utc(end),
    )
    return task_summary(raw, kind, start, end)


def identity(root):
    result = dict.fromkeys(("version", "fertile", "finance", "web", "frontend"))
    try:
        raw = (root / "current/manifest.json").read_bytes()
        require(len(raw) <= 1024 * 1024)
        data = strict_json(raw)
        version = data.get("fertile_version", "")
        if isinstance(version, str) and re.fullmatch(
            r"[0-9]{1,6}\.[0-9]{1,6}\.[0-9]{1,6}", version
        ):
            result["version"] = version
        for key in ("fertile", "finance", "web", "frontend"):
            value = data.get(key + "_commit") or (
                data if key == "fertile" else data.get("components", {})
            ).get(key)
            if isinstance(value, str) and re.fullmatch(r"[a-f0-9]{40}", value):
                result[key] = value
    except (ValueError, OSError, AttributeError, TypeError):
        pass
    return result


def health_tail(root, now):
    path = root / "logs/healthwatch/samples.jsonl"
    require(path.parent.resolve() == path.parent)
    with secure_open(path, maximum=2**63 - 1) as stream:
        end = stream.seek(0, os.SEEK_END)
        stream.seek(max(0, end - 262144))
        rows = stream.read(262144).split(b"\n")
    data = strict_json(rows[-2])
    stamp = datetime.fromisoformat(data["timestamp"])
    require(
        stamp.tzinfo is not None
        and 0
        <= now - int(stamp.timestamp() * 1000)
        <= max(120000, min(600000, int(data["interval_seconds"]) * 2000))
    )
    states, pids = {}, {}
    for key, entry in data["checks"].items():
        if key in PROBES and entry["state"] in STATES:
            states[key] = entry["state"]
            if key.endswith(":process") and bounded(entry.get("pid")) and entry["pid"]:
                pids[key] = entry["pid"]
    require(states)
    return states, pids


def production(root, now):
    path = root / "run/production/status.json"
    data = strict_json(read(path))
    require(0 <= now - path.stat().st_mtime_ns // 1000000 <= 180000)
    states = {
        item["component"]: item["state"]
        for item in data["services"]
        if item["component"] in COMPONENTS and item["state"] in STATUS
    }
    coverage = {
        item["product"]: numbers(item, ("completed", "pending", "gaps", "blocked", "archived"))
        for item in data["coverage"]
        if item["product"] in ("ibkr", "theta", "flow", "macro")
    }
    return states, coverage


def queue(data, now):
    pending, running, oldest = query(
        data / "finance-state/backtests/jobs.sqlite3",
        """SELECT count(*) FILTER(WHERE status='queued'),count(*) FILTER(WHERE status='running'),
        min(CASE WHEN status='queued' THEN created_at END) FROM jobs WHERE status IN ('queued','running')""",
    )
    wait = None if oldest is None else now - int(datetime.fromisoformat(oldest).timestamp() * 1000)
    require(wait is None or bounded(wait, 10**15))
    return dict(queued=pending, running=running, oldest_ms=wait)


def counters(proc):
    stat = (proc / "stat").read_text().splitlines()
    cpu = list(map(int, stat[0].split()[1:9]))
    boot = next(int(r.split()[1]) for r in stat if r.startswith("btime "))
    net = [
        r.split(":")[1].split()
        for r in (proc / "net/dev").read_text().splitlines()[2:]
        if ":" in r and r.split(":")[0].strip() != "lo"
    ]
    result = dict(boot=boot, ticks=sum(cpu), idle=sum(cpu[3:5]))
    if net:
        for i, k in ((0, "rx_bytes"), (8, "tx_bytes"), (2, "rx_errors"), (10, "tx_errors")):
            result[k] = sum(int(row[i]) for row in net)
    return result


def process_results():
    # One bounded, local, read-only query. Optional on supervisord hosts.
    if not Path("/run/systemd/system").is_dir():
        return {}
    units = {
        "fertile-" + name + ".service"
        for name in (
            "web",
            "finance-api",
            "finance-collector",
            "finance-options",
            "finance-backtest-worker",
            "finance-projector",
            "ib-gateway",
            "healthwatch",
            "diagnostics",
        )
    }
    out = subprocess.run(
        ["/usr/bin/systemctl", "show", "--property=Id,Result,NRestarts,LoadState", *sorted(units)],
        stdin=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
        stdout=subprocess.PIPE,
        timeout=2,
        env={"PATH": "/usr/bin:/bin"},
    )
    results = {}
    for section in out.stdout.decode().strip().split("\n\n"):
        fields = dict(line.split("=", 1) for line in section.splitlines() if "=" in line)
        name = fields.get("Id")
        if name in units and fields.get("LoadState") == "loaded":
            n = int(fields["NRestarts"])
            if bounded(n):
                results[name] = [
                    n,
                    fields.get("Result")
                    in ("exit-code", "signal", "core-dump", "oom-kill", "watchdog", "timeout"),
                ]
    return results


def process_usage(proc, pids, prior, current, host):
    # Read only counters for processes known to healthwatch. No command lines.
    groups = {
        "finance-backtest-worker": "compute",
        "finance-collector": "collection",
        "finance-options": "collection",
        "diagnostics": "diagnostics",
        "finance-projector": "projection",
        "finance-strategy-sync": "sync",
    }
    counters = {}
    for key, pid in pids.items():
        name = key.split(":")[1]
        if name not in groups:
            continue
        try:
            path = proc / str(pid)
            fields = (path / "stat").read_text().rsplit(")", 1)[1].split()
            cpu = int(fields[11]) + int(fields[12])
            ticks = int(fields[19])
            counters[name] = [pid, ticks, cpu]
            prefix = groups[name]
            rss = int(fields[21]) * os.sysconf("SC_PAGE_SIZE")
            host[prefix + "_rss_bytes"] = host.get(prefix + "_rss_bytes", 0) + rss
            previous = prior.get("process", {}).get(name)
            if (
                previous
                and previous[:2] == [pid, ticks]
                and cpu >= previous[2]
                and "interval_ms" in host
            ):
                ms = (cpu - previous[2]) * 1000 // os.sysconf("SC_CLK_TCK")
                host[prefix + "_cpu_ms"] = host.get(prefix + "_cpu_ms", 0) + ms
        except (OSError, ValueError, IndexError):
            continue
    current["process"] = counters


def sample(conf, now, prior, proc=Path("/proc")):
    """One observed minute. Missing collectors do not turn into zeroes."""
    host, current = {}, {"at": now}
    states, services, coverage = {}, {}, {}
    try:
        mem = {
            k: int(v.split()[0]) * 1024
            for k, v in (line.split(":") for line in (proc / "meminfo").read_text().splitlines())
        }
        host.update(
            memory_bytes=mem["MemTotal"],
            available_bytes=mem["MemAvailable"],
            swap_bytes=mem["SwapTotal"],
            swap_used_bytes=mem["SwapTotal"] - mem["SwapFree"],
        )
        usage = shutil.disk_usage(conf.data)
        host.update(disk_bytes=usage.total, free_bytes=usage.free)
        current.update(used=usage.used, **counters(proc))
        dev = os.stat(conf.data).st_dev
        for line in (proc / "diskstats").read_text().splitlines():
            row = line.split()
            if (int(row[0]), int(row[1])) == (os.major(dev), os.minor(dev)):
                current.update(read_bytes=int(row[5]) * 512, write_bytes=int(row[9]) * 512)
                break
        if prior.get("boot") is not None:
            host["reboot"] = int(prior["boot"] != current["boot"])
            elapsed = now - prior["at"]
            if not host["reboot"] and 0 < elapsed <= 2 * MINUTE:
                host["interval_ms"] = elapsed
                host["disk_growth_bytes_s"] = (usage.used - prior["used"]) * 1000 // elapsed
                ticks = current["ticks"] - prior["ticks"]
                idle = current["idle"] - prior["idle"]
                if 0 <= idle <= ticks and ticks > 0:
                    host["cpu_ppm"] = (ticks - idle) * 1000000 // ticks
                for field in (
                    "read_bytes",
                    "write_bytes",
                    "rx_bytes",
                    "tx_bytes",
                    "rx_errors",
                    "tx_errors",
                ):
                    if field in current and field in prior and current[field] >= prior[field]:
                        host[field] = current[field] - prior[field]
    except (ValueError, OSError, IndexError, KeyError, StopIteration):
        pass
    try:
        # Measure persistence on this filesystem, never the trading database.
        with tempfile.TemporaryFile(dir=conf.directory) as stream:
            start = time.monotonic_ns()
            stream.write(b"0")
            stream.flush()
            os.fsync(stream.fileno())
            host["fsync_us"] = (time.monotonic_ns() - start) // 1000
    except OSError:
        pass
    try:
        host.update(queue(conf.data, now))
    except (OSError, ValueError, TypeError, sqlite3.Error):
        pass
    try:
        states, pids = health_tail(conf.root, now)
        current.update(pids=pids, states=states)
        process_usage(proc, pids, prior, current, host)
        if "pids" in prior:
            host["process_restarts"] = sum(
                pid != prior["pids"].get(k, pid) for k, pid in pids.items()
            )
            host["process_failures"] = sum(
                k.endswith(":process") and v == "failed" and prior["states"].get(k) == "ok"
                for k, v in states.items()
            )
    except (ValueError, OSError, TypeError, KeyError, IndexError, AttributeError):
        pass
    try:
        services, coverage = production(conf.root, now)
    except (ValueError, OSError, TypeError, KeyError, AttributeError):
        pass
    try:
        results = process_results()
        if results:
            current["units"] = results
            host["units_failed_exit"] = sum(int(x[1]) for x in results.values())
            previous = prior.get("units", {})
            if previous.keys() == results.keys() and all(
                v[0] >= previous[k][0] for k, v in results.items()
            ):
                host["automatic_restarts"] = sum(v[0] - previous[k][0] for k, v in results.items())
    except (ValueError, OSError, KeyError, subprocess.TimeoutExpired):
        pass
    return dict(host=host, checks=states, services=services, coverage=coverage), current


def summarize(rows):
    metrics = defaultdict(list)
    checks = defaultdict(lambda: defaultdict(int))
    components = defaultdict(lambda: defaultdict(int))
    for row in rows:
        for key, value in row["host"].items():
            if value is not None:
                metrics[key].append(value)
        for key, state in row["checks"].items():
            checks[key][state] += 1
        for key, state in row["services"].items():
            components[key][state] += 1
    return dict(
        host={
            k: dict(n=len(v), minimum=min(v), maximum=max(v), last=v[-1], sum=sum(v))
            for k, v in metrics.items()
        },
        probes=checks,
        services=components,
        latest_coverage=rows[-1]["coverage"] if rows else {},
        health_samples=sum(bool(row["checks"]) for row in rows),
    )
