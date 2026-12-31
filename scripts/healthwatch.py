"""Service probes, transition alerts and the daily backup scheduler."""

import argparse
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from datetime import datetime, time as clock, timezone
import fcntl
import hashlib
from http.client import HTTPException
import json
import os
from pathlib import Path
import signal
import shutil
import sqlite3
import stat
import subprocess
import sys
import tempfile
import threading
import time
from urllib.error import HTTPError, URLError
from urllib.parse import urlsplit, urlunsplit
from urllib.request import Request

try:
    import yaml
except ModuleNotFoundError as error:
    if error.name != "yaml":
        raise
    sys.exit(
        "healthwatch: PyYAML is missing. Use scripts/healthwatch with the control Python "
        "from scripts/setup-supervisor.sh, or ask an administrator to install python3-yaml on Debian/Ubuntu."
    )

import paper_trial
from backup import Box, backup_settings, latest_snapshot, sync_dir
from backup_job import INTERRUPTED, JOB_ENV, TERM_GRACE, TIMEOUT
from backup_remote import (
    coverage_fields,
    disaster_status_fields,
    point_time,
    read_state,
    status_fields,
)
from http_deadline import build_opener, remaining
from http_origin import parse_https_origin
from runtime_root import deployment_identity, resolve_root, read_settings

SCRIPTS = Path(__file__).resolve().parent
USER_AGENT = (
    "fertile-healthwatch/" + (SCRIPTS.parent / "VERSION").read_text(encoding="utf-8").strip()
)
UTC = timezone.utc
COOLDOWN = 15 * 60
JOB_TIMEOUTS = {
    "backup": ("backup_timeout_seconds", 6 * 3600),
    "full": ("backup_remote_full_timeout_seconds", 18 * 3600),
    "hourly": ("backup_remote_hourly_timeout_seconds", 45 * 60),
}


def now():
    return datetime.now(UTC)


def iso(value):
    return value.isoformat(timespec="milliseconds").replace("+00:00", "Z")


def result(state, detail, **numbers):
    return {"state": state, "detail": detail, **numbers}


def measured(ok, detail, **numbers):
    return result("ok" if ok else "failed", detail, **numbers)


def atomic_text(path, content):
    with tempfile.NamedTemporaryFile(mode="w", dir=path.parent, delete=False) as f:
        try:
            f.write(content)
            f.flush()
            os.fsync(f.fileno())
            os.replace(f.name, path)
            sync_dir(path.parent)
        finally:
            Path(f.name).unlink(missing_ok=True)


def journal_opener(path, flags):
    # Recovery may truncate a torn suffix. Validate the actual descriptor,
    # including when a path changed between inspection and open.
    fd = os.open(path, flags | os.O_NOFOLLOW | os.O_NONBLOCK, 0o600)
    try:
        info = os.fstat(fd)
        if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1:
            raise ValueError("journal must be a regular file with one link")
        return fd
    except BaseException:
        os.close(fd)
        raise


def prepare_journal(path):
    """Repair an interrupted last append while holding the sampler lock."""
    created = not path.exists()
    with open(path, "a+b", opener=journal_opener) as handle:
        if created:
            sync_dir(path.parent)
        end = handle.seek(0, os.SEEK_END)
        if not end:
            return
        handle.seek(end - 1)
        if handle.read(1) == b"\n":
            return
        # Read backwards to the last committed delimiter, not across an entire
        # long-running sampler log. Never discard a newline-terminated record.
        offset = end
        while offset:
            start = max(0, offset - 8192)
            handle.seek(start)
            boundary = handle.read(offset - start).rfind(b"\n")
            if boundary >= 0:
                offset = start + boundary + 1
                break
            offset = start
        handle.seek(offset)
        fragment = handle.read()
        try:
            json.loads(fragment)
        except ValueError:
            # Make the original evidence durable before shortening the journal.
            with tempfile.NamedTemporaryFile(
                prefix=path.name + ".partial-", dir=path.parent, delete=False
            ) as saved:
                saved.write(fragment)
                saved.flush()
                os.fsync(saved.fileno())
            sync_dir(path.parent)
            handle.truncate(offset)
            print(f"healthwatch: archived incomplete final record in {saved.name}", file=sys.stderr)
        else:
            handle.write(b"\n")
        handle.flush()
        os.fsync(handle.fileno())


def append_records(path, records):
    payload = "".join(
        json.dumps(record, ensure_ascii=False, separators=(",", ":")) + "\n" for record in records
    )
    if payload:
        with open(path, "a", encoding="utf-8", opener=journal_opener) as handle:
            handle.write(payload)
            handle.flush()
            os.fsync(handle.fileno())


def cooling_down(instant, previous):
    # Persisted wall clocks can be ahead after a correction or a restore.
    return previous is not None and 0 <= instant.timestamp() - previous < COOLDOWN


def settings(root):
    deploy = SCRIPTS.parent / "deploy"
    conf = yaml.safe_load((deploy / "healthwatch.yaml").read_text())
    conf.update(public_origin=None, disk_path=str(root.parent), **paper_trial.DEFAULTS)
    overlay = os.environ.get("FERTILE_HEALTH_CONFIG")
    if overlay is None:
        overlay = read_settings(root / "config/runtime.env").get("FERTILE_HEALTH_CONFIG")
    if overlay:
        extra = yaml.safe_load(Path(overlay).read_text())
        if not isinstance(extra, dict) or extra.keys() - conf.keys():
            raise ValueError("invalid healthwatch config keys")
        conf.update(extra)
    if os.environ.get("FERTILE_PUBLIC_ORIGIN"):
        conf["public_origin"] = os.environ["FERTILE_PUBLIC_ORIGIN"]
    for key in (
        "interval_seconds",
        "timeout_seconds",
        "disk_min_free_bytes",
        "backup_max_age_seconds",
        *(name for name, _ in JOB_TIMEOUTS.values()),
    ):
        if type(conf[key]) is not int or conf[key] <= 0:
            raise ValueError("invalid positive integer: " + key)
    paper_trial.validate(conf)
    if conf["paper_trial"]:
        conf["_paper_restart_utc"] = paper_trial.gateway_restart(root)
    at = conf["backup_at_utc"]
    if at is not None:
        try:
            if not isinstance(at, str) or len(at) != 5 or at[2] != ":":
                raise ValueError
            clock.fromisoformat(at)
        except ValueError:
            raise ValueError("backup_at_utc must be HH:MM or null") from None
    if not Path(conf["disk_path"]).is_absolute():
        raise ValueError("disk_path must be absolute")
    if conf["public_origin"] not in (None, ""):
        try:
            parse_https_origin(conf["public_origin"])
        except ValueError:
            raise ValueError("public_origin must be an HTTPS origin") from None
    return conf


def http_json(url, timeout, local=False):
    opener = build_opener(local=local)
    headers = {"Accept": "application/json", "User-Agent": USER_AGENT}
    try:
        with opener.open(Request(url, headers=headers), timeout=timeout) as resp:
            return resp.status, json.loads(resp.read())
    except HTTPError as error:
        with error:
            return error.code, None
    except (OSError, URLError, ValueError, HTTPException, RecursionError):
        return 0, None


def public_ready(origin, timeout):
    if not origin:
        return result("skipped", "public origin not configured")
    code, body = http_json(origin.rstrip("/") + "/healthz/ready", timeout)
    ok = (
        code == 200
        and isinstance(body, dict)
        and body.get("status") in ("ready", "degraded")
        and isinstance(body.get("checks"), list)
        and bool(body["checks"])
        and all(
            isinstance(c, dict)
            and isinstance(c.get("ok"), bool)
            and isinstance(c.get("required"), bool)
            and (not c["required"] or c["ok"])
            for c in body["checks"]
        )
    )
    if code != 200:
        return result("failed", "HTTP " + str(code) if code else "HTTPS/JSON unavailable")
    return measured(
        ok,
        "HTTP 200 "
        + (
            str(body["status"])
            if ok and isinstance(body, dict)
            else "invalid web readiness response"
        ),
    )


def services():
    # The supervisor command probes configured live/ready URLs concurrently and
    # reports skipped services, process state and PID without exposing secrets.
    data = subprocess.run(
        [SCRIPTS / "fertile", "status", "--json"], capture_output=True, check=True, timeout=12
    )
    return json.loads(data.stdout)


def service_checks(report):
    checks = {
        "supervisor:process": measured(report["supervisor"] == "RUNNING", report["supervisor"])
    }
    for name, item in report["services"].items():
        disabled = not item["enabled"] or item["state"] == "disabled"
        base = "service:" + name + ":"
        # supervisord's startsecs grace includes the first round of this very sampler.
        running = item["state"] == "RUNNING" or (
            name == "healthwatch" and item["state"] == "STARTING" and item["pid"] == os.getpid()
        )
        checks[base + "process"] = (
            result("skipped", "disabled")
            if disabled
            else measured(running, item["state"], pid=item["pid"])
        )
        if name == "ib-gateway":
            application = item.get("application_state") if running and not disabled else None
            if application == "waiting_for_2fa":
                code = "ib_key_confirmation_required"
                check = result("failed", f"waiting_for_2fa ({code})", code=code)
            elif application == "ready":
                check = result("ok", "ready")
            else:
                check = result(
                    "skipped",
                    "disabled" if disabled else "Gateway authentication status unavailable",
                )
            checks[base + "ib-key"] = check
        for kind in ("live", "ready"):
            if item.get(kind + "_url"):
                code = item[kind]
                checks[base + kind] = (
                    result("skipped", "disabled")
                    if disabled
                    else measured(code == 200, "HTTP " + str(code) if code else "unreachable")
                )
    return checks


def market(rows, timeout):
    finance = rows.get("finance-api")
    collector = rows.get("finance-collector")
    if any(
        row is not None and (not row["enabled"] or row["state"] == "disabled")
        for row in (finance, collector)
    ):
        return result("skipped", "finance API or collector disabled")
    url = (finance or {}).get("ready_url")
    if not url:
        return result("failed", "finance endpoint unavailable")
    host = urlsplit(url)
    code, body = http_json(
        urlunsplit((host.scheme, host.netloc, "/api/v1/market/status", "", "")), timeout, local=True
    )
    if code == 404:
        return result("skipped", "market endpoint returned 404")
    if code != 200 or not isinstance(body, dict):
        return result("failed", "market HTTP " + str(code))
    items = body.get("instruments")
    if not isinstance(items, list) or not all(isinstance(i, dict) for i in items):
        return result("failed", "invalid market response")
    ages = [
        i["age_seconds"]
        for i in items
        if type(i.get("age_seconds")) is int and i["age_seconds"] >= 0
    ]
    stale = sum(i.get("stale") is not False for i in items)
    return measured(
        body.get("state") == "ready" and bool(items) and len(ages) == len(items) and stale == 0,
        str(body.get("state", "unknown")),
        instrument_count=len(items),
        stale_count=stale,
        max_age_seconds=max(ages, default=None),
        source=body.get("source"),
    )


def latest_backup(root, instant=None):
    return latest_snapshot(root / "backups", Box(monitor_root=root), instant or now())


class BackupJob:
    """Track one independent guardian until its whole backup process tree has exited."""

    def __init__(self, root, kind):
        self.root = root
        self.kind = kind
        self.local = kind == "backup"
        self.label = "backup" if self.local else "encrypted backup"
        job = "backup" if self.local else f"remote-{kind}"
        self.attempt = root / f"run/healthwatch-{job}-attempt"
        self.child = None
        self.deadline = 0.0
        self.expired = False
        self.exit_status = None

    def poll(self, instant):
        if self.child is None:
            return None
        status = self.child.poll()
        if status is None:
            if time.monotonic() >= self.deadline:
                self.expired = True
                # Also wake a stopped guardian. Its own deadline is independent
                # of network checks, the sampling interval and wall-clock jumps.
                self.child.send_signal(signal.SIGCONT)
                self.child.terminate()
                return result("failed", self.label + " timed out, awaiting cleanup")
            return result("ok", self.label + " running")
        self.child = None
        self.exit_status = TIMEOUT if self.expired else status
        if self.exit_status in (TIMEOUT, INTERRUPTED) or self.exit_status < 0:
            atomic_text(self.attempt, str(instant.timestamp()))
            detail = " timed out" if self.exit_status == TIMEOUT else " interrupted"
            return result("failed", self.label + detail)
        if self.exit_status:
            return result("failed", self.label + " exited " + str(self.exit_status))
        return None

    def schedule(self, conf, instant, due, completed):
        if instant < due or completed and due <= completed <= instant:
            return result(
                "ok",
                "scheduled " + conf["backup_at_utc"] + " UTC"
                if self.local
                else "encrypted backup scheduled",
            )
        previous = float(self.attempt.read_text()) if self.attempt.exists() else None
        if (
            previous is not None
            and cooling_down(instant, previous)
            and (self.local or completed is None or completed.timestamp() < previous)
        ):
            if self.exit_status not in (None, 0):
                return result("failed", self.label + " exited " + str(self.exit_status))
            return result(
                "failed",
                "backup produced no completed snapshot; awaiting retry"
                if self.local
                else "encrypted backup awaiting retry",
            )
        atomic_text(self.attempt, str(instant.timestamp()))
        command = (
            [SCRIPTS / "backup.sh"]
            if self.local
            else [sys.executable, SCRIPTS / "backup_remote.py", self.kind]
        )
        key, default = JOB_TIMEOUTS[self.kind]
        self.deadline = time.monotonic() + conf.get(key, default)
        self.expired = False
        marker = f"{os.getpid()}/{int(self.deadline * 1_000_000_000)}"
        with (self.root / "logs/healthwatch/backup.log").open("ab") as log:
            self.child = subprocess.Popen(
                command,
                stdin=subprocess.DEVNULL,
                stdout=log,
                stderr=subprocess.STDOUT,
                env={**os.environ, "FERTILE_ROOT": str(self.root), JOB_ENV: marker},
                start_new_session=True,
            )
        return result("ok", self.label + " started")


class Backup:
    def __init__(self, root):
        self.local = BackupJob(root, "backup")
        self.remote = RemoteBackup(root)

    def schedule(self, conf, instant, latest, once):
        at = conf["backup_at_utc"]
        if once:
            return result("skipped", "one-shot sampler")
        if progress := self.local.poll(instant):
            return progress
        if at is None:
            return result("skipped", "disabled")
        due = datetime.combine(instant.date(), clock.fromisoformat(at), UTC)
        return self.local.schedule(conf, instant, due, latest)

    def close(self):
        # Cancel in parallel, retaining the sampler lock until cleanup finishes.
        jobs = [self.local, *self.remote.jobs.values()]
        active = [job.child for job in jobs if job.child is not None]
        for guardian in active:
            guardian.send_signal(signal.SIGCONT)
            guardian.terminate()
        deadline = time.monotonic() + TERM_GRACE + 2
        for guardian in active:
            try:
                guardian.wait(timeout=max(0, deadline - time.monotonic()))
            except subprocess.TimeoutExpired:
                # The guardian keeps its per-job lock until every writer exits.
                # Killing it here could leave an untracked writer behind.
                print("healthwatch: backup cleanup still pending", file=sys.stderr)


class RemoteBackup:
    def __init__(self, root):
        self.root = root
        self.jobs = {kind: BackupJob(root, kind) for kind in ("full", "hourly")}

    def observe(self, conf, instant, once, *, target_unavailable=False):
        checks = {}
        for kind, job in self.jobs.items():
            if once:
                continue
            key = "backup:remote_" + kind
            try:
                if progress := job.poll(instant):
                    checks[key] = progress
            except OSError:
                checks[key] = result("failed", "encrypted backup scheduler error")
        scheduled = {}
        try:
            settings = backup_settings(self.root)
            name = settings.get("FERTILE_BACKUP_REMOTE")
            if name:
                state = read_state(self.root, name)
                fields = status_fields(state, instant)
                checks["backup:remote_age"] = measured(
                    not fields["alert"],
                    "encrypted recovery point with local publication records",
                    **fields,
                )
                coverage, scheduled = coverage_fields(self.root, settings, state, instant)
                checks["backup:remote_coverage"] = measured(
                    not coverage["coverage_alert"], coverage["coverage_status"], **coverage
                )
                checks["backup:remote_publication"] = measured(
                    not coverage["publication_alert"], coverage["publication_status"]
                )
            else:
                checks["backup:remote_age"] = result("skipped", "encrypted backup disabled")
                checks["backup:remote_coverage"] = result("skipped", "encrypted backup disabled")
                checks["backup:remote_publication"] = result("skipped", "encrypted backup disabled")
        except (OSError, ValueError, KeyError, TypeError, AttributeError):
            checks["backup:remote_age"] = result("failed", "encrypted backup status unavailable")
            checks["backup:remote_coverage"] = result("failed", "backup coverage unavailable")
            checks["backup:remote_publication"] = result(
                "failed", "publication settings unavailable"
            )
            checks["backup:disaster_age"] = result(
                "failed", "whole-disk recovery status unavailable"
            )
            return checks
        if name:
            try:
                fields = disaster_status_fields(self.root, name, settings, instant)
                checks["backup:disaster_age"] = measured(
                    not fields["disaster_alert"], "whole-disk recovery point", **fields
                )
            except (OSError, ValueError, KeyError, TypeError, AttributeError):
                checks["backup:disaster_age"] = result(
                    "failed", "whole-disk recovery status unavailable"
                )
        else:
            checks["backup:disaster_age"] = result("skipped", "encrypted backup disabled")
        at = conf["backup_at_utc"]
        for kind, job in self.jobs.items():
            key = f"backup:remote_{kind}"
            if key in checks:
                continue
            if not name or once or at is None:
                checks[key] = result(
                    "skipped",
                    "one-shot sampler" if once else "encrypted backup scheduling disabled",
                )
                continue
            if target_unavailable:
                checks[key] = result("failed", "external PostgreSQL backup target unavailable")
                continue
            due = (
                datetime.combine(instant.date(), clock.fromisoformat(at), UTC)
                if kind == "full"
                else instant.replace(minute=0, second=0, microsecond=0)
            )
            try:
                completed = point_time(scheduled[kind]) if scheduled.get(kind) else None
                checks[key] = job.schedule(conf, instant, due, completed)
            except (OSError, ValueError, TypeError, subprocess.SubprocessError):
                checks[key] = result("failed", "encrypted backup scheduler error")
        return checks


class Alerts:
    def __init__(self, path):
        self.path = path
        self.published = {}
        self.sent = {}
        prepare_journal(path)
        with open(path, encoding="utf-8", opener=journal_opener) as handle:
            for line in handle:
                record = json.loads(line)
                self.remember(record)

    def remember(self, record):
        event, key = record["event"], record["check"]
        if event in ("failure", "recovery"):
            self.published[key] = "failed" if event == "failure" else "ok"
            self.sent[key, event] = datetime.fromisoformat(record["timestamp"]).timestamp()

    def notify(self, instant, checks):
        changes = []
        for key, check in checks.items():
            state = check["state"]
            if state == "skipped" or state == self.published.get(key, "ok"):
                continue
            event = "failure" if state == "failed" else "recovery"
            if cooling_down(instant, self.sent.get((key, event))):
                continue
            timestamp = iso(instant)
            eid = hashlib.sha256(f"{timestamp}/{key}/{event}".encode()).hexdigest()[:24]
            record = {
                "timestamp": timestamp,
                "id": eid,
                "check": key,
                "event": event,
                "detail": check["detail"],
            }
            changes.append(record)
        # Each check appears at most once per sample. Advance deduplication
        # state only after all transitions have reached durable storage.
        if not changes:
            return
        append_records(self.path, changes)
        for record in changes:
            self.remember(record)


def webhook_url(root):
    path = root / "secrets/alerts.env"
    try:
        info = path.lstat()
    except FileNotFoundError:
        return None
    if (
        not stat.S_ISREG(info.st_mode)
        or stat.S_IMODE(info.st_mode) != 0o600
        or info.st_uid != os.getuid()
    ):
        raise ValueError("alerts.env must be an owner-only 0600 regular file")
    values = [
        s.strip()
        for s in path.read_text().splitlines()
        if s.strip() and not s.lstrip().startswith("#")
    ]
    if not values:
        return None
    if len(values) != 1 or not values[0].startswith("ALERT_WEBHOOK_URL="):
        raise ValueError("invalid alerts.env")
    url = values[0].split("=", 1)[1].strip().strip("\"'")
    if url and (urlsplit(url).scheme != "https" or not urlsplit(url).hostname):
        raise ValueError("webhook must be HTTPS")
    return url or None


class Delivery:
    def __init__(self, root, alerts):
        self.cursor = root / "run/healthwatch-webhook.cursor"
        self.path = alerts
        self.result = result("skipped", "webhook disabled")
        self.acknowledged = set()
        self.offset = None
        if not self.cursor.exists():
            # The first offset must exist before recording any new alerts.
            self.advance(alerts.stat().st_size)
        else:
            try:
                self.offset = self.read_cursor()
            except (ValueError, OSError):
                # Continue sampling. Do not replay or skip unconfirmed records.
                self.result = result("failed", "delivery cursor unavailable")

    def read_cursor(self):
        offset = int(self.cursor.read_text())
        if offset < 0:
            raise ValueError("negative webhook cursor")
        with open(self.path, "rb", opener=journal_opener) as journal:
            if offset and offset <= os.fstat(journal.fileno()).st_size:
                journal.seek(offset - 1)
                if journal.read(1) != b"\n":
                    raise ValueError("webhook cursor is not at a record boundary")
        return offset

    def advance(self, offset):
        atomic_text(self.cursor, str(offset))
        self.offset = offset

    def drain(self, root, timeout):
        self.acknowledged.clear()
        try:
            url = webhook_url(root)
            if self.offset is None:
                self.offset = self.read_cursor()
            size = self.path.stat().st_size
            if self.offset > size:
                self.advance(0)
            if not url:
                if self.offset != size:
                    self.advance(size)
                self.result = result("skipped", "webhook disabled")
                return
            deadline = time.monotonic() + timeout
            with open(self.path, "rb", opener=journal_opener) as handle:
                handle.seek(self.offset)
                for _ in range(8):
                    line = handle.readline()
                    if not line:
                        break
                    record = json.loads(line)
                    if record["check"] != "webhook:delivery":
                        headers = {
                            "Content-Type": "application/json",
                            "User-Agent": USER_AGENT,
                            "Idempotency-Key": record["id"],
                        }
                        req = Request(url, data=line, headers=headers, method="POST")
                        with build_opener().open(req, timeout=remaining(deadline)) as response:
                            remaining(deadline)
                            if (
                                type(getattr(response, "status", None)) is int
                                and 200 <= response.status < 300
                                and isinstance(record.get("id"), str)
                                and len(record["id"]) == 24
                            ):
                                self.acknowledged.add(
                                    hashlib.sha256(record["id"].encode()).hexdigest()[:24]
                                )
                    self.advance(handle.tell())
                    if time.monotonic() >= deadline:
                        break
            self.result = result("ok", "delivery available")
        except (
            ValueError,
            OSError,
            URLError,
            HTTPException,
            KeyError,
            TypeError,
            RecursionError,
        ) as exc:
            if isinstance(exc, HTTPError):
                exc.close()
            # URLs may contain credentials. Never record the URL or exception text.
            self.result = result("failed", "delivery failed: " + type(exc).__name__)


def option_collection(root, service):
    """Read a single numeric heartbeat. Never read the option or trade tables."""
    from runtime_root import market_data, read_settings

    failure = result("failed", "option collector unavailable")
    if not service or service.get("state") != "RUNNING":
        return failure
    try:
        settings = read_settings(root / "config/runtime.env")
        for key in ("FERTILE_DATA_ROOT", "FERTILE_MARKET_SOURCE"):
            if key in os.environ:
                settings[key] = os.environ[key]
        _, data = market_data(root, settings)
        base = data / "market-radar"
        path = base / "options-v1.sqlite"
        if path.resolve() != path:
            return failure
        sidecars = [path.with_name(path.name + suffix) for suffix in ("-wal", "-shm", "-journal")]
        for entry in (base, path, *sidecars):
            try:
                info = entry.lstat()
            except FileNotFoundError:
                if entry in sidecars:
                    continue
                raise
            if info.st_uid != os.getuid() or info.st_mode & 0o077:
                return failure
            if entry == base and not stat.S_ISDIR(info.st_mode):
                return failure
            if entry != base and (not stat.S_ISREG(info.st_mode) or info.st_nlink != 1):
                return failure
        with closing(sqlite3.connect(path.as_uri() + "?mode=ro", uri=True, timeout=1)) as db:
            db.execute("PRAGMA trusted_schema=OFF")
            db.execute("PRAGMA query_only=ON")
            row = db.execute(
                "SELECT pid,updated_ns,min_free_mb,blocked,retrying,due,pending "
                "FROM option_health WHERE id=1"
            ).fetchone()
        if not row or not all(type(n) is int for n in row):
            return failure
        pid, updated, minimum, blocked, retrying, due, pending = row
        age = time.time_ns() - updated
        if (
            not 0 <= age <= 300_000_000_000
            or pid != service["pid"]
            or pid <= 0
            or not 128 <= minimum <= 10_000_000
            or any(n < 0 or n > 10000 for n in row[3:])
        ):
            return result("failed", "option collector heartbeat invalid or stale")
        low = shutil.disk_usage(base).free < minimum * 1024**2
        detail = "option collection current"
        if low:
            detail = "option storage low"
        elif blocked:
            detail = "option collection blocked"
        elif retrying:
            detail = "option collection retrying"
        return measured(
            not (blocked or retrying or low),
            detail,
            blocked=blocked,
            retrying=retrying,
            due=due,
            pending=pending,
            age_seconds=age // 1_000_000_000,
        )
    except (KeyError, OSError, RuntimeError, ValueError, sqlite3.Error):
        return failure


def observe(root, conf, backup, delivery, once):
    checks = {}
    report = None
    with ThreadPoolExecutor(max_workers=2) as pool:
        public = pool.submit(public_ready, conf["public_origin"], conf["timeout_seconds"])
        try:
            report = services()
            checks.update(service_checks(report))
            checks["market:fresh"] = market(report["services"], conf["timeout_seconds"])
            deployment = report.get("deployment")
        except (
            OSError,
            ValueError,
            KeyError,
            TypeError,
            AttributeError,
            subprocess.SubprocessError,
        ) as exc:
            checks["supervisor:process"] = result(
                "failed", "status unavailable: " + type(exc).__name__
            )
            deployment = None
            checks["market:fresh"] = result("failed", "status unavailable")
        rows = report.get("services") if isinstance(report, dict) else None
        writer = rows.get("finance-options") if isinstance(rows, dict) else None
        if not isinstance(writer, dict):
            writer = None
        if os.environ.get("FERTILE_OPTION_PROBE") == "1" or (
            writer and writer.get("state") != "disabled"
        ):
            checks["options:collection"] = option_collection(root, writer)
        if conf.get("paper_trial"):
            checks.update(paper_trial.observe(root, conf, report, now(), http_json))
            paper_trial.closed_market(checks, report, conf, http_json)
        checks["public:ready"] = public.result()
    # A request may cross the backup deadline or the recovery point age limit.
    instant = now()
    try:
        disk = os.statvfs(conf["disk_path"])
        free = disk.f_bavail * disk.f_frsize
        checks["disk:free"] = measured(
            free >= conf["disk_min_free_bytes"], f"{free} bytes free", free_bytes=free
        )
    except OSError as exc:
        checks["disk:free"] = result("failed", "filesystem unavailable: " + type(exc).__name__)
    target_unavailable = False
    try:
        latest = latest_backup(root, instant)
        age = int((instant - latest).total_seconds()) if latest else None
        checks["backup:age"] = measured(
            age is not None and 0 <= age <= conf["backup_max_age_seconds"],
            "no complete backup" if age is None else f"{age}s",
            age_seconds=age,
        )
        checks["backup:schedule"] = backup.schedule(conf, instant, latest, once)
    except (OSError, RuntimeError, ValueError) as exc:
        target_unavailable = bool(os.environ.get("FERTILE_BACKUP_WEB_ENV"))
        message = (
            "external PostgreSQL backup target unavailable"
            if target_unavailable
            else "snapshot directory unavailable"
        )
        checks.setdefault("backup:age", result("failed", message))
        checks["backup:schedule"] = result("failed", message + ": " + type(exc).__name__)
        if not once:
            backup.local.poll(instant)
    checks.update(backup.remote.observe(conf, instant, once, target_unavailable=target_unavailable))
    checks["webhook:delivery"] = delivery.result
    if conf.get("paper_trial"):
        checks["webhook:delivery"] = {
            **delivery.result,
            "acknowledged": sorted(delivery.acknowledged),
        }
    checks["healthwatch:runtime"] = result("ok", "sample recorded")
    return checks, deployment


def account_checks(port, timeout):
    """Read only the internal loopback projection. No balances, aliases or paths in results."""
    failure = {
        "accounts:fresh": result("failed", "account view unavailable"),
        "accounts:reconciliation": result("failed", "account checks unavailable"),
    }
    try:
        port = int(port)
        if not 0 < port < 65536:
            return failure
        status, body = http_json(f"http://127.0.0.1:{port}/api/v1/accounts", timeout, local=True)
        if status != 200 or not isinstance(body, dict) or body.get("state") != "available":
            return failure
        accounts = body["accounts"]
        if not isinstance(accounts, list) or not 1 <= len(accounts) <= 24:
            return failure
        ready = sum(row["state"] == "ready" for row in accounts)
        mismatches = {
            "paper_pending",
            "paper_fee_missing",
            "paper_holdings",
            "paper_fill_mismatch",
            "paper_ledger",
            "position_mismatch",
            "inventory_gap",
        }
        bad = 0
        observed = 0
        reconciled = 0
        confirmed = 0
        latest = 0
        for row in accounts:
            if row.get("mode") in {"live", "paper"} and row["state"] == "ready":
                latest = max(latest, row.get("as_of_ms") or 0)
            problems = bool(mismatches.intersection(row["issues"]) or row["differences"])
            rec = row.get("reconciliation")
            if rec is not None:
                problems |= rec["orders"] != rec["confirmed"] or rec["position_differences"] != 0
                observed += rec["orders"]
                confirmed += rec["confirmed"]
                reconciled += 1
            bad += int(problems)
        return {
            "accounts:fresh": measured(
                ready == len(accounts),
                "current account snapshots",
                ready=ready,
                accounts=len(accounts),
                latest_ms=latest,
            ),
            "accounts:reconciliation": measured(
                not bad and ready == len(accounts),
                "ledger exceptions"
                if bad or ready != len(accounts)
                else "no detected ledger conflicts",
                discrepancies=bad,
                orders=observed,
                confirmed=confirmed,
                reconciled=reconciled,
            ),
        }
    except (OSError, ValueError, KeyError, TypeError, AttributeError):
        return failure


def diagnostic_sample(root, conf, checks, instant, started):
    """Isolate the optional recorder from fail-closed trading and other probes."""
    try:
        from diagnostic_events import load, record_checks, finance_evidence
        from diagnostics import health, local
        from runtime_root import read_settings

        settings = read_settings(root / "config/runtime.env")
        for key in (
            "FERTILE_DATA_ROOT",
            "FERTILE_MARKET_SOURCE",
            "FERTILE_RUN_MODE",
            "FERTILE_LOG_REMOTE",
            "FERTILE_ENABLE_ACCOUNTS",
            "FINANCE_API_PORT",
        ):
            if key in os.environ:
                settings[key] = os.environ[key]
        if "FERTILE_LOG_PROBE" in os.environ:
            settings["FERTILE_LOG_REMOTE"] = (
                "configured" if os.environ["FERTILE_LOG_PROBE"] == "1" else ""
            )
        if "FERTILE_ACCOUNTS_PROBE" in os.environ:
            settings["FERTILE_ENABLE_ACCOUNTS"] = os.environ["FERTILE_ACCOUNTS_PROBE"]
        # A managed writer starts empty. Probe it as soon as the first
        # verified channel is published, without waiting for a restart.
        if channels := os.environ.get("FERTILE_ACCOUNTS_CHANNELS"):
            if not os.path.lexists(channels):
                settings["FERTILE_ENABLE_ACCOUNTS"] = "0"
        options = load(root, settings)
        if options.accounts:
            checks.update(
                account_checks(settings.get("FINANCE_API_PORT", "8081"), conf["timeout_seconds"])
            )
        if options.enabled:
            at = int(instant.timestamp() * 1000)
            healthy = health(options, at)
            status = (local(options.directory / "archive/status.json") or {}) if healthy else {}
            checks["diagnostics:sync"] = measured(
                healthy,
                "diagnostic archive current"
                if healthy
                else "check diagnostic worker, age and pending files",
                encrypted_remote=bool(options.remote),
                verified_ms=status.get("last_verified_ms"),
                mode=options.mode,
            )
            if options.mode != "normal":
                account_start = None
                decision_start = None
                minute = conf.get("paper_input") == "minute"
                if options.accounts:
                    last = checks["accounts:fresh"].get("latest_ms") or 0
                    # Poll intervals range from 30 s to 1 h. Use the observed
                    # balance cutoff and a short grace for the publishing race.
                    account_start = max(at - 2 * 3600000, min(at - 300000, last - 60000))
                if conf.get("paper_trial") and checks.get("paper:input", {}).get("state") in (
                    "ok",
                    "failed",
                ):
                    radar = checks.get("paper:radar", {})
                    if minute and radar.get("regular") is True:
                        decision_start = at - 300000
                    elif not minute and (close := radar.get("close")):
                        local_time = instant.astimezone(paper_trial.NY)
                        decision_start = (
                            int(
                                local_time.replace(
                                    hour=close // 60, minute=close % 60, second=0, microsecond=0
                                ).timestamp()
                            )
                            * 1000
                        )
                evidence = finance_evidence(
                    options,
                    at,
                    decision_start=decision_start,
                    minute=minute,
                    account_start=account_start,
                    reconcile=bool(checks.get("accounts:reconciliation", {}).get("reconciled")),
                )
                if evidence is not None:
                    ok = evidence.pop("complete")
                    if not ok and at - status.get("enabled_since_ms", 0) < 120000:
                        checks["diagnostics:finance"] = result(
                            "skipped", "diagnostics warming up", warming=True, **evidence
                        )
                    else:
                        checks["diagnostics:finance"] = measured(
                            ok,
                            "producer evidence current"
                            if ok
                            else "missing recent account or Paper evidence",
                            **evidence,
                        )
                else:
                    checks["diagnostics:finance"] = result(
                        "skipped", "outside required activity window", paper_required=False
                    )
            elapsed = max(0, int((time.monotonic() - started) * 1_000_000))
            record_checks(options, checks, at, elapsed)
            checks["diagnostics:recording"] = result("ok", "diagnostic sample recorded")
    except Exception:
        checks["diagnostics:recording"] = result(
            "failed", "diagnostic configuration or write failure"
        )


def run(root, conf, once=False):
    stop = threading.Event()
    for signum in (signal.SIGTERM, signal.SIGINT):
        signal.signal(signum, lambda *_: stop.set())
    for directory in ("run", "logs/alerts", "logs/healthwatch"):
        (root / directory).mkdir(parents=True, exist_ok=True)
    with (root / "run/healthwatch.lock").open("a") as lock, closing(Backup(root)) as backup:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        samples = root / "logs/healthwatch/samples.jsonl"
        prepare_journal(samples)
        alerts = Alerts(root / "logs/alerts/alerts.jsonl")
        delivery = Delivery(root, alerts.path)
        delivery.drain(root, conf["timeout_seconds"])
        while not stop.is_set():
            start = time.monotonic()
            try:
                checks, deployment = observe(root, conf, backup, delivery, once)
            except Exception as exc:
                deployment = None
                checks = {
                    "healthwatch:runtime": result(
                        "failed", "sampling exception: " + type(exc).__name__
                    )
                }
                print(checks["healthwatch:runtime"]["detail"], file=sys.stderr, flush=True)
            instant = now()
            diagnostic_sample(root, conf, checks, instant, start)
            record = {
                "timestamp": iso(instant),
                "interval_seconds": conf["interval_seconds"],
                "checks": checks,
                **deployment_identity(deployment),
            }
            append_records(samples, [record])
            alerts.notify(instant, checks)
            delivery.drain(root, conf["timeout_seconds"])
            if once:
                print(json.dumps(record, ensure_ascii=False))
                return
            stop.wait(max(0, conf["interval_seconds"] - (time.monotonic() - start)))


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument(
        "--once", action="store_true", help="sample and record once; skip scheduled backup"
    )
    args = parser.parse_args()
    root = resolve_root()
    if not root.is_absolute() or not root.is_dir():
        parser.error("FERTILE_ROOT must be an existing absolute directory")
    run(root, settings(root), args.once)
