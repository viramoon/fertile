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
from host_config import Config, check, private_dir, read, write
from production_policy import current, encode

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
    """Invoke only the local release. Finance owns task locks, claims and session cleanup."""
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
    # Existing single-protocol installations keep their entry point. Once enrolled
    # either witness requires admission, even if the other tree is lost.
    if os.path.lexists(root / "data/research-dispatcher/admission-v1") or os.path.lexists(
        control / "drive-colab/admission-v1.id"
    ):
        from research_routing import run_drive

        return run_drive(root, import_module(COORDINATOR), private, cfg)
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
    return import_module(COORDINATOR).main(list(map(str, args)))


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


def macro(root):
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
    if head:
        write(work / "events.json", encode(coverage("macro", repo.index(head), EVENTS)))


def _rfc3339_utc_now() -> str:
    return datetime.now(ZoneInfo("UTC")).strftime("%Y-%m-%dT%H:%M:%SZ")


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

    if "data_only" in spec:
        # One snapshot writer serializes index updates and holdout assignment.
        from production_data_only import tick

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

    if "ibkr" in sources and (ledger_dir / "minutes-v1.sqlite").is_file():
        minutes = ledger_dir / "minutes-v1.sqlite"
        # The Finance extractor accepts complete rows from ANY broker.
        # Do not publish one-off seed imports under an IBKR entitlement.
        with closing(sqlite3.connect(f"{minutes.as_uri()}?mode=ro", uri=True)) as db:
            check(
                not db.execute(
                    "SELECT 1 FROM jobs WHERE source!='ibkr' AND bars IS NOT NULL LIMIT 1"
                ).fetchone(),
                "license",
            )
        publish(
            "ibkr",
            "dataset_bars",
            "ibkr/us_equities_1m",
            snap_mod.extract_minutes_ledger_bars(minutes),
        )

    if "thetadata" in sources and (ledger_dir / "tape-v1.sqlite").is_file():
        rows = snap_mod.extract_options_ledger_rows(ledger_dir / "tape-v1.sqlite")
        publish("thetadata", "dataset_options", "thetadata/options_prints", rows)
        if "thetadata" in watermarks:
            watermarks["flow"] = watermarks["theta"] = watermarks.pop("thetadata")

    macro_cfg_path = root / "secrets/production/macro.json"
    if "macro" in sources and macro_cfg_path.is_file():
        archive = import_module("fertile_finance.data_layer.macro_archive").MacroArchive(
            macro_cfg_path
        )
        if archive.resume("events").get("status") != "pending" and archive._open("events").active():
            events = archive.read("events", cutoff_ns=str(now_ns), visibility="recorded")
            publish(
                "macro",
                "dataset_macro",
                f"macro/{sources['macro']['source']}",
                snap_mod.extract_macro_archive_records(events),
            )

    if "databento" in sources:
        from production_market import publish_minutes

        binding = hashlib.sha256(
            encode(
                [
                    sources["databento"],
                    cutoff,
                    dev_transport.target_identity(),
                    holdout_transport.target_identity(),
                ]
            )
        ).hexdigest()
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
