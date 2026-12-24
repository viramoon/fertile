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


if __name__ == "__main__":
    try:
        os.umask(0o077)
        root = Path(os.environ["FERTILE_ROOT"])
        check(root.is_absolute() and root == root.resolve() and os.geteuid() != 0)
        {"vx": contracts, "macro": macro}[sys.argv[1]](root)
    except Exception:
        sys.exit("production job unavailable")
