"""Bounded host jobs using the verified release's research/market runtime."""

from datetime import date, datetime, timedelta
import hashlib
import os
from pathlib import Path
import re
import subprocess
import sys
from tempfile import TemporaryDirectory
from zoneinfo import ZoneInfo

HERE = Path(__file__).resolve()
sys.path.insert(0, str(HERE.parent))
if __name__ == "__main__":
    base = HERE.parents[1] if (HERE.parents[1] / ".git").exists() else HERE.parents[2]
    sys.path.insert(0, str(base / "finance/python"))
from host_config import check, private_dir, read, write
from production_policy import encode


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
    from importlib import import_module

    get_calendar = import_module("exchange_calendars").get_calendar

    today = datetime.now(ZoneInfo("America/New_York")).date()
    calendar = get_calendar(
        "XNYS", start=str(today - timedelta(days=1100)), end=str(today + timedelta(days=500))
    )
    values = vx_expirations(today, lambda day: calendar.is_session(str(day)))
    write(root / "run/production/vx.json", encode(values))


def macro(root):
    from importlib import import_module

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
    folder = "setup:macro/" + source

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

    try:
        feed = drive(
            "lsf", folder, "--files-only", "--max-depth", "1", "--include", "/*.zip"
        ).stdout
    except subprocess.CalledProcessError as exc:
        if exc.returncode != 3:
            raise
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
    default_cutoff_ns = int(spec.get("dev_cutoff_ns", max(1, now_ns - 30 * 86_400 * 10**9)))
    ledger_dir = root / "data/market-radar"
    sources = spec.get("sources", {})
    check(isinstance(sources, dict))

    watermarks_path = work / "research-snapshot-status.json"
    watermarks: dict[str, str] = {}
    if watermarks_path.exists():
        loaded = decode(read(watermarks_path))
        if isinstance(loaded.get("products"), dict):
            watermarks.update(
                {str(k): str(v) for k, v in loaded["products"].items() if isinstance(v, str)}
            )

    def _make_license(entry: dict) -> tuple[object, str]:
        hosted = bool(entry.get("hosted_colab", False))
        lic = LicensePolicy(
            license_id=str(entry["license_id"]),
            cross_device=bool(entry["cross_device"]),
            hosted_colab=hosted,
            display_allowed=bool(entry.get("display_allowed", True)),
            derive_allowed=bool(entry.get("derive_allowed", True)),
            expires_at_ns=int(entry["expires_at_ns"]),
        )
        target = "hosted_colab" if hosted else "research_node_cross_device"
        return lic, target

    if "ibkr" in sources and (ledger_dir / "minutes-v1.sqlite").is_file():
        ib_lic, ib_target = _make_license(sources["ibkr"])
        bars = snap_mod.extract_minutes_ledger_bars(ledger_dir / "minutes-v1.sqlite")
        if bars:
            publisher.publish_dataset(
                kind="dataset_bars",
                object_id="ibkr/us_equities_1m",
                version="1.0.0",
                source="ibkr",
                license_policy=ib_lic,
                dev_cutoff_ns=default_cutoff_ns,
                rows=bars,
                export_target=ib_target,
                created_at_ns=now_ns,
            )
            watermarks["ibkr"] = _rfc3339_utc_now()

    if "thetadata" in sources and (ledger_dir / "tape-v1.sqlite").is_file():
        th_lic, th_target = _make_license(sources["thetadata"])
        opt_rows = snap_mod.extract_options_ledger_rows(ledger_dir / "tape-v1.sqlite")
        if opt_rows:
            publisher.publish_dataset(
                kind="dataset_options",
                object_id="thetadata/options_prints",
                version="1.0.0",
                source="thetadata",
                license_policy=th_lic,
                dev_cutoff_ns=default_cutoff_ns,
                rows=opt_rows,
                export_target=th_target,
                created_at_ns=now_ns,
            )
            watermarks["flow"] = _rfc3339_utc_now()
            watermarks["theta"] = watermarks["flow"]

    macro_cfg_path = root / "secrets/production/macro.json"
    if "macro" in sources and macro_cfg_path.is_file():
        MacroArchive = import_module("fertile_finance.data_layer.macro_archive").MacroArchive
        m_arch = MacroArchive(macro_cfg_path)
        if m_arch.resume("events").get("status") != "pending":
            raw_events = list(m_arch.read("events", cutoff_ns=str(now_ns), visibility="public"))
            macro_rows = snap_mod.extract_macro_archive_records(raw_events)
            if macro_rows:
                mc_lic, mc_target = _make_license(sources["macro"])
                publisher.publish_dataset(
                    kind="dataset_macro",
                    object_id=f"macro/{sources['macro'].get('source', 'events')}",
                    version="1.0.0",
                    source=str(sources["macro"].get("source", "macro")),
                    license_policy=mc_lic,
                    dev_cutoff_ns=default_cutoff_ns,
                    rows=macro_rows,
                    export_target=mc_target,
                    created_at_ns=now_ns,
                )
                watermarks["macro"] = _rfc3339_utc_now()

    write(
        watermarks_path,
        encode({"products": watermarks, "updated_at": _rfc3339_utc_now()}),
    )


if __name__ == "__main__":
    try:
        os.umask(0o077)
        root = Path(os.environ["FERTILE_ROOT"])
        check(root.is_absolute() and root == root.resolve() and os.geteuid() != 0)
        {"vx": contracts, "macro": macro, "research-snapshot": research_snapshot}[sys.argv[1]](root)
    except Exception:
        sys.exit("production job unavailable")
