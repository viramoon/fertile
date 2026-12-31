"""Bounded host jobs using the verified release's research/market runtime."""

from contextlib import closing
from dataclasses import asdict, is_dataclass
from datetime import date, datetime, timedelta
import json
import sqlite3
import hashlib
from importlib import import_module
import os
from pathlib import Path
import re
import stat
import subprocess
import sys
from tempfile import TemporaryDirectory
from zoneinfo import ZoneInfo

HERE = Path(__file__).resolve()
sys.path.insert(0, str(HERE.parent))
if __name__ == "__main__":
    base = HERE.parents[1] if (HERE.parents[1] / ".git").exists() else HERE.parents[2]
    sys.path.insert(0, str(base / "finance/python"))
from host_config import Config, check, private_dir, read, sync, write
from production_policy import PROJECTIONS, clear_projection, current, encode

COORDINATOR = "fertile_finance.runtime.research.drive_colab"
# Only these sources moved. Do not infer a folder from prefixes or Drive listings.
FUNDAMENTALS_SOURCES = frozenset(
    {
        "earnings_archive_analyst_counts",
        "earnings_archive_surprise_pct",
        "earnings_github",
        "earnings_nasdaq",
        "earnings_nasdaq_unpaired_actuals",
        "eps_archive",
        "nasdaq",
        "nasdaq_fields",
        "sec_eps",
        "sec_facts",
        "sec_filings",
        "sec_issuers",
    }
)


def has_coordinator(release):
    entry = release / "finance/python" / COORDINATOR.replace(".", "/")
    # Mirror Python's package-before-module resolution, without executing any
    # optional code in the console process.
    for candidate in (entry / "__init__.py", entry.with_suffix(".py")):
        if os.path.lexists(candidate):
            return candidate.is_file() and candidate.resolve() == candidate
    return False


def colab_environment(root, cfg):
    """Only an administrator-provisioned tool directory, never a command from a task."""
    tools = root / "tools/colab"
    env = tools / cfg["colab_env"]
    home = env / "home"
    cli = env / "bin/colab"
    check(env.parent == tools and ":" not in str(env) and cli.resolve() == cli, "colab")
    for path in (tools, env, env / "bin", home):
        info = path.lstat()
        check(
            stat.S_ISDIR(info.st_mode)
            and info.st_uid == os.getuid()
            and not info.st_mode & (0o077 if path in (env, home) else 0o022),
            "colab",
        )
    info = cli.lstat()
    check(
        stat.S_ISREG(info.st_mode)
        and info.st_nlink == 1
        and info.st_uid == os.getuid()
        and not info.st_mode & 0o022
        and os.access(cli, os.X_OK),
        "colab",
    )
    return dict(PATH=f"{env}/bin:/usr/bin:/bin", HOME=str(home), LANG="C.UTF-8")


def drive_colab(root):
    """Invoke only the local release. Finance owns lease recovery and receipt delivery."""
    config = Config(root)
    cfg = current(config)
    check(cfg["drive_colab_enabled"] and cfg["approved_research_data"], "research_grant")
    env = colab_environment(root, cfg)
    check(Path.cwd() == Path(env["HOME"]), "colab")
    check(all(os.environ.get(k) == v for k, v in env.items()), "colab")
    os.environ.clear()
    os.environ.update(env)
    private = private_dir(config.directory / "production")
    control = private_dir(root / "data/research")
    api = import_module(COORDINATOR)
    enrolled = os.path.lexists(root / "data/research-dispatcher/admission-v1") or os.path.lexists(
        control / "drive-colab/admission-v1.id"
    )
    # Never start the former polling CLI from a release predating the cutover.
    if enrolled or not hasattr(api.Controller, "drain"):
        from research_routing import run_drive

        return run_drive(root, api, private, cfg, enrolled=enrolled)
    args = [
        "--root",
        control,
        "--data-root",
        root / "data",
        "--drive-config",
        private / "research.conf",
        "--history-config",
        private / "history.json",
        "--health",
        root / "run/production/backfill.json",
        "--colab-account-sha256",
        cfg["colab_account_sha256"],
        "--approved-research-data",
        "--follow",
    ]
    if cfg["archive_theta"]:
        args.extend(["--options-config", private / "options.json"])
    if cfg["market_requests_enabled"]:
        args.extend(["--market-inbox-config", private / "research-snapshot.json"])
    return api.main(list(map(str, args)))


def vx_expirations(today, session):
    """CFE monthly VX candidates. The broker still has to qualify each contract."""
    result = {}
    for offset in range(-23, 11):
        y, m = divmod(today.year * 12 + today.month - 1 + offset + 1, 12)
        first = date(y, m + 1, 1)
        friday = first + timedelta(days=14 + (4 - first.weekday()) % 7)
        expiry = friday - timedelta(days=30)
        if not session(friday) or not session(expiry):
            expiry -= timedelta(days=1)
            while not session(expiry):
                expiry -= timedelta(days=1)
        if expiry < today - timedelta(days=730) or expiry > today + timedelta(days=270):
            continue
        result["VX-" + expiry.strftime("%Y%m%d")] = str(
            max(date(2007, 1, 3), expiry - timedelta(days=275))
        )
    return result


def contracts(root):
    get_calendar = import_module("exchange_calendars").get_calendar

    today = datetime.now(ZoneInfo("America/New_York")).date()
    calendar = get_calendar(
        "XNYS", start=str(today - timedelta(days=1100)), end=str(today + timedelta(days=500))
    )
    values = vx_expirations(today, lambda day: calendar.is_session(str(day)))
    write(root / "run/production/vx.json", encode(values))


def project_watermarks(root, kind, path, products=None):
    """One SQLite read transaction, one atomic replacement, no raw data or cache keys."""
    from production_status import _connect_readonly

    base = root / "data/finance-state"
    check(base.resolve() == base, "unsafe")
    base.mkdir(mode=0o700, exist_ok=True)
    check(base.stat().st_uid == os.getuid() and not base.stat().st_mode & 0o022, "unsafe")
    target = base / PROJECTIONS[kind][0]
    directory = private_dir(target.parent)
    with TemporaryDirectory(dir=directory) as tmp, closing(_connect_readonly(path)) as source:
        source.set_progress_handler(None, 0)
        source.execute("BEGIN")
        tables = {
            row[0] for row in source.execute("SELECT name FROM sqlite_master WHERE type='table'")
        }
        stage = Path(tmp) / "projection"
        stage.touch(mode=0o600)
        with closing(sqlite3.connect(stage)) as db, db:
            if kind == "macro":
                check("events" in tables)
                db.execute("CREATE TABLE events(available INTEGER,recorded INTEGER)")
                db.executemany(
                    "INSERT INTO events VALUES(?,?)",
                    source.execute("SELECT available,recorded FROM events"),
                )
                db.execute("CREATE TABLE quarantine_receipts(present INTEGER)")
                if "quarantine_receipts" in tables:
                    db.executemany(
                        "INSERT INTO quarantine_receipts VALUES(?)",
                        source.execute("SELECT 1 FROM quarantine_receipts"),
                    )
            else:
                check("publish_watermarks" in tables)
                db.execute("""CREATE TABLE publish_watermarks(
                    kind TEXT,object_id TEXT,visibility_partition TEXT,manifest_digest TEXT,
                    updated_at_ns INTEGER,max_first_available_ts_ns INTEGER,
                    PRIMARY KEY(kind,object_id)) WITHOUT ROWID""")
                db.execute("""CREATE TABLE published_sessions(
                    kind TEXT,object_id TEXT,manifest_digest TEXT,symbol TEXT,day TEXT,
                    PRIMARY KEY(kind,object_id,symbol,day)) WITHOUT ROWID""")
                if products is None:
                    raise ValueError("Missing snapshot products")
                for product, object_id in products.items():
                    row = source.execute(
                        """SELECT kind,object_id,visibility_partition,manifest_digest,
                           updated_at_ns,max_first_available_ts_ns FROM publish_watermarks
                           WHERE kind=? AND object_id=? AND visibility_partition='dev'
                           AND object_id NOT LIKE 'feeds/%'""",
                        (product, object_id),
                    ).fetchone()
                    if not row:
                        continue
                    db.execute("INSERT INTO publish_watermarks VALUES(?,?,?,?,?,?)", row)
                    if "published_sessions" in tables:
                        db.executemany(
                            "INSERT INTO published_sessions VALUES(?,?,?,?,?)",
                            source.execute(
                                """SELECT kind,object_id,manifest_digest,symbol,day
                                FROM published_sessions WHERE kind=? AND object_id=? AND manifest_digest=?""",
                                (product, object_id, row[3]),
                            ),
                        )
        with stage.open("rb") as file:
            os.fsync(file.fileno())
        os.replace(stage, target)
        sync(directory)


def macro(root):
    try:
        _macro_checkpoint(root)
    except Exception:
        # Failed or pending recovery must not leave an unconfirmed head visible.
        clear_projection(root, "macro")
        raise


def _macro_checkpoint(root):
    MacroArchive = import_module("fertile_finance.data_layer.macro_archive").MacroArchive
    from production_status import coverage, EVENTS

    work = private_dir(root / "run/production")
    secrets = root / "secrets"
    archive = MacroArchive(secrets / "production/macro.json")
    alias = "events"
    source = archive.source(alias)
    status = archive.resume(alias)
    check(status["status"] != "pending")
    repo = archive._open(alias)
    # Inbox is restricted to immutable, digest-named evidence for this licensed
    # source. Neither executable instructions nor destinations come from Drive.
    folders = ("setup:macro/" + source,)
    if source in FUNDAMENTALS_SOURCES:
        folders = ("setup:fundamentals/" + source, *folders)

    def drive(*args):
        return subprocess.run(
            [
                "/usr/bin/rclone",
                "--config",
                secrets / "setup-rclone.conf",
                "--drive-skip-shortcuts",
                "--retries",
                "1",
                "--low-level-retries",
                "1",
                "--timeout",
                "45s",
                "--contimeout",
                "10s",
                *args,
            ],
            timeout=600,
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
            check=True,
        )

    folder = folders[0]
    for folder in folders:
        try:
            feed = drive(
                "lsf", folder, "--files-only", "--max-depth", "1", "--include", "/*.zip"
            ).stdout
            break
        except subprocess.CalledProcessError as exc:
            # Only rclone's directory-not-found status permits legacy fallback.
            # Empty folders, stale markers, download failures and access errors do not.
            if exc.returncode != 3:
                raise
    else:
        feed = b""
    check(len(feed) <= 4 * 1024**2)
    done = private_dir(repo.root / "inbox")
    for name in sorted(feed.decode().splitlines()):
        check(re.fullmatch("[0-9a-f]{64}\\.zip", name))
        key = name[:-4]
        marker = done / key
        if marker.exists() and read(marker) == b"published":
            continue
        with TemporaryDirectory(dir=work) as tmp:
            path = Path(tmp) / "seed.zip"
            drive(
                "copyto",
                folder + "/" + name,
                path,
                "--max-transfer",
                "512M",
                "--cutoff-mode",
                "hard",
            )
            with path.open("rb") as stream:
                check(hashlib.file_digest(stream, "sha256").hexdigest() == key)
            staged = archive.import_seed(alias, path, archive_sha256=key)
            # resume() already checked both replicas. A previous successful
            # commit may have been interrupted immediately before this marker.
            if staged["status"] != "unchanged":
                check(archive.publish(alias)["status"] != "pending")
            write(marker, b"published")
        break
    head = repo.active()
    if not head:
        clear_projection(root, "macro")
        return
    path = repo.index(head)
    summary = coverage("macro", path, EVENTS)
    project_watermarks(root, "macro", path)
    write(work / "events.json", encode(summary))


def _rfc3339_utc_now() -> str:
    return datetime.now(ZoneInfo("UTC")).strftime("%Y-%m-%dT%H:%M:%SZ")


def ledger_rows(path, product, private, policy, now, extract, diagnostics, **options):
    """Reconstruct released inputs in a private projection, never in the recorder."""
    from production_status import _connect_readonly

    minute = product == "ibkr"
    alias, channel = ("ib-bars", "bars.1m") if minute else ("theta-tape", "option.trade_quote")
    tables = (
        ("jobs", "handoff")
        if minute
        else ("prints", "print_conflicts", "tape_days", "tape_minutes", "tape_series")
    )
    with TemporaryDirectory(dir=private) as temp, closing(_connect_readonly(path)) as source:
        target = Path(temp) / "projection.sqlite"
        source.set_progress_handler(None, 0)  # Batch job, not a four-second UI query.
        source.execute("BEGIN")
        existing = {
            r[0] for r in source.execute("SELECT name FROM sqlite_master WHERE type='table'")
        }
        owner = ("handoff", "ib_license") if minute else ("tape_owner", "license")
        if owner[0] in existing and any(
            c[1] == owner[1] for c in source.execute(f"PRAGMA table_info({owner[0]})")
        ):
            grant = source.execute(f"SELECT {owner[1]} FROM {owner[0]} WHERE id=1").fetchone()
            if not grant or grant[0] != policy.license_id:
                diagnostics.append(dict(reason="owner_license"))
                return []
        with closing(sqlite3.connect(target)) as db, db:
            # Pin hot rows, seal state, and the release markers to one SQLite snapshot.
            for table in tables:
                if table not in existing:
                    continue
                rows = source.execute(f"SELECT * FROM {table}")
                fields = [c[0] for c in rows.description]
                check(all(re.fullmatch("[a-zA-Z_][a-zA-Z_0-9]*", f) for f in fields))
                db.execute(f"CREATE TABLE {table} ({','.join(fields)})")
                db.executemany(
                    f"INSERT INTO {table} VALUES ({','.join('?' for f in fields)})", rows
                )
            source.rollback()
            if minute:
                check(
                    not db.execute("SELECT 1 FROM jobs WHERE source!='ibkr' LIMIT 1").fetchone(),
                    "license",
                )
                fields = {c[1] for c in db.execute("PRAGMA table_info(jobs)")}
                if "asset" in fields:
                    db.execute(
                        "DELETE FROM jobs WHERE asset IS NULL OR asset NOT IN ('stock','etf')"
                    )
                released = (
                    db.execute(
                        """SELECT day,symbol,venue,archive,actual FROM jobs WHERE bars IS NULL AND
                    (state='complete' OR (state='sparse' AND cause IN ('settled_sparse','no_trade_confirmed')))"""
                    ).fetchall()
                    if "archive" in fields
                    else []
                )
            else:
                db.execute("CREATE INDEX lookup ON prints(day,symbol)")
                db.execute("CREATE INDEX conflicts ON print_conflicts(day,symbol)")
                if "tape_minutes" in existing:
                    db.execute("CREATE INDEX minutes ON tape_minutes(day,root,minute)")
                released = (
                    db.execute(
                        """SELECT day,symbol,NULL,archive,trades FROM tape_series s JOIN tape_days USING(day)
                    WHERE active=0 AND trades>0 AND NOT EXISTS
                    (SELECT 1 FROM prints p WHERE p.day=s.day AND p.symbol=s.symbol)"""
                    ).fetchall()
                    if "tape_series" in existing
                    else []
                )
            if released:
                cfg = private / "history.json"
                if not cfg.is_file():
                    diagnostics.append(dict(reason="missing_history"))
                    return []
                module = import_module("fertile_finance.data_layer.history_archive")
                history = module.History(cfg)
                entry = history.series.get(alias)
                if not entry or (entry.license, entry.channel, entry.source, entry.basis) != (
                    policy.license_id,
                    channel,
                    product,
                    "split_adjusted" if minute else "native",
                ):
                    diagnostics.append(dict(reason="archive_license"))
                    return []
                for day, symbol, venue, marker, expected in released:
                    try:
                        when = date.fromisoformat(day)
                        key = symbol + "." + venue if minute else symbol
                        (part,) = history.window(alias, key, when, when)
                        history.verify_copies(part, marker)
                        with history.lease(part, as_of=now) as (file, receipt):
                            if marker != f"{part.key}:{receipt.sha256}":
                                raise ValueError("receipt mismatch")
                            frames = module.frames(file, receipt.rows)
                            if minute:
                                archive = import_module("fertile_finance.data_layer.ingest_archive")
                                bars, _ = archive.decode_session_frames(frames)
                                if len(bars) != expected:
                                    raise ValueError("incomplete minute partition")
                                db.execute(
                                    "UPDATE jobs SET bars=? WHERE day=? AND symbol=?",
                                    (json.dumps(bars), day, symbol),
                                )
                            else:
                                if receipt.rows != expected:
                                    raise ValueError("incomplete tape partition")
                                for raw in frames:
                                    restore_print(db, json.loads(raw), day, symbol)
                    except (ValueError, FileNotFoundError, KeyError, TypeError) as exc:
                        # Each legacy object is cumulative. Never replace it with a partial version.
                        diagnostics.append(
                            dict(
                                reason="archive_gap",
                                day=day,
                                symbol=symbol,
                                error=type(exc).__name__,
                            )
                        )
                        return []
        return extract(target, **options)


def restore_print(db, frame, day, symbol):
    """Invert the raw tape archive representation, preserving stream and quote clocks."""
    payload = frame["payload"]
    if frame["instrument_id"] != symbol:
        raise ValueError("unexpected archive instrument")
    payload["size"] = int(payload["size"])
    ms = payload["ms_of_day"]
    quote = None
    if payload["quote_status"] in ("paired", "incomplete"):
        delta = int(frame["exchange_ts"]) - int(payload["quote_ts"])
        if delta < 0 or delta % 1_000_000:
            raise ValueError("invalid quote time")
        quote = {k: v for k, v in payload.items() if k.startswith(("bid", "ask", "quote_order"))}
        quote["ms_of_day"] = ms - delta // 1_000_000
        for key in ("bid_size", "ask_size"):
            if quote.get(key) is not None:
                quote[key] = int(quote[key])
    elif payload["quote_status"] != "missing":
        raise ValueError("invalid quote status")
    payload["quote"] = quote
    db.execute(
        """INSERT INTO prints(day,symbol,ms,contract,seq,exchange,condition,received_ns,payload)
        VALUES (?,?,?,?,?,?,?,?,?)""",
        (
            day,
            symbol,
            ms,
            frame["contract"],
            payload["sequence"],
            payload["exchange"],
            payload["condition"],
            int(payload["received_ns"]),
            json.dumps(payload),
        ),
    )


def research_snapshot(root: Path) -> None:
    from importlib import import_module
    import time
    from host_config import decode

    snap_mod = import_module("fertile_finance.data_layer.research_drive_snapshot")
    obj_mod = import_module("fertile_finance.core.object_ref")
    LicensePolicy = obj_mod.LicensePolicy

    work = private_dir(root / "run/production")
    spec_path = root / "secrets/production/research-snapshot.json"
    spec = decode(read(spec_path))
    check(spec.get("schema") == "production-research-snapshot.v1")
    snap_mod.ensure_sanitized_publisher_config(spec)

    if "local_dev_dir" in spec and "local_holdout_dir" in spec:
        dev_transport = snap_mod.LocalDirectoryTransport(Path(spec["local_dev_dir"]))
        holdout_transport = snap_mod.LocalDirectoryTransport(Path(spec["local_holdout_dir"]))
    else:
        rclone_cfg = Path(spec["rclone_config"])
        dev_transport = snap_mod.RcloneScopedDriveTransport(
            spec["dev_remote"],
            spec["dev_folder_id"],
            rclone_config=rclone_cfg,
        )
        holdout_transport = snap_mod.RcloneScopedDriveTransport(
            spec["holdout_remote"],
            spec["holdout_folder_id"],
            rclone_config=rclone_cfg,
        )
    snap_mod.assert_disjoint_targets(dev_transport, holdout_transport)

    publisher = snap_mod.DriveResearchSnapshotPublisher(
        dev_transport=dev_transport,
        holdout_transport=holdout_transport,
        state_dir=Path(spec["state_dir"]),
        publisher_config=spec,
    )

    now_ns = time.time_ns()
    # Once data enters holdout, an ordinary restart or a later publication
    # must not silently declassify it. Persist the first boundary outside cache.
    boundary = spec_path.parent / "research-cutoff.json"
    if not boundary.exists():
        cutoff = spec.get("dev_cutoff_ns", now_ns - 30 * 86_400 * 10**9)
        check(type(cutoff) is int and 0 < cutoff <= now_ns)
        write(boundary, encode({"dev_cutoff_ns": cutoff}))
    cutoff = decode(read(boundary))["dev_cutoff_ns"]
    check(
        type(cutoff) is int and 0 < cutoff <= now_ns and spec.get("dev_cutoff_ns", cutoff) == cutoff
    )
    ledger_dir = root / "data/market-radar"
    sources = spec["sources"]
    check(isinstance(sources, dict))
    state_dir = private_dir(Path(spec["state_dir"]))
    watermarks_path = work / "research-snapshot-status.json"
    watermarks: dict[str, str] = {}
    products: dict[str, str] = {}

    def license_for(product):
        entry = sources[product]
        check(entry["cross_device"] is True and type(entry["hosted_colab"]) is bool)
        license_policy = LicensePolicy(
            license_id=entry["license_id"],
            cross_device=entry["cross_device"],
            hosted_colab=entry["hosted_colab"],
            display_allowed=entry["display_allowed"],
            derive_allowed=entry["derive_allowed"],
            expires_at_ns=int(entry["expires_at_ns"]),
        )
        check(license_policy.is_active(now_ns) and license_policy.derive_allowed, "license")
        return license_policy

    if (root / "secrets/contract-archive.json").is_file():
        # This optional path consumes only preexisting verified archives. It does not
        # register IB equity snapshots or change any grant in references-only mode.
        import sqlite3
        from production_contracts import project

        try:
            status = project(Config(root), dev_transport, holdout_transport, cutoff, state_dir)
        except (ImportError, OSError, ValueError, KeyError, TypeError, RuntimeError, sqlite3.Error):
            status = {"at": now_ns, "reason": "archive_unverified", "datasets": {}}
        write(work / "contract-status.json", encode(status))

    if "market_requests" in spec:
        # One snapshot writer serializes index updates and holdout assignment.
        from production_market_requests import tick

        tick(root, spec, publisher, cutoff, license_for)

    def publish(product, kind, object_id, rows, *, stamp=None, binding=None, **options):
        if not rows:
            return
        entry = sources[product]
        license_policy = license_for(product)
        # Never reuse a version for changed data. Unchanged input does not
        # create new immutable manifests or advance the observed publication time.
        digest = hashlib.sha256(
            encode(
                [
                    kind,
                    object_id,
                    *([options["frequency"]] if product == "ibkr" else []),
                    entry,
                    cutoff,
                    dev_transport.target_identity(),
                    holdout_transport.target_identity(),
                ]
            )
        )
        for row in rows:
            record = asdict(row) if is_dataclass(row) and not isinstance(row, type) else row
            digest.update(json.dumps(record, sort_keys=True, default=str).encode("utf-8"))
            digest.update(b"\n")
        stamp = stamp or state_dir / f"{product}-published.json"
        previous = decode(read(stamp)) if stamp.exists() else {}
        if previous.get("input") != digest.hexdigest():
            result = publisher.publish_dataset(
                kind=kind,
                object_id=object_id,
                version=f"1.0.0-{now_ns}",
                source=entry.get("source", product),
                license_policy=license_policy,
                dev_cutoff_ns=cutoff,
                rows=rows,
                export_target="hosted_colab"
                if entry["hosted_colab"]
                else "research_node_cross_device",
                created_at_ns=now_ns,
                **options,
            )
            previous = dict(
                input=digest.hexdigest(),
                binding=binding,
                published_at=_rfc3339_utc_now() if result.dev_manifest else None,
            )
            write(stamp, encode(previous))
        published_at = previous.get("published_at")
        if isinstance(published_at, str):
            watermarks[product] = published_at
            if product in ("ibkr", "thetadata", "macro"):
                products[kind] = object_id

    for product, name, kind, object_id, extract in (
        (
            "ibkr",
            "minutes-v1.sqlite",
            "dataset_bars",
            "ibkr/us_equities_1m",
            snap_mod.extract_minutes_ledger_bars,
        ),
        (
            "thetadata",
            "tape-v1.sqlite",
            "dataset_options",
            "thetadata/options_prints",
            snap_mod.extract_options_ledger_rows,
        ),
    ):
        path = ledger_dir / name
        if product == "ibkr" and sources.get(product, {}).get("references_only"):
            # Reference-only access is never permission to publish an IB equity tape.
            continue
        if product not in sources or not path.is_file():
            continue
        audit = []
        policy = license_for(product)
        options = {}
        if product == "thetadata":
            settings = spec_path.parent / "options.json"
            cfg = decode(read(settings)) if settings.exists() else {}
            check(cfg.get("license", policy.license_id) == policy.license_id, "license")
            # The pinned extractor predates per-root settings. Never discard an explicit grant.
            import inspect

            if "catalog" in inspect.signature(extract).parameters:
                options.update(catalog=ledger_dir / "contracts.sqlite", audit=audit)
            elif "multipliers" in inspect.signature(extract).parameters:
                options.update(multipliers=cfg.get("multipliers", {}), audit=audit)
            else:
                check(not cfg.get("multipliers"), "version")
        rows = ledger_rows(
            path, product, spec_path.parent, policy, now_ns, extract, audit, **options
        )
        write(state_dir / f"{product}-audit.json", encode(audit))
        publish(
            product, kind, object_id, rows, **({"frequency": "1m"} if product == "ibkr" else {})
        )
        if product == "thetadata" and product in watermarks:
            watermarks["flow"] = watermarks["theta"] = watermarks.pop(product)

    macro_cfg_path = root / "secrets/production/macro.json"
    if "macro" in sources and macro_cfg_path.is_file():
        archive = import_module("fertile_finance.data_layer.macro_archive").MacroArchive(
            macro_cfg_path
        )
        if archive.resume("events").get("status") != "pending" and archive._open("events").active():
            events = archive.read("events", cutoff_ns=str(now_ns), visibility="recorded")
            audit = []
            records = snap_mod.extract_macro_archive_records(events, audit=audit)
            write(state_dir / "macro-audit.json", encode(audit))
            publish(
                "macro",
                "dataset_macro",
                f"macro/{sources['macro']['source']}",
                records,
            )

    if "databento" in sources:
        from production_market import publication_binding, publish_minutes

        binding = publication_binding(
            sources["databento"],
            cutoff,
            dev_transport.target_identity(),
            holdout_transport.target_identity(),
        )
        publish_minutes(
            spec_path.parent,
            ledger_dir,
            state_dir,
            license_for("databento"),
            now_ns,
            binding,
            publish,
        )
        saved = state_dir / "equity-watermark.json"
        if "databento" in watermarks:
            write(saved, encode({"binding": binding, "time": watermarks["databento"]}))
        elif saved.exists():
            prior = decode(read(saved))
            if prior["binding"] == binding:
                watermarks["databento"] = prior["time"]

    project_watermarks(root, "snapshot", state_dir / "publish_watermarks.sqlite3", products)
    write(
        watermarks_path,
        encode({"products": watermarks, "updated_at": _rfc3339_utc_now()}),
    )


if __name__ == "__main__":
    try:
        os.umask(0o077)
        root = Path(os.environ["FERTILE_ROOT"])
        check(root.is_absolute() and root == root.resolve() and os.geteuid() != 0)
        if sys.argv[1] == "drive-colab":
            check(has_coordinator(base), "production")
            raise SystemExit(drive_colab(root))
        elif sys.argv[1] == "macro-feed":
            from production_macro import dispatch
            from datetime import UTC

            dispatch(root, base, sys.argv[2], now=datetime.now(UTC))
        else:
            {"vx": contracts, "macro": macro, "research-snapshot": research_snapshot}[sys.argv[1]](
                root
            )
    except Exception:
        sys.exit("production job unavailable")
