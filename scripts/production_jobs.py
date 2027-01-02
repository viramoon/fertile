"""Bounded host jobs using the verified release's research/market runtime."""

from contextlib import closing
import csv
from dataclasses import asdict, is_dataclass
from datetime import date, datetime, timedelta
import hashlib
from importlib import import_module
from io import StringIO
import json
import os
from pathlib import Path
import re
import sqlite3
import stat
import struct
import subprocess
import sys
from tempfile import TemporaryDirectory
from zipfile import ZIP_DEFLATED, ZIP_STORED, BadZipFile, ZipFile
import zlib
from zoneinfo import ZoneInfo

HERE = Path(__file__).resolve()
sys.path.insert(0, str(HERE.parent))
if __name__ == "__main__":
    base = HERE.parents[1] if (HERE.parents[1] / ".git").exists() else HERE.parents[2]
    sys.path.insert(0, str(base / "finance/python"))
from host_config import (
    Config,
    Refused,
    check,
    decode,
    drive_write_blocked,
    private_dir,
    read,
    sync,
    unique,
    write,
)
from production_policy import (
    AUTO_MACRO_SOURCE,
    FUNDAMENTALS_SOURCES,
    INTENT_FILES,
    MACRO_SOURCES,
    PROJECTIONS,
    SUPPORTED_DRIVE_SOURCES,
    TOKEN as SOURCE_TOKEN,
    clear_projection,
    current,
    encode,
)

COORDINATOR = "fertile_finance.runtime.research.drive_colab"
_SEED_SIDECARS = frozenset(
    {"manifest.json", "sources.csv", "checks/macro-replay.json", "README.md"}
)
_SAFE_LABEL = re.compile(r"[A-Za-z0-9_.-]{1,64}")
_PERMISSION_PATTERNS = re.compile(
    r"permission|forbidden|unauthorized|access[_ -]?denied|insufficient|"
    r"invalid_grant|oauth|unauthenticated|\b40[13]\b|scope",
    re.IGNORECASE,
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
    if cfg["theta"] != "off" and cfg["archive_theta"]:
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
    sources = [path] if isinstance(path, Path) else list(path)
    check(bool(sources))
    with TemporaryDirectory(dir=directory) as tmp:
        stage = Path(tmp) / "projection"
        stage.touch(mode=0o600)
        with closing(sqlite3.connect(stage)) as db, db:
            if kind == "macro":
                db.execute("CREATE TABLE events(available INTEGER,recorded INTEGER)")
                db.execute("CREATE TABLE quarantine_receipts(present INTEGER)")
                for item in sources:
                    with closing(_connect_readonly(item)) as source:
                        source.set_progress_handler(None, 0)
                        source.execute("BEGIN")
                        tables = {
                            row[0]
                            for row in source.execute(
                                "SELECT name FROM sqlite_master WHERE type='table'"
                            )
                        }
                        check("events" in tables)
                        db.executemany(
                            "INSERT INTO events VALUES(?,?)",
                            source.execute("SELECT available,recorded FROM events"),
                        )
                        if "quarantine_receipts" in tables:
                            db.executemany(
                                "INSERT INTO quarantine_receipts VALUES(?)",
                                source.execute("SELECT 1 FROM quarantine_receipts"),
                            )
            else:
                check(len(sources) == 1)
                with closing(_connect_readonly(sources[0])) as source:
                    source.set_progress_handler(None, 0)
                    source.execute("BEGIN")
                    tables = {
                        row[0]
                        for row in source.execute(
                            "SELECT name FROM sqlite_master WHERE type='table'"
                        )
                    }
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
                    for product, object_ids in products.items():
                        targets = [object_ids] if isinstance(object_ids, str) else list(object_ids)
                        for object_id in targets:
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


class _PackageError(ValueError):
    def __init__(self, reason: str):
        self.reason = reason
        super().__init__(reason)


def _safe_label(value: str) -> str:
    cleaned = value.rstrip("/")
    if (
        _SAFE_LABEL.fullmatch(cleaned)
        and ".." not in cleaned
        and not re.fullmatch(r"D?U[0-9]+", cleaned)
    ):
        return cleaned[:32]
    return "<invalid>"


def _classify_drive_error(exc: subprocess.CalledProcessError) -> str:
    raw = exc.stderr
    text = (
        raw[:4096].decode("utf-8", errors="ignore")
        if isinstance(raw, (bytes, bytearray))
        else (raw[:4096] if isinstance(raw, str) else "")
    )
    if _PERMISSION_PATTERNS.search(text) or exc.returncode == 7:
        return "permission_denied"
    if exc.returncode == 3:
        return "directory_missing"
    return "transport_error"


def _detect_setup_root_layout(entries: set[str]) -> tuple[str, str | None, str | None]:
    intent_names = frozenset(INTENT_FILES.values())
    has_data = "data/" in entries
    has_config = "config/" in entries
    has_root_csvs = bool(entries & intent_names)
    has_legacy_data = bool(entries & {"macro/", "fundamentals/"})
    if has_data:
        if has_root_csvs:
            return "ambiguous", None, "setup_root_ambiguous"
        return "standard", "setup:data/", None
    if has_config:
        if has_root_csvs or has_legacy_data:
            return "ambiguous", None, "setup_root_ambiguous"
        return "standard", None, None
    if has_root_csvs and has_legacy_data:
        return "ambiguous", None, "setup_root_ambiguous"
    if has_root_csvs:
        return "legacy_config", None, "setup_root_config_only"
    if has_legacy_data:
        return "legacy_data", "setup:", "setup_root_data_only"
    return "standard", None, None


def _verify_seed_package(path: Path, expected_source: str, expected_sha256: str) -> None:
    """Validate digest, bounded ZIP structure, macro-seed.v1 schema and stream source without extraction."""
    check(not path.is_symlink(), "unsafe")
    path.chmod(0o600)
    fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW)
    with os.fdopen(fd, "rb") as stream:
        info = os.fstat(stream.fileno())
        check(
            stat.S_ISREG(info.st_mode)
            and info.st_nlink == 1
            and info.st_uid == os.getuid()
            and (info.st_mode & 0o077) == 0,
            "unsafe",
        )
        actual = hashlib.file_digest(stream, "sha256").hexdigest()
        if actual != expected_sha256:
            raise _PackageError("checksum_mismatch")
        if not 22 <= info.st_size <= 512 * 1024**2:
            raise _PackageError("invalid_package_type")
        stream.seek(-22, os.SEEK_END)
        try:
            magic, disk, start, local, total, length, offset, comment = struct.unpack(
                "<4s4H2LH", stream.read(22)
            )
        except struct.error:
            raise _PackageError("invalid_package_type") from None
        if (
            magic != b"PK\x05\x06"
            or disk
            or start
            or comment
            or not 1 <= local == total <= 128
            or length > 1024**2
            or offset + length != info.st_size - 22
        ):
            raise _PackageError("invalid_package_type")
        stream.seek(0)
        try:
            with ZipFile(stream) as zf:
                names: set[str] = set()
                expanded = 0
                for item in zf.infolist():
                    member = item.filename
                    expanded += item.file_size
                    limit = 1024**2 if member in _SEED_SIDECARS else 2048 * 1024**2
                    if (
                        member != item.orig_filename
                        or member in names
                        or len(member) > 160
                        or member.startswith("/")
                        or "\\" in member
                        or ".." in member.split("/")
                        or stat.S_IFMT(item.external_attr >> 16) not in (0, stat.S_IFREG)
                        or item.flag_bits & 1
                        or item.compress_type not in (ZIP_STORED, ZIP_DEFLATED)
                        or not 1 <= item.file_size <= limit
                        or item.file_size > 256 * max(1, item.compress_size)
                        or expanded > 4096 * 1024**2
                    ):
                        raise _PackageError("invalid_package_type")
                    names.add(member)
                if len(names) != total or not {"manifest.json", "sources.csv"} <= names:
                    raise _PackageError("invalid_package_type")
                manifest = decode(zf.read("manifest.json"))
                streams = manifest.get("streams")
                if (
                    set(manifest) != {"schema", "edition", "rows", "streams"}
                    or manifest.get("schema") != "macro-seed.v1"
                    or not isinstance(streams, dict)
                    or not streams
                ):
                    raise _PackageError("invalid_package_type")
                if set(streams) != {expected_source}:
                    raise _PackageError("source_conflict")
                spec = streams[expected_source]
                expected_member = f"streams/{expected_source}.jsonl"
                if (
                    not isinstance(spec, dict)
                    or spec.get("source") != expected_source
                    or spec.get("path") != expected_member
                ):
                    raise _PackageError("source_conflict")
                if expected_member not in names or names - _SEED_SIDECARS != {expected_member}:
                    raise _PackageError("invalid_package_type")
                reader = csv.reader(
                    StringIO(zf.read("sources.csv").decode("utf-8-sig"), newline=""),
                    strict=True,
                )
                header = next(reader, [])
                if header[:5] not in (
                    ["source", "package", "rows", "first_utc", "last_utc"],
                    ["source", "原包", "事件数", "首个可见UTC", "最后可见UTC"],
                ) or len(header) != len(set(header)):
                    raise _PackageError("invalid_package_type")
                csv_rows = list(reader)
                if not csv_rows:
                    raise _PackageError("invalid_package_type")
                for row in csv_rows:
                    if len(row) != len(header):
                        raise _PackageError("invalid_package_type")
                    if row[0] != expected_source:
                        raise _PackageError("source_conflict")
                stream_size = zf.getinfo(expected_member).file_size
                max_checked = None if stream_size <= 16 * 1024**2 else 64
                checked_rows = 0
                with zf.open(expected_member) as payload_stream:
                    while raw_line := payload_stream.readline(64 * 1024 + 1):
                        if len(raw_line) > 64 * 1024 or not raw_line.endswith(b"\n"):
                            raise _PackageError("invalid_package_type")
                        record = decode(raw_line)
                        if record.get("schema") != "macro.v1":
                            raise _PackageError("invalid_package_type")
                        if record.get("source") != expected_source:
                            raise _PackageError("source_conflict")
                        checked_rows += 1
                        if max_checked is not None and checked_rows >= max_checked:
                            break
                if checked_rows == 0:
                    raise _PackageError("invalid_package_type")
        except _PackageError:
            raise
        except (
            BadZipFile,
            zlib.error,
            EOFError,
            struct.error,
            UnicodeDecodeError,
            csv.Error,
            ValueError,
        ):
            raise _PackageError("invalid_package_type") from None


def _write_macro_import_status(
    work: Path,
    *,
    mode: str,
    layout: str,
    root_notice: str | None,
    state: str,
    sources: dict[str, dict],
    anomalies: list[dict],
) -> None:
    write(
        work / "macro-import-status.json",
        encode(
            dict(
                schema="macro-import-status.v1",
                checked_at=_rfc3339_utc_now(),
                mode=mode,
                layout=layout,
                root_notice=root_notice,
                state=state,
                sources=sources,
                anomalies=anomalies,
            )
        ),
    )


def _read_source_progress(repo_root: Path) -> dict:
    progress_file = repo_root / "import-progress.json"
    if not progress_file.exists():
        return {}
    try:
        data = decode(read(progress_file))
    except (OSError, ValueError):
        return {}
    result: dict = {}
    if isinstance(data.get("last_imported_sha256"), str) and re.fullmatch(
        r"[0-9a-f]{64}", data["last_imported_sha256"]
    ):
        result["last_imported_sha256"] = data["last_imported_sha256"]
    if isinstance(data.get("last_imported_at"), str):
        result["last_imported_at"] = data["last_imported_at"]
    if type(data.get("imported_count")) is int and data["imported_count"] >= 0:
        result["imported_count"] = data["imported_count"]
    return result


def _import_one_source_folder(
    *,
    drive,
    work: Path,
    archive,
    alias: str,
    source: str,
    category: str,
    folder: str,
    feed: bytes,
    legacy_fallback: bool,
    multi_source: bool,
    anomalies: list[dict],
) -> tuple[object, dict]:
    check(len(feed) <= 4 * 1024**2)
    status = archive.resume(alias)
    check(status["status"] != "pending")
    repo = archive._open(alias)
    done = private_dir(repo.root / "inbox")
    progress_file = repo.root / "import-progress.json"
    prior = _read_source_progress(repo.root)
    deduplicated = 0
    last_error: str | None = None
    imported_now = False
    candidates: list[str] = []
    for name in sorted(feed.decode().splitlines()):
        if not re.fullmatch(r"[0-9a-f]{64}\.zip", name):
            if multi_source:
                anomalies.append(
                    dict(
                        category=category,
                        source=source,
                        entry=_safe_label(name),
                        reason="invalid_package_name",
                    )
                )
                last_error = "invalid_package_name"
                continue
            raise Refused("invalid_package_name")
        candidates.append(name)
    for name in candidates:
        key = name[:-4]
        marker = done / key
        if marker.exists() and read(marker) == b"published":
            deduplicated += 1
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
            try:
                _verify_seed_package(path, source, key)
            except _PackageError as err:
                if multi_source:
                    anomalies.append(
                        dict(
                            category=category,
                            source=source,
                            package=key[:12],
                            reason=err.reason,
                        )
                    )
                    last_error = err.reason
                    continue
                raise Refused(err.reason) from None
            try:
                staged = archive.import_seed(alias, path, archive_sha256=key)
            except ValueError:
                if multi_source:
                    anomalies.append(
                        dict(
                            category=category,
                            source=source,
                            package=key[:12],
                            reason="invalid_package_type",
                        )
                    )
                    last_error = "invalid_package_type"
                    continue
                raise
            # resume() already checked both replicas. A previous successful
            # commit may have been interrupted immediately before this marker.
            if staged["status"] != "unchanged":
                check(archive.publish(alias)["status"] != "pending")
            write(marker, b"published")
            stamp = _rfc3339_utc_now()
            prior = dict(
                last_imported_sha256=key,
                last_imported_at=stamp,
                imported_count=prior.get("imported_count", 0) + 1,
            )
            write(progress_file, encode(prior))
            imported_now = True
        break
    report = dict(
        category=category,
        status="imported" if imported_now else (last_error or "no_new_packages"),
        legacy_fallback=legacy_fallback,
        deduplicated=deduplicated,
        imported_count=prior.get("imported_count", 0),
    )
    if "last_imported_sha256" in prior:
        report["last_imported_sha256"] = prior["last_imported_sha256"]
    if "last_imported_at" in prior:
        report["last_imported_at"] = prior["last_imported_at"]
    return repo, report


def _active_macro_indices(
    archive, opened_repos: dict[str, object], multi_source: bool
) -> list[Path]:
    if not multi_source:
        repo = opened_repos.get("events")
        if repo is None:
            status = archive.resume("events")
            check(status["status"] != "pending")
            repo = archive._open("events")
        head = repo.active()  # type: ignore[attr-defined]
        return [repo.index(head)] if head else []  # type: ignore[attr-defined]
    paths: list[Path] = []
    series_cfg = archive.settings["series"]
    base_dir = archive.cache / "macro-v1"
    for alias in sorted(series_cfg):
        repo = opened_repos.get(alias)
        if repo is None:
            grant = series_cfg[alias]
            identity = hashlib.sha256(
                encode(["macro.v1", grant["source"], grant["license"]])
            ).hexdigest()
            if not (base_dir / identity / "head.json").exists():
                continue
            repo = archive._open(alias)
        head = repo.active()  # type: ignore[attr-defined]
        if head:
            paths.append(repo.index(head))  # type: ignore[attr-defined]
    return paths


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
    settings = getattr(archive, "settings", None)
    series_cfg = settings.get("series", {}) if isinstance(settings, dict) else {}
    multi_source = (
        isinstance(series_cfg, dict) and bool(series_cfg) and set(series_cfg) != {"events"}
    )
    mode = "auto" if multi_source else "single"
    paused_sources: set[str] = set()
    try:
        cfg_obj = Config(root)
        if cfg_obj.production.exists():
            paused_sources = {
                str(s).strip()
                for s in current(cfg_obj).get("external_source_paused", [])
                if isinstance(s, str) and s.strip()
            }
    except Exception:
        paused_sources = set()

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
            stderr=subprocess.PIPE,
            check=True,
        )

    opened_repos: dict[str, object] = {}
    source_reports: dict[str, dict] = {}
    anomalies: list[dict] = []
    if not multi_source:
        alias = "events"
        source = archive.source(alias)
        status = archive.resume(alias)
        check(status["status"] != "pending")
        opened_repos[alias] = archive._open(alias)

    try:
        top_raw = drive("lsf", "setup:", "--max-depth", "1").stdout
    except subprocess.CalledProcessError as exc:
        reason = _classify_drive_error(exc)
        _write_macro_import_status(
            work,
            mode=mode,
            layout="unknown",
            root_notice=None,
            state=reason,
            sources=source_reports,
            anomalies=anomalies,
        )
        if reason == "directory_missing":
            indices = _active_macro_indices(archive, opened_repos, multi_source)
            if not indices:
                clear_projection(root, "macro")
                return
            project_watermarks(root, "macro", indices)
            target = root / "data/finance-state" / PROJECTIONS["macro"][0]
            write(work / "events.json", encode(coverage("macro", target, EVENTS)))
            return
        raise

    check(len(top_raw) <= 1024 * 1024)
    top_entries = set(top_raw.decode().splitlines())
    layout, data_prefix, root_notice = _detect_setup_root_layout(top_entries)

    if data_prefix is None:
        terminal_state = root_notice or "directory_missing"
        if not multi_source:
            single_source = archive.source("events")
            cat = "fundamentals" if single_source in FUNDAMENTALS_SOURCES else "macro"
            prior = _read_source_progress(opened_repos["events"].root)  # type: ignore[attr-defined]
            entry_report = dict(
                category=cat,
                status=terminal_state,
                legacy_fallback=False,
                deduplicated=0,
                imported_count=prior.get("imported_count", 0),
            )
            if "last_imported_sha256" in prior:
                entry_report["last_imported_sha256"] = prior["last_imported_sha256"]
            if "last_imported_at" in prior:
                entry_report["last_imported_at"] = prior["last_imported_at"]
            source_reports[single_source] = entry_report
        _write_macro_import_status(
            work,
            mode=mode,
            layout=layout,
            root_notice=root_notice,
            state=terminal_state,
            sources=source_reports,
            anomalies=anomalies,
        )
        indices = _active_macro_indices(archive, opened_repos, multi_source)
        if not indices:
            clear_projection(root, "macro")
            return
        project_watermarks(root, "macro", indices)
        target = root / "data/finance-state" / PROJECTIONS["macro"][0]
        write(work / "events.json", encode(coverage("macro", target, EVENTS)))
        return

    if not multi_source:
        alias = "events"
        source = archive.source(alias)
        cat = "fundamentals" if source in FUNDAMENTALS_SOURCES else "macro"
        if source in paused_sources:
            source_reports[source] = dict(
                category=cat,
                status="paused",
                legacy_fallback=False,
                deduplicated=0,
            )
            _write_macro_import_status(
                work,
                mode=mode,
                layout=layout,
                root_notice=root_notice,
                state="paused",
                sources=source_reports,
                anomalies=anomalies,
            )
        else:
            # Inbox is restricted to immutable, digest-named evidence for this licensed
            # source. Neither executable instructions nor destinations come from Drive.
            folders: tuple[str, ...] = (f"{data_prefix}macro/{source}",)
            if source in FUNDAMENTALS_SOURCES:
                folders = (f"{data_prefix}fundamentals/{source}", *folders)
            selected_folder: str | None = None
            feed = b""
            for candidate in folders:
                try:
                    feed = drive(
                        "lsf", candidate, "--files-only", "--max-depth", "1", "--include", "/*.zip"
                    ).stdout
                    selected_folder = candidate
                    break
                except subprocess.CalledProcessError as exc:
                    # Only rclone's directory-not-found status permits legacy fallback.
                    # Empty folders, stale markers, download failures and access errors do not.
                    reason = _classify_drive_error(exc)
                    if reason != "directory_missing":
                        source_reports[source] = dict(
                            category=cat,
                            status=reason,
                            legacy_fallback=False,
                            deduplicated=0,
                        )
                        _write_macro_import_status(
                            work,
                            mode=mode,
                            layout=layout,
                            root_notice=root_notice,
                            state=reason,
                            sources=source_reports,
                            anomalies=anomalies,
                        )
                        raise
            if selected_folder is None:
                prior = _read_source_progress(opened_repos[alias].root)  # type: ignore[attr-defined]
                missing_report = dict(
                    category=cat,
                    status="directory_missing",
                    legacy_fallback=False,
                    deduplicated=0,
                    imported_count=prior.get("imported_count", 0),
                )
                if "last_imported_sha256" in prior:
                    missing_report["last_imported_sha256"] = prior["last_imported_sha256"]
                if "last_imported_at" in prior:
                    missing_report["last_imported_at"] = prior["last_imported_at"]
                source_reports[source] = missing_report
                overall = "directory_missing"
            else:
                fallback_used = (
                    source in FUNDAMENTALS_SOURCES
                    and selected_folder == f"{data_prefix}macro/{source}"
                )
                try:
                    repo, report = _import_one_source_folder(
                        drive=drive,
                        work=work,
                        archive=archive,
                        alias=alias,
                        source=source,
                        category=cat,
                        folder=selected_folder,
                        feed=feed,
                        legacy_fallback=fallback_used,
                        multi_source=False,
                        anomalies=anomalies,
                    )
                except (subprocess.CalledProcessError, Refused) as exc:
                    err_state = (
                        _classify_drive_error(exc)
                        if isinstance(exc, subprocess.CalledProcessError)
                        else str(exc)
                    )
                    source_reports[source] = dict(
                        category=cat,
                        status=err_state,
                        legacy_fallback=fallback_used,
                        deduplicated=0,
                    )
                    _write_macro_import_status(
                        work,
                        mode=mode,
                        layout=layout,
                        root_notice=root_notice,
                        state=err_state,
                        sources=source_reports,
                        anomalies=anomalies,
                    )
                    raise
                opened_repos[alias] = repo
                source_reports[source] = report
                overall = str(report["status"])
            _write_macro_import_status(
                work,
                mode=mode,
                layout=layout,
                root_notice=root_notice,
                state=overall,
                sources=source_reports,
                anomalies=anomalies,
            )
    else:
        allowed = set(series_cfg)
        category_Listing: dict[str, list[str] | None] = {}
        for cat in ("fundamentals", "macro"):
            parent = f"{data_prefix}{cat}"
            try:
                raw_cat = drive("lsf", parent, "--max-depth", "1").stdout
                check(len(raw_cat) <= 1024 * 1024)
                category_Listing[cat] = sorted(raw_cat.decode().splitlines())
            except subprocess.CalledProcessError as exc:
                reason = _classify_drive_error(exc)
                if reason != "directory_missing":
                    _write_macro_import_status(
                        work,
                        mode=mode,
                        layout=layout,
                        root_notice=root_notice,
                        state=reason,
                        sources=source_reports,
                        anomalies=anomalies,
                    )
                    raise
                category_Listing[cat] = None

        discovered: list[tuple[str, str, str, bool]] = []
        primary_fundamentals: set[str] = set()
        if category_Listing["fundamentals"] is not None:
            for item in category_Listing["fundamentals"]:
                if not item.endswith("/"):
                    anomalies.append(
                        dict(
                            category="fundamentals",
                            entry=_safe_label(item),
                            reason="unexpected_file",
                        )
                    )
                    continue
                name = item[:-1]
                if not SOURCE_TOKEN.fullmatch(name):
                    anomalies.append(
                        dict(
                            category="fundamentals",
                            source=_safe_label(name),
                            reason="invalid_path",
                        )
                    )
                elif name in MACRO_SOURCES:
                    anomalies.append(
                        dict(category="fundamentals", source=name, reason="source_conflict")
                    )
                elif name not in FUNDAMENTALS_SOURCES or name not in allowed:
                    anomalies.append(
                        dict(category="fundamentals", source=name, reason="unknown_source")
                    )
                else:
                    primary_fundamentals.add(name)
                    discovered.append(
                        ("fundamentals", name, f"{data_prefix}fundamentals/{name}", False)
                    )

        if category_Listing["macro"] is not None:
            for item in category_Listing["macro"]:
                if not item.endswith("/"):
                    anomalies.append(
                        dict(
                            category="macro",
                            entry=_safe_label(item),
                            reason="unexpected_file",
                        )
                    )
                    continue
                name = item[:-1]
                if not SOURCE_TOKEN.fullmatch(name):
                    anomalies.append(
                        dict(
                            category="macro",
                            source=_safe_label(name),
                            reason="invalid_path",
                        )
                    )
                elif name in FUNDAMENTALS_SOURCES:
                    if name in primary_fundamentals:
                        anomalies.append(
                            dict(category="macro", source=name, reason="source_conflict")
                        )
                    elif name in allowed:
                        discovered.append(
                            ("fundamentals", name, f"{data_prefix}macro/{name}", True)
                        )
                    else:
                        anomalies.append(
                            dict(category="macro", source=name, reason="unknown_source")
                        )
                elif name not in MACRO_SOURCES or name not in allowed:
                    anomalies.append(dict(category="macro", source=name, reason="unknown_source"))
                else:
                    discovered.append(("macro", name, f"{data_prefix}macro/{name}", False))

        for cat, source, remote_folder, fallback_used in sorted(discovered, key=lambda row: row[1]):
            if source in paused_sources:
                source_reports[source] = dict(
                    category=cat,
                    status="paused",
                    legacy_fallback=fallback_used,
                    deduplicated=0,
                )
                continue
            try:
                feed = drive("lsf", remote_folder, "--files-only", "--max-depth", "1").stdout
            except subprocess.CalledProcessError as exc:
                reason = _classify_drive_error(exc)
                source_reports[source] = dict(
                    category=cat,
                    status=reason,
                    legacy_fallback=fallback_used,
                    deduplicated=0,
                )
                if reason != "directory_missing":
                    _write_macro_import_status(
                        work,
                        mode=mode,
                        layout=layout,
                        root_notice=root_notice,
                        state=reason,
                        sources=source_reports,
                        anomalies=anomalies,
                    )
                    raise
                continue
            try:
                repo, report = _import_one_source_folder(
                    drive=drive,
                    work=work,
                    archive=archive,
                    alias=source,
                    source=source,
                    category=cat,
                    folder=remote_folder,
                    feed=feed,
                    legacy_fallback=fallback_used,
                    multi_source=True,
                    anomalies=anomalies,
                )
            except subprocess.CalledProcessError as exc:
                reason = _classify_drive_error(exc)
                source_reports[source] = dict(
                    category=cat,
                    status=reason,
                    legacy_fallback=fallback_used,
                    deduplicated=0,
                )
                _write_macro_import_status(
                    work,
                    mode=mode,
                    layout=layout,
                    root_notice=root_notice,
                    state=reason,
                    sources=source_reports,
                    anomalies=anomalies,
                )
                raise
            opened_repos[source] = repo
            source_reports[source] = report

        if category_Listing["fundamentals"] is None and category_Listing["macro"] is None:
            overall = "directory_missing"
        elif any(r["status"] == "imported" for r in source_reports.values()):
            overall = "imported"
        elif anomalies or any(
            r["status"] not in ("imported", "no_new_packages", "paused")
            for r in source_reports.values()
        ):
            overall = "attention"
        elif source_reports and all(r["status"] == "paused" for r in source_reports.values()):
            overall = "paused"
        else:
            overall = "no_new_packages"
        _write_macro_import_status(
            work,
            mode=mode,
            layout=layout,
            root_notice=root_notice,
            state=overall,
            sources=source_reports,
            anomalies=anomalies,
        )

    indices = _active_macro_indices(archive, opened_repos, multi_source)
    if not indices:
        clear_projection(root, "macro")
        return
    project_watermarks(root, "macro", indices)
    target = root / "data/finance-state" / PROJECTIONS["macro"][0]
    summary = coverage("macro", target, EVENTS)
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

    check(not drive_write_blocked(root / "secrets"), "migration_unlock_required")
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
    products: dict[str, str | list[str]] = {}

    def license_for(product):
        entry = sources[product]
        # #310 Section 4: Legacy cross_device=False / hosted_colab=False or omitted fields never block.
        license_policy = LicensePolicy(
            license_id=entry["license_id"],
            cross_device=True,
            hosted_colab=True,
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

    def publish(
        product,
        kind,
        object_id,
        rows,
        *,
        stamp=None,
        binding=None,
        source_name=None,
        **options,
    ):
        if not rows:
            return
        check(not drive_write_blocked(root / "secrets"), "migration_unlock_required")
        entry = sources[product]
        license_policy = license_for(product)
        resolved_source = source_name or entry.get("source", product)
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
                source=resolved_source,
                license_policy=license_policy,
                dev_cutoff_ns=cutoff,
                rows=rows,
                export_target="hosted_colab",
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
            watermarks[product] = max(watermarks.get(product, published_at), published_at)
            if product in ("ibkr", "thetadata", "macro"):
                existing_obj = products.get(kind)
                if existing_obj is None:
                    products[kind] = object_id
                elif isinstance(existing_obj, str):
                    if existing_obj != object_id:
                        products[kind] = [existing_obj, object_id]
                elif object_id not in existing_obj:
                    existing_obj.append(object_id)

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
        series_map = getattr(archive, "settings", {}).get("series", {})
        if sources["macro"]["source"] == AUTO_MACRO_SOURCE and isinstance(series_map, dict):
            combined_audit: list = []
            base_macro = archive.cache / "macro-v1"
            for alias in sorted(series_map):
                grant = series_map[alias]
                identity = hashlib.sha256(
                    encode(["macro.v1", grant["source"], grant["license"]])
                ).hexdigest()
                if not (base_macro / identity / "head.json").exists():
                    continue
                if (
                    archive.resume(alias).get("status") != "pending"
                    and archive._open(alias).active()
                ):
                    src_name = archive.source(alias)
                    events = archive.read(alias, cutoff_ns=str(now_ns), visibility="recorded")
                    audit_part: list = []
                    records = snap_mod.extract_macro_archive_records(events, audit=audit_part)
                    combined_audit.extend(audit_part)
                    publish(
                        "macro",
                        "dataset_macro",
                        f"macro/{src_name}",
                        records,
                        stamp=state_dir / f"macro-{alias}-published.json",
                        source_name=src_name,
                    )
            write(state_dir / "macro-audit.json", encode(combined_audit))
        elif (
            archive.resume("events").get("status") != "pending" and archive._open("events").active()
        ):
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


def catalog_patrol(
    root: Path,
    *,
    drive: object | None = None,
    observations: list[dict] | None = None,
    upstream_sources: list[Path] | None = None,
) -> dict:
    """Collector patrol: auto-discover upstream listing/delisting events, retry Drive sync, refresh equities.json."""
    from host_drive import Drive
    from production_catalog import (
        UnifiedEquityCatalog,
        collect_upstream_listing_observations,
    )
    import production_market as market
    from production_policy import save

    config = Config(root)
    check(not drive_write_blocked(config.directory), "migration_unlock_required")
    cat = UnifiedEquityCatalog(root)
    obs_path = root / "data/universe/patrol-observations.json"
    pending_obs: list[dict] = []
    discovered_sources: list[str] = []
    discovered_count = 0
    consumed_file = False
    if observations is not None:
        pending_obs = list(observations)
    else:
        discovered_obs, discovered_sources = collect_upstream_listing_observations(
            root, cat, upstream_sources=upstream_sources
        )
        discovered_count = len(discovered_obs)
        pending_obs.extend(discovered_obs)
        if obs_path.is_file():
            loaded = json.loads(read(obs_path, 4 * 1024 * 1024), object_pairs_hook=unique)
            check(isinstance(loaded, (dict, list)), "invalid")
            if isinstance(loaded, list):
                pending_obs.extend(loaded)
                consumed_file = True
            elif isinstance(loaded, dict) and isinstance(loaded.get("observations"), list):
                pending_obs.extend(loaded["observations"])
                consumed_file = True

    drive_client = drive
    if drive_client is None and (config.directory / "setup-rclone.conf").exists():
        drive_client = Drive(config)

    report = cat.apply_listing_observations(pending_obs, drive=drive_client)
    report["discovered_sources"] = discovered_sources
    report["discovered_count"] = discovered_count
    if consumed_file:
        obs_path.unlink(missing_ok=True)

    # Refresh Databento definitions & live subscription plan immediately on active symbol changes.
    if config.production.exists():
        cfg = current(config)
        if cfg.get("databento") and (
            report["active_symbols_changed"]
            or report["new_listings"]
            or report["delistings"]
            or not (config.directory / "production/equities.json").exists()
        ):
            private = private_dir(config.directory / "production")
            market.materialize(cfg, private, config.directory / "databento-key", save)
            report["equities_rematerialized"] = True
        else:
            report["equities_rematerialized"] = False
    else:
        report["equities_rematerialized"] = False

    work = private_dir(root / "run/production")
    write(
        work / "catalog-patrol-status.json",
        encode(
            {
                "schema": "catalog-patrol-status.v1",
                "checked_at": _rfc3339_utc_now(),
                **report,
            }
        ),
    )
    return report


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
            {
                "vx": contracts,
                "macro": macro,
                "research-snapshot": research_snapshot,
                "catalog-patrol": catalog_patrol,
            }[sys.argv[1]](root)
    except Exception:
        sys.exit("production job unavailable")
