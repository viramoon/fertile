"""Only the service UID may unpack, build, access service data or run application code."""

from contextlib import ExitStack, closing, contextmanager, suppress
import fcntl
import hashlib
from http.client import HTTPConnection
from itertools import zip_longest
import json
import os
from pathlib import Path
import re
import shutil
import signal
import sqlite3
import stat
import subprocess
import sys
import tempfile
import time

sys.path.insert(0, str(Path(__file__).resolve().parent))
from release_control import unpack
from release_identity import COMMIT, digest, fingerprint, require
from runtime_root import check_release_settings, market_data, read_settings

ROOT = Path(os.environ.get("FERTILE_ROOT", "/var/lib/fertile"))
RELEASES = ROOT / "releases"
PLATFORM = ROOT / "tools/production"
ACTIVE = ROOT / "current"
CONFIG = ROOT / "config/runtime.env"
ENV = "FERTILE_PROFILE=stable\nFERTILE_MARKET_SOURCE=replay\nFERTILE_ENABLE_STRATEGY_SYNC=0\n"


def sync(directory):
    fd = os.open(directory, os.O_DIRECTORY | os.O_NOFOLLOW)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


def directory(path, mode=0o750):
    path.mkdir(mode=mode, exist_ok=True)
    info = path.lstat()
    require(
        stat.S_ISDIR(info.st_mode)
        and path.resolve() == path
        and info.st_uid == os.getuid()
        and not info.st_mode & 0o022
        and os.access(path, os.W_OK | os.X_OK),
        f"unsafe permissions on {path}",
    )
    if mode == 0o700:
        require(not info.st_mode & 0o077, f"private directory must have mode 0700: {path}")


def set_origin(origin):
    directory(CONFIG.parent)
    info = CONFIG.lstat()
    require(
        stat.S_ISREG(info.st_mode) and info.st_uid == os.getuid() and not info.st_mode & 0o022,
        "unsafe runtime.env",
    )
    settings = read_settings(CONFIG)
    if settings.get("WEB_PUBLIC_ORIGIN") == (origin or None):
        return
    lines = [
        line
        for line in CONFIG.read_text().splitlines(keepends=True)
        if not line.lstrip().startswith("WEB_PUBLIC_ORIGIN=")
    ]
    contents = "".join(lines)
    if origin:
        if contents and not contents.endswith("\n"):
            contents += "\n"
        contents += f"WEB_PUBLIC_ORIGIN={origin}\n"
    with tempfile.NamedTemporaryFile(dir=CONFIG.parent, delete=False) as out:
        out.write(contents.encode())
        out.flush()
        os.fchown(out.fileno(), -1, info.st_gid)
        os.fchmod(out.fileno(), stat.S_IMODE(info.st_mode))
        os.fsync(out.fileno())
    os.replace(out.name, CONFIG)
    sync(CONFIG.parent)


def init(role=None):
    require(role in (None, "production"), "invalid initial deployment role")
    for name in ("releases", "tools", "tools/production", "logs", "run", "config", "data", "cache"):
        directory(ROOT / name)
    for name in ("secrets", "backups"):
        directory(ROOT / name, 0o700)
    for path, contents, mode in (
        # The production marker is created by the console only after first
        # boot. Select the private account mounts before rendering that boot.
        (CONFIG, ENV + ("FERTILE_MANAGED_ACCOUNTS=1\n" if role else ""), 0o640),
        (ROOT / "env.sh", f'source "{ROOT}/current/runtime/env.sh"\n', 0o640),
    ):
        if not os.path.lexists(path):
            with path.open("x") as out:
                out.write(contents)
                os.fchmod(out.fileno(), mode)
                out.flush()
                os.fsync(out.fileno())
            sync(path.parent)
        require(
            not path.is_symlink()
            and path.is_file()
            and path.stat().st_uid == os.getuid()
            and not path.stat().st_mode & 0o022,
            f"unsafe {path}",
        )
    # Finance descends from an existing root. A shared read-only catalog can
    # supply its own private inbox. Leave existing and external mounts alone.
    research = ROOT / "data/research"
    if not os.path.lexists(research) and "FERTILE_RESEARCH_ROOT" not in read_settings(CONFIG):
        directory(research, 0o700)
        directory(research / "research-v2", 0o700)
    launcher = ROOT / "tools/supervisor"
    if not os.path.lexists(launcher):
        launcher.symlink_to("../current/runtime/supervisor")
    if launcher.is_symlink():
        require(os.readlink(launcher) == "../current/runtime/supervisor", "unsafe supervisor link")
    lock = os.open(
        ROOT / "run/control.lock",
        os.O_NOFOLLOW | os.O_CREAT | os.O_RDWR | os.O_NONBLOCK,
        0o600,
    )
    try:
        info = os.fstat(lock)
        require(
            stat.S_ISREG(info.st_mode) and info.st_uid == os.getuid() and info.st_nlink == 1,
            "unsafe control lock",
        )
    finally:
        os.close(lock)


def selected(commit):
    require(COMMIT.fullmatch(commit), "expected exact commit")
    path = RELEASES / commit
    require(path.resolve() == path and path.is_dir(), "release missing or symlinked")
    return path


def settings():
    config = read_settings(CONFIG)
    require(
        config.get("FERTILE_ENABLE_STRATEGY_SYNC", "0") == "0"
        and config.get("FERTILE_ENABLE_STRATEGY_PUBLISH", "0") == "0",
        "disable strategy sync and publication before automatic maintenance",
    )
    require(
        not any(
            os.path.lexists(ROOT / "strategy-session" / marker)
            for marker in ("ib.enabled", "signals.enabled")
        ),
        "stop strategies, reconcile orders and disable the strategy IB feed before maintenance",
    )
    source, data = market_data(ROOT, config)
    require(
        source == "replay" and config.get("FERTILE_PROFILE") == "stable",
        "automatic switch requires stable replay, stop and reconcile trading activity first",
    )
    require(
        data == ROOT / "data/replay" and "FERTILE_RESEARCH_ROOT" not in config,
        "external data needs the manual backup and reconciliation runbook",
    )
    require(
        not config.get("FINANCE_COLLECTOR_CONFIG"),
        "review a custom collector before migrating to the bundled replay configuration",
    )
    require(
        not any(
            config.get(k, "0") not in ("", "0")
            for k in (
                "FERTILE_ENABLE_WEB_NOTIFIER",
                "FERTILE_ENABLE_ACCOUNTS",
                "FERTILE_ENABLE_FINANCE_HYPERLIQUID",
                "FERTILE_ENABLE_FINANCE_PROJECTOR",
                "FERTILE_ENABLE_OPTION_HISTORY",
                "FERTILE_ENABLE_MARKET_RADAR",
            )
        ),
        "stop optional writers and reconcile before automatic maintenance",
    )
    require(
        not os.path.lexists(ROOT / "secrets/web-database.env")
        and config.get("FERTILE_WEB_DATABASE", "web") == "web",
        "external database needs manual maintenance",
    )
    for name in ("run/restore-journal.json", "run/supervisor.sock"):
        require(not os.path.lexists(ROOT / name), f"resolve pending state: {name}")
    if config.get("FERTILE_ENABLE_STRATEGY_SYNC") is None:
        require(
            not os.path.lexists(ROOT / "secrets/paper-strategies.conf")
            and not os.path.lexists(data / "private-strategies/.destination"),
            "disable optional strategy sync before automatic maintenance",
        )
    return config


def upgrade_safety():
    """The replay handoff cannot prove a live provider or broker is quiescent."""
    cfg = settings()
    require(
        cfg.get("FERTILE_ENABLE_RESEARCH_DISPATCHER", "0") == "0"
        and not any(
            os.path.lexists(ROOT / name)
            for name in (
                "secrets/.setup-rollback",
                "secrets/ibkr-live-channel.env",
                "secrets/ibkr-paper-channel.env",
                "data/private-accounts/channels.json",
                "run/ibgateway-live/process.json",
                "run/ibgateway-paper/process.json",
                "run/ibgateway/process.json",
                "run/production/radar.sock",
                "data/research-dispatcher/console-enabled",
            )
        ),
        "检测到交易、采集或研究通道，须先隔离核对，保留原服务",
    )
    path = ROOT / "secrets/production.json"
    if not os.path.lexists(path):
        return
    require(
        path.resolve() == path
        and path.is_file()
        and path.stat().st_uid == os.getuid()
        and path.stat().st_size <= 1024**2,
        "无法核对生产配置",
    )
    policy = json.loads(path.read_bytes())
    require(
        isinstance(policy, dict)
        and policy.get("ib") is False
        and policy.get("theta") == "off"
        and not any(
            policy.get(key)
            for key in (
                "databento",
                "archive_ib",
                "archive_theta",
                "macro_source",
                "drive_colab_enabled",
                "research_snapshot",
                "cache",
            )
        ),
        "真实行情、外部存储或调度未完成核对，自动升级已阻断，采集连续性未知",
    )


def platform_env(tools):
    return {
        "PATH": f"{tools}/bin:{tools}/python/bin:{tools}/postgres/bin:/usr/bin:/bin",
        "LD_LIBRARY_PATH": f"{tools}/postgres/lib:{tools}/python/lib",
        "PYTHONDONTWRITEBYTECODE": "1",
        "UV_PYTHON_DOWNLOADS": "never",
        "UV_OFFLINE": "1",
        "FERTILE_ROOT": str(ROOT),
    }


def runtime_seal(release, *, tools=None):
    """Bind host-specific launchers, libraries and interpreters after relocation.

    Application modules and binaries have independent, portable manifest digests.
    Ignore interpreter bytecode generated at first start.
    """
    registered = {}
    tools = tools or PLATFORM / release.name
    for folder in (tools, release / "runtime"):
        if folder == tools and not os.path.lexists(folder):
            continue
        require(folder.resolve() == folder and folder.is_dir(), "unsafe runtime location")
        for base, dirs, files in os.walk(folder, onerror=raise_error):
            if (
                Path(base) == release / "runtime/venv/lib/python3.12"
                and (release / "runtime/nautilus.json").is_file()
            ):
                # Verified by release_identity.runtime_digest in format 2.
                dirs[:] = [name for name in dirs if name != "site-packages"]
            for name in sorted(dirs + files):
                path = Path(base) / name
                if "__pycache__" in path.parts and path.suffix == ".pyc":
                    continue
                key = str(path.relative_to(ROOT))
                info = path.lstat()
                if path.is_symlink():
                    require(
                        path.resolve(strict=True).is_relative_to(ROOT),
                        f"runtime link escapes deployment: {key}",
                    )
                    registered[key] = ["link", os.readlink(path)]
                elif path.is_file():
                    registered[key] = [stat.S_IMODE(info.st_mode), digest(path)]
                else:
                    require(path.is_dir(), f"unsupported runtime entry: {key}")
    return fingerprint(registered)


def check_release(release, receipt=None):
    identity = json.loads((release / "manifest.json").read_bytes())
    sha = identity["fertile"]
    require(COMMIT.fullmatch(sha), "invalid release")
    if receipt:
        require(identity == receipt, "installed release differs from approved receipt")
    if identity["format"] == 2:
        require(
            identity["build_mode"] == "release" and identity["high_precision"] is True,
            "unoptimized release",
        )
    else:
        require(identity["format"] == 1, "unknown release format")
    env = {**os.environ, "PYTHONDONTWRITEBYTECODE": "1"}
    tools = PLATFORM / sha
    if tools.is_dir():
        require(tools.resolve() == tools, "unsafe platform path")
        env.update(platform_env(tools))
    subprocess.run(
        [
            release / "runtime/venv/bin/python",
            "-I",
            "-B",
            Path(__file__).with_name("release-manifest.py"),
            "verify",
            release,
            sha,
            *(identity["components"][key] for key in ("finance", "web", "frontend")),
        ],
        check=True,
        env=env,
        stdout=subprocess.DEVNULL,
    )
    return identity


def install_offline(manifest):
    identity = manifest["release"]
    sha = identity["fertile"]
    require(COMMIT.fullmatch(sha), "invalid commit")
    destination = RELEASES / sha
    if os.path.lexists(destination):
        check_release(selected(sha), identity)
        return
    with tempfile.TemporaryDirectory(dir=RELEASES, prefix=".install-") as tmp:
        stage = Path(tmp)
        unpack(sys.stdin.buffer, stage, manifest["files"])
        release = stage / "release"
        tools = PLATFORM / sha
        if os.path.lexists(tools):
            # A crash before publishing the release can leave a completed platform.
            require(
                tools.is_dir() and tools.resolve() == tools and not destination.exists(),
                "inconsistent tool directory",
            )
            require(
                tool_files(tools) == tool_files(stage / "platform"), "existing platform differs"
            )
        else:
            (stage / "platform").rename(tools)
            sync(PLATFORM)
        install_environments(stage, release, tools)
        (stage / "notices").rename(release / "runtime/notices")
        check_release(release, identity)
        release.rename(destination)
        sync(RELEASES)


def install_environments(stage, release, tools, *, groups=("venv", "supervisor")):
    env = {**os.environ, **platform_env(tools)}
    executable = tools / "python/bin/python3.12"
    uv = [tools / "bin/uv", "--offline", "--no-cache", "--no-config"]
    for group in groups:
        venv = release / "runtime" / group
        subprocess.run(
            [*uv, "venv", "--relocatable", "--python", executable, venv], env=env, check=True
        )
        wheels = sorted((stage / "wheelhouse" / group).glob("*.whl"))
        subprocess.run(
            [
                *uv,
                "pip",
                "install",
                "--no-index",
                "--no-deps",
                "--python",
                venv / "bin/python",
                *wheels,
            ],
            env=env,
            check=True,
        )
        subprocess.run([*uv, "pip", "check", "--python", venv / "bin/python"], env=env, check=True)
    # A per-release environment avoids replacing tools used by the old services.
    (release / "runtime/env.sh").write_text(
        "".join(f'export {k}="{v}"\n' for k, v in platform_env(tools).items())
    )


def tool_files(folder):
    return {str(p.relative_to(folder)): digest(p) for p in tree(folder) if p.is_file()}


def historical_pointer(folder, path):
    if folder.name != "data" or path.name != "current":
        return False
    parts = path.relative_to(folder).parts
    if parts[:1] == ("replay",):
        parts = parts[1:]
    if len(parts) != 5 or parts[:2] != ("catalog", "historical"):
        return False
    from backup import historical_generation

    historical_generation(path.parent, os.readlink(path))
    return True


def tree(folder):
    require(folder.resolve() == folder and folder.is_dir(), f"unsafe directory {folder}")
    for base, dirs, files in os.walk(folder, onerror=raise_error):
        for name in sorted(dirs + files):
            path = Path(base) / name
            info = path.lstat()
            require(
                stat.S_ISREG(info.st_mode)
                or stat.S_ISDIR(info.st_mode)
                or (stat.S_ISLNK(info.st_mode) and historical_pointer(folder, path)),
                f"unsupported link or device in {folder}",
            )
            require(
                info.st_uid == os.getuid() and info.st_dev == folder.stat().st_dev,
                "foreign owner or nested mount, use manual backup",
            )
            yield path


def raise_error(error):
    raise error


def snapshot_file(source, target=None):
    """Do not release another SQLite client's locks in the calling process."""
    path = Path(source)
    if path.name.endswith((".sqlite3", ".sqlite", "-shm", "-wal", "-journal")):
        if path.is_relative_to(ROOT / "data") and path.relative_to(ROOT / "data") in SQL_FILES:
            # Even closing a read-only fd for -shm can release SQLite's
            # process-scoped locks and let the last peer unlink a live WAL.
            program = """
import hashlib, shutil, sys
if len(sys.argv) == 3:
    shutil.copy2(sys.argv[1], sys.argv[2])
else:
    with open(sys.argv[1], "rb") as f:
        print(hashlib.file_digest(f, "sha256").hexdigest())
"""
            args = [path] if target is None else [path, target]
            return subprocess.check_output(
                [sys.executable, "-I", "-B", "-c", program, *args],
                text=True,
                env={"PATH": os.defpath, "LANG": "C.UTF-8"},
            ).strip()
    return digest(path) if target is None else shutil.copy2(path, target)


def snapshot_index(base, names, *, checked_inbox=False):
    items = {}
    queues = {base / "data" / p for p in QUEUES} if checked_inbox else set()
    journals = {p.with_name(p.name + suffix) for p in queues for suffix in JOURNALS}
    for name in names:
        folder = base / name
        for path in tree(folder):
            if checked_inbox and path.parent == base / "data" / INBOX:
                # Only on re-entry after a completed swap. The live and archived
                # databases have already been checked row for row under guard.
                continue
            if path in journals:
                continue
            info = path.lstat()
            items[str(path.relative_to(base))] = [
                stat.S_IMODE(info.st_mode),
                "generation:" + os.readlink(path)
                if stat.S_ISLNK(info.st_mode)
                else durable_jobs(path)
                if path in queues
                else snapshot_file(path)
                if path.is_file()
                else "dir",
            ]
    return fingerprint(items)


def queue_locks(data, stopped):
    """Find both names of an execution guard, even after the lease row is gone."""
    # The whole data tree moves, including a previous non-replay queue.
    return queue_members(data, stopped) | queue_members(data / "replay", stopped)


def queue_members(data, stopped):
    directory = data / "finance-state/backtests"
    require(directory.resolve() == directory, "unsafe queue directory")
    if os.path.lexists(data):
        require(data.is_dir() and data.stat().st_uid == os.getuid(), "unsafe data directory")
    locks = {}
    if not os.path.lexists(directory):
        return locks
    require(
        directory.is_dir() and directory.stat().st_uid == os.getuid(),
        "unsafe queue directory",
    )
    jobs = set()
    for path in sorted(directory.iterdir(), key=lambda item: item.name != "worker.lock"):
        if path.name == "worker.lock":
            if not stopped:
                continue  # An idle worker normally holds its shared lifetime lock.
        elif path.name.endswith(".lock"):
            match = re.fullmatch(r"(?:lease|publishing)-([1-9][0-9]*)\.lock", path.name)
            if not match or match[1] in jobs:
                raise ValueError("unknown or conflicting backtest locks")
            jobs.add(match[1])
        else:
            continue
        info = path.lstat()
        require(
            stat.S_ISREG(info.st_mode)
            and info.st_uid == os.getuid()
            and info.st_nlink == 1
            and info.st_dev == data.stat().st_dev,
            "unsafe backtest lock",
        )
        locks[path] = (info.st_dev, info.st_ino)
    return locks


@contextmanager
def guard_queue(data, *, stopped=True):
    """Never create, delete or unlock another process's backtest guard."""
    locks = queue_locks(data, stopped)

    def verify(at=data):
        expected = {at / path.relative_to(data): identity for path, identity in locks.items()}
        if queue_locks(at, stopped) != expected:
            if not stopped:
                raise BlockingIOError
            raise ValueError("backtest locks changed during maintenance")

    with ExitStack() as guards:
        for path, identity in locks.items():
            fd = os.open(path, os.O_RDONLY | os.O_NONBLOCK | os.O_NOFOLLOW)
            guards.callback(os.close, fd)
            info = os.fstat(fd)
            require((info.st_dev, info.st_ino) == identity, "backtest lock replaced")
            try:
                fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError as error:
                if not stopped:
                    raise
                raise ValueError(
                    "stop backtest workers and child processes before maintenance"
                ) from error
        verify()
        yield verify


def quiescent():
    data = market_data(ROOT, settings())[1]
    try:
        with guard_queue(data.parent, stopped=False):
            return queue_empty(data) and queue_empty(data.parent)
    except (BlockingIOError, FileNotFoundError):
        # A finishing worker may move or remove a guard. Retry during the drain.
        return False


JOBS = Path("finance-state/backtests/jobs.sqlite3")
QUEUES = (JOBS, Path("replay") / JOBS)
INBOX = Path("research/research-v2")
COORDINATOR = Path("research/drive-colab")
ADMISSION = Path("research-dispatcher/admission-v1")
REQUESTS = INBOX / "requests.sqlite"
JOURNALS = ("-wal", "-shm", "-journal")
SQL_FILES = {
    main.with_name(main.name + suffix) for main in (*QUEUES, REQUESTS) for suffix in ("", *JOURNALS)
}


def queue_empty(data):
    path = data / JOBS
    if not os.path.lexists(path):
        return True
    require(path.resolve() == path and path.is_file(), "unsafe queue path")
    with closing(sqlite3.connect(path.as_uri() + "?mode=ro", uri=True, timeout=10)) as db:
        require(db.execute("PRAGMA quick_check").fetchall() == [("ok",)], "damaged backtest queue")
        count = db.execute(
            "SELECT count(*) FROM jobs WHERE status IN ('queued','running')"
        ).fetchone()[0]
        leases = db.execute("SELECT count(*) FROM job_leases").fetchone()[0]
        return count == 0 and leases == 0


def queue_identity(path):
    database = None
    for suffix in ("", *JOURNALS):
        file = path.with_name(path.name + suffix)
        if not os.path.lexists(file):
            continue
        info = file.lstat()
        require(
            stat.S_ISREG(info.st_mode)
            and info.st_uid == os.getuid()
            and info.st_nlink == 1
            and info.st_dev == path.parent.stat().st_dev,
            "unsafe backtest database or sidecar",
        )
        if not suffix:
            database = (info.st_dev, info.st_ino)
        require(database, "orphan backtest journal, reconcile manually")
    return database


def job_history(db):
    if db is None:
        return 0, ()
    require(not db.execute("SELECT 1 FROM job_leases LIMIT 1").fetchone(), "active backtest lease")
    watermark = 0
    if db.execute("SELECT 1 FROM sqlite_schema WHERE name='sqlite_sequence'").fetchone():
        rows = db.execute("SELECT seq FROM sqlite_sequence WHERE name='jobs' LIMIT 2").fetchall()
        if rows:
            watermark = rows[0][0]
            require(
                len(rows) == 1 and type(watermark) is int and watermark >= 0, "invalid job sequence"
            )
    # Stream in primary key order, without scanning the large review tables.
    return watermark, db.execute("SELECT rowid,* FROM jobs ORDER BY rowid")


@contextmanager
def archived_jobs(path):
    if not path.exists():
        yield None
        return
    # A trusted snapshot must never acquire a journal or a shared-memory file.
    # Only a nonempty durable journal requires a separate working copy.
    journals = [path.with_name(path.name + suffix) for suffix in ("-wal", "-journal")]
    with ExitStack() as stack:
        mode = "ro&immutable=1"
        if any(p.exists() and p.stat().st_size for p in journals):
            temp = Path(stack.enter_context(tempfile.TemporaryDirectory(dir=ROOT / "backups")))
            for file in (path, *journals):
                if file.exists():
                    shutil.copy2(file, temp)
            path = temp / path.name
            mode = "rw"
        with closing(sqlite3.connect(path.as_uri() + "?mode=" + mode, uri=True, timeout=0)) as db:
            yield db


def durable_jobs(path):
    # On re-entry only: a successful read can checkpoint the restored WAL.
    # Hash all pages, including the large review tables, after replaying any
    # durable journal on a private copy. Never checkpoint the original.
    with archived_jobs(path) as db:
        if db is None:
            raise ValueError("missing restored backtest database")
        private = Path(db.execute("PRAGMA database_list").fetchone()[2])
        if private != path:
            require(
                db.execute("PRAGMA wal_checkpoint(TRUNCATE)").fetchone()[0] == 0,
                "cannot verify queue checkpoint",
            )
        return digest(private)


def unchanged_jobs(data, archive):
    """Read the locked files without opening live WAL state under either name."""
    try:
        for relative in QUEUES:
            with (
                archived_jobs(data / relative) as current,
                archived_jobs(archive / relative) as original,
            ):
                previous, expected = job_history(original)
                latest, actual = job_history(current)
                require(
                    latest == previous and all(a == b for a, b in zip_longest(expected, actual)),
                    "backtest jobs changed, reconcile manually",
                )
    except sqlite3.Error as error:
        raise ValueError("stop backtest writers and reconcile both queues") from error


def ensure_clear(*, drained=False):
    settings()
    if not ACTIVE.exists():
        return
    release = selected(ACTIVE.resolve(strict=True).name)
    program = """
from pathlib import Path
import sys
sys.path.insert(0, sys.argv[1])
from hot_upgrade import require_clear
from service_releases import selections
root = Path(sys.argv[2])
require_clear(root)
if selections(root, (root / "current").resolve()):
    raise RuntimeError("reconcile pinned services before changing a full release")
"""
    subprocess.run(
        [
            release / "runtime/venv/bin/python",
            "-I",
            "-B",
            "-c",
            program,
            release / "fertile/scripts",
            ROOT,
        ],
        check=True,
    )
    if drained:
        require(quiescent(), "active or queued backtests, drain before maintenance")


def snapshot(name):
    require(re.fullmatch(r"[0-9a-f]{32}", name), "invalid transaction")
    return ROOT / "backups" / ("upgrade-" + name)


def research_directory(data, relative):
    directory = data / relative
    unsafe = "unsafe research inbox" if relative == INBOX else "unsafe Drive coordinator"
    require(directory.resolve() == directory, unsafe)
    if not os.path.lexists(directory):
        return None
    info = directory.lstat()
    require(
        stat.S_ISDIR(info.st_mode)
        and info.st_uid == os.getuid()
        and not info.st_mode & 0o077
        and info.st_dev == data.stat().st_dev,
        unsafe,
    )
    return info


def coordinator_identity(data, relative=COORDINATOR):
    info = research_directory(data, relative)
    return (info.st_dev, info.st_ino) if info else None


def coordinator_version(data):
    # A claim, session or release receipt must never be rewound by an
    # automatic rollback. Compare the whole stopped tree including journals.
    parts = tuple(p for p in (COORDINATOR, ADMISSION) if coordinator_identity(data, p))
    return snapshot_index(data, parts) if parts else None


def inbox_identity(data):
    directory = data / INBOX
    info = research_directory(data, INBOX)
    if not info:
        return None
    database = None
    files = list(directory.iterdir())
    for path in files:
        item = path.lstat()
        require(
            re.fullmatch(r"requests\.sqlite(?:-wal|-shm|-journal)?", path.name)
            and stat.S_ISREG(item.st_mode)
            and item.st_uid == os.getuid()
            and item.st_nlink == 1
            and item.st_dev == info.st_dev
            and not item.st_mode & 0o077,
            "unexpected research inbox contents, reconcile manually",
        )
        if path.name == REQUESTS.name:
            require(item.st_size > 0, "empty research database, reconcile manually")
            database = item.st_ino
    require(not files or database, "orphan research journal, reconcile manually")
    return info.st_dev, info.st_ino, database


def hold_databases(data, backup):
    """Own all SQLite locks in a process which never hashes or copies these files."""
    problem = "guard"
    with ExitStack() as stack:
        wal = []
        try:
            for relative in (*QUEUES, REQUESTS):
                path = data / relative
                if not os.path.lexists(path):
                    continue
                problem = "inbox" if relative == REQUESTS else "queue"
                if backup:
                    # Keep ordinary readers available during the stopped backup.
                    db = stack.enter_context(
                        closing(sqlite3.connect(path.as_uri() + "?mode=rw", uri=True, timeout=0))
                    )
                    db.execute("PRAGMA trusted_schema=OFF")
                    db.execute("BEGIN IMMEDIATE")
                    continue
                # A WAL reader can survive BEGIN EXCLUSIVE. Lock all SQLite
                # byte ranges, including the shared read locks. Do not let a
                # SQLite close clean up sidecars after a directory is renamed.
                fd = os.open(path, os.O_RDWR | os.O_NOFOLLOW | os.O_NONBLOCK)
                stack.callback(os.close, fd)
                fcntl.lockf(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                if 2 in os.pread(fd, 2, 18) or path.with_name(path.name + "-wal").exists():
                    wal.append((fd, problem))
            if wal:
                problem = "lease"
                signal.signal(signal.SIGIO, signal.SIG_IGN)
            for _ in sys.stdin:
                for fd, kind in wal:
                    # An idle, never-queried handle may hold no record lock
                    # yet. Probe for any other open file description, even
                    # after its old pathname has moved. A racing opener
                    # requests a lease break and must also stop the swap.
                    try:
                        fcntl.fcntl(fd, fcntl.F_SETLEASE, fcntl.F_WRLCK)
                        if fcntl.fcntl(fd, fcntl.F_GETLEASE) != fcntl.F_WRLCK:
                            raise BlockingIOError
                        fcntl.fcntl(fd, fcntl.F_SETLEASE, fcntl.F_UNLCK)
                    except BlockingIOError:
                        problem = kind
                        raise
                print("held", flush=True)
        except (AttributeError, OSError, sqlite3.Error):
            print(problem, flush=True)


@contextmanager
def database_guard(data, backup):
    # A close of ANY descriptor for the same inode in our process drops
    # traditional POSIX record locks. Give the lock owner its own fd table.
    program = """
from pathlib import Path
import sys
sys.path.insert(0, sys.argv[1])
from install_runtime import hold_databases
hold_databases(Path(sys.argv[2]), sys.argv[3] == "backup")
"""
    command = [
        sys.executable,
        "-I",
        "-B",
        "-c",
        program,
        str(Path(__file__).resolve().parent),
        str(data),
        "backup" if backup else "restore",
    ]
    lost = "database guard exited, keep services stopped and reconcile before restart"
    with subprocess.Popen(
        command,
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        text=True,
        env={"PATH": os.defpath, "LANG": "C.UTF-8"},
        stderr=subprocess.DEVNULL,
    ) as holder:
        send, receive = holder.stdin, holder.stdout
        assert send is not None and receive is not None

        def check():
            try:
                send.write("check\n")
                send.flush()
            except BrokenPipeError:
                pass
            state = receive.readline()
            if state == "queue\n":
                raise ValueError(
                    "stop backtest writers and check for an active backtest lease or open database"
                )
            if state == "inbox\n":
                raise ValueError("stop research writers and close open inbox connections")
            if state == "lease\n":
                raise ValueError("WAL recovery requires Linux file leases, keep services stopped")
            require(state == "held\n" and holder.poll() is None, lost)

        try:
            yield check
            check()
        finally:
            with suppress(BrokenPipeError):
                send.close()
        require(holder.wait() == 0, lost)


@contextmanager
def guard_data(data, *, backup=False):
    with guard_queue(data) as verify_queue, ExitStack() as guards:
        directory = data.stat() if data.exists() else None
        databases = [queue_identity(data / path) for path in QUEUES]
        identity = inbox_identity(data)
        coordinator = coordinator_identity(data)
        admission = coordinator_identity(data, ADMISSION)
        for relative, expected in (
            (INBOX, identity),
            (COORDINATOR, coordinator),
            (ADMISSION, admission),
        ):
            if not expected:
                continue
            fd = os.open(data / relative, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
            guards.callback(os.close, fd)
            info = os.fstat(fd)
            require((info.st_dev, info.st_ino) == expected[:2], "research directory replaced")
            try:
                fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError as error:
                raise ValueError("stop research services before maintenance") from error

        guard = None
        if any(databases) or (identity and identity[2]):
            guard = guards.enter_context(database_guard(data, backup))

        def verify(at=data):
            if guard:
                guard()
            verify_queue(at)
            require(
                os.path.samestat(at.stat(), directory) if directory else not os.path.lexists(at),
                "data directory replaced during maintenance",
            )
            require(
                [queue_identity(at / path) for path in QUEUES] == databases,
                "backtest queue replaced, reconcile manually",
            )
            require(inbox_identity(at) == identity, "research inbox changed, reconcile manually")
            require(
                coordinator_identity(at) == coordinator
                and coordinator_identity(at, ADMISSION) == admission,
                "Drive coordinator changed, reconcile manually",
            )

        verify()
        yield verify


@contextmanager
def inbox_version(data):
    """Exclude SQLite writers even when a publisher uses another coordination directory."""
    path = data / REQUESTS
    if not os.path.lexists(path):
        yield None
        return
    try:
        with closing(sqlite3.connect(path.as_uri() + "?mode=rw", uri=True, timeout=0)) as db:
            db.execute("PRAGMA trusted_schema=OFF")
            db.execute("BEGIN IMMEDIATE")
            require(
                db.execute("PRAGMA quick_check").fetchall() == [("ok",)], "damaged research inbox"
            )
            # Compare schema and actual rows. A checkpoint can change every
            # physical file without changing any request, control or summary.
            schema = db.execute(
                "SELECT type,name,sql FROM sqlite_schema ORDER BY type,name"
            ).fetchall()
            tables = {}
            for kind, name, sql in schema:
                if kind == "table":
                    require(
                        re.fullmatch(r"[a-z][a-z0-9_]*", name) and sql.startswith("CREATE TABLE "),
                        "unknown research schema, reconcile manually",
                    )
                    tables[name] = sorted(
                        fingerprint(row) for row in db.execute(f'SELECT * FROM "{name}"')
                    )
            require(tables, "missing research tables, reconcile manually")
            yield fingerprint([schema, tables])
    except sqlite3.Error as error:
        raise ValueError(
            "stop research writers and reconcile the inbox before maintenance"
        ) from error


def archived_inbox(data):
    # Even a read-only SQLite open may touch shared memory. Inspect a private
    # copy of the database and durable journal, never the trusted snapshot.
    if not (data / REQUESTS).exists():
        return None
    with tempfile.TemporaryDirectory(dir=ROOT / "backups") as temp:
        private = Path(temp)
        (private / INBOX).mkdir(parents=True, mode=0o700)
        for path in (data / INBOX).iterdir():
            if path.name != "requests.sqlite-shm":
                snapshot_file(path, private / INBOX)
        with inbox_version(private) as version:
            return version


def backup(name):
    ensure_clear(drained=True)
    require(not (ROOT / "data/postgres/postmaster.pid").exists(), "PostgreSQL is still active")
    require(not os.path.ismount(ROOT / "data"), "external mount requires manual recovery")
    with guard_data(ROOT / "data", backup=True) as verify:
        require(
            queue_empty(ROOT / "data/replay") and queue_empty(ROOT / "data"),
            "backtests still in flight",
        )
        checksum = copy_backup(name, verify, archived_inbox(ROOT / "data"))
        verify()
    print(checksum)


def copy_backup(name, verify, inbox):
    data = ("data", "config", "secrets")
    before = snapshot_index(ROOT, data)
    path = snapshot(name)
    path.mkdir(mode=0o700)
    for item in data:
        shutil.copytree(ROOT / item, path / item, symlinks=True, copy_function=snapshot_file)
    require(snapshot_index(path, data) == before, "backup verification failed")
    checksum = snapshot_index(path, ("data",))
    verify()
    require(
        archived_inbox(ROOT / "data") == inbox == archived_inbox(path / "data"),
        "research inbox changed, reconcile manually",
    )
    # Commit the entire stopped snapshot to disk before any migration is attempted.
    os.sync()
    verify()
    require(
        snapshot_index(path, data) == before == snapshot_index(ROOT, data),
        "backup changed during synchronization",
    )
    with (path / "checksums.json").open("x") as receipt:
        json.dump({"backup": before, "data": checksum}, receipt)
        receipt.flush()
        os.fsync(receipt.fileno())
    sync(path)
    return checksum


REPLAY_LAYOUTS = ("audit", "macro", "usage")


def web_data(mode, socket=None):
    """Compare replay business rows, large objects and sequence state, never export a dump."""
    require(mode == "legacy" or mode in REPLAY_LAYOUTS, "unknown Web data layout")
    port = str(int(settings().get("FERTILE_POSTGRES_PORT", 5432)))
    env_path = ACTIVE / "runtime/env.sh"
    env_path = env_path if env_path.exists() else ROOT / "env.sh"
    connection = ["-h", socket or ROOT / "run/postgres", "-p", port, "-d", "web"]
    prefix = ["/bin/bash", "-ec", 'source "$1"; shift; exec "$@"', "fertile", env_path]
    query = (
        "SELECT NOT EXISTS (SELECT FROM pg_database WHERE datname NOT IN "
        "('web','postgres','template0','template1'))"
    )
    if mode == "legacy":
        query += " AND to_regclass('app.subaccount_execution_audit') IS NULL"
    else:
        query += (
            " AND NOT EXISTS (SELECT FROM app.subaccount_execution_audit)"
            " AND NOT (SELECT is_called FROM app.subaccount_execution_audit_audit_id_seq)"
        )
    if mode in ("macro", "usage"):
        # A pending attempt is already evidence even when its candidates are NULL.
        query += " AND NOT EXISTS (SELECT FROM app.macro_evidence)"
    else:
        query += " AND to_regclass('app.macro_evidence') IS NULL"
    if mode == "usage":
        # The view generates 30 dates even without calls. Only a real, empty
        # daily ledger can be omitted from the comparison with the old schema.
        query += (
            " AND EXISTS (SELECT FROM pg_catalog.pg_class"
            " WHERE oid = to_regclass('app.openai_daily_usage')"
            " AND relkind = 'r' AND relpersistence = 'p' AND NOT relrowsecurity)"
            " AND EXISTS (SELECT FROM pg_catalog.pg_class"
            " WHERE oid = to_regclass('app.openai_usage_30d') AND relkind = 'v')"
            " AND NOT EXISTS (SELECT FROM app.openai_daily_usage)"
        )
    else:
        query += (
            " AND to_regclass('app.openai_daily_usage') IS NULL"
            " AND to_regclass('app.openai_usage_30d') IS NULL"
        )
    require(
        subprocess.check_output(
            [*prefix, "psql", *connection, "-XAt", "-v", "ON_ERROR_STOP=1", "-c", query]
        ).strip()
        == b"t",
        "additional database, audit, macro evidence activity or usage activity, reconcile manually",
    )
    # Both toolchains use PostgreSQL 17.12. Pin only the random psql wrapper
    # for repeatable comparison. The stream is hashed, never saved or executed.
    command = [
        *prefix,
        "pg_dump",
        *connection,
        "--data-only",
        "--restrict-key=FertileDataComparison",
        "--exclude-table=fertile_web._sqlx_migrations",
        "--exclude-table=app.subaccount_execution_audit",
        "--exclude-table=app.subaccount_execution_audit_audit_id_seq",
    ]
    if mode in ("macro", "usage"):
        command.append("--exclude-table=app.macro_evidence")
    if mode == "usage":
        # Never exclude the calendar or its budget. A migration that rewrites
        # a budget_exhausted marker must block both live and stopped checks.
        command.append("--exclude-table=app.openai_daily_usage")
    with subprocess.Popen(command, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL) as dump:
        assert dump.stdout is not None
        result = hashlib.sha256()
        while chunk := dump.stdout.read(1024 * 1024):
            result.update(chunk)
        require(dump.wait() == 0, "Web data comparison failed")
    return result.hexdigest()


def cold_web_data(source, mode):
    """Recheck a stopped backup in isolation, including writes racing the drain."""
    with tempfile.TemporaryDirectory(dir=ROOT / "backups") as temp:
        sandbox = Path(temp)
        database = sandbox / "postgres"
        shutil.copytree(source, database, symlinks=True)
        require(tool_files(database) == tool_files(source), "PostgreSQL staging copy changed")
        # A private, short socket path also works for long installation roots.
        with tempfile.TemporaryDirectory(dir="/tmp", prefix="fer-pg-") as socket:
            port = int(settings().get("FERTILE_POSTGRES_PORT", 5432))
            env_path = ACTIVE / "runtime/env.sh"
            ctl = [
                "/bin/bash",
                "-ec",
                'source "$1"; shift; exec pg_ctl "$@"',
                "fertile",
                env_path if env_path.exists() else ROOT / "env.sh",
                "-D",
                database,
                "-s",
                "-w",
            ]
            # The installation root is validated by admin_host.safe_root.
            options = (
                f"-h '' -k {socket} -p {port} -c data_directory={database} "
                "-c default_transaction_read_only=on -c autovacuum=off"
            )
            subprocess.run(
                [*ctl, "-o", options, "-l", sandbox / "postgres.log", "start"], check=True
            )
            try:
                return web_data(mode, socket)
            finally:
                subprocess.run([*ctl, "-m", "fast", "stop"], check=True)


def verify_archive(name, expected):
    path = snapshot(name)
    require(path.resolve() == path, "unsafe archive")
    require(snapshot_index(path, ("data",)) == expected, "backup changed, refusing rollback")
    pg = path / "data/postgres"
    require(
        (pg / "PG_VERSION").read_text().strip() == "17" and not (pg / "postmaster.pid").exists(),
        "expected a stopped PostgreSQL 17 archive",
    )
    return pg


def restore_postgres(old, old_digest, transition, current_digest, approved_data, layout="audit"):
    """Promote a checked copy. No old process opens the migrated PostgreSQL files."""
    require(layout in REPLAY_LAYOUTS, "unknown rollback layout")
    ensure_clear(drained=True)
    require(old != transition, "refusing to overwrite the migration snapshot")
    source = verify_archive(old, old_digest)
    saved = verify_archive(transition, current_digest)
    data = ROOT / "data"
    current = data / "postgres"
    folder = snapshot(transition)
    staged = folder / "restored-postgres"
    kept = folder / "migrated-postgres"
    require(not os.path.lexists(kept) and not os.path.lexists(staged), "restore already staged")
    require(
        cold_web_data(source, "legacy") == approved_data == cold_web_data(saved, layout),
        "stopped PostgreSQL snapshots differ, reconcile manually",
    )
    with guard_data(data) as verify:
        require(not (current / "postmaster.pid").exists(), "PostgreSQL must be stopped")
        # Keep the new research inbox and queues in place. Restoring the
        # entire pre-upgrade data tree would lose newly registered requests.
        shutil.copytree(source, staged, symlinks=True)
        require(tool_files(staged) == tool_files(source), "isolated PostgreSQL copy changed")
        verify_archive(old, old_digest)
        require(tool_files(current) == tool_files(saved), "PostgreSQL changed after backup")
        verify()
        os.sync()
        current.rename(kept)
        sync(folder)
        sync(data)
        staged.rename(current)
        sync(folder)
        sync(data)
        verify()


def check_restore(name, expected, before, layout):
    """Compare the stopped cluster to a known business baseline prior to rollback."""
    saved = verify_archive(name, expected)
    current = ROOT / "data/postgres"
    require(not (current / "postmaster.pid").exists(), "PostgreSQL must be stopped")
    if tool_files(current) == tool_files(saved):
        return
    blocked = "数据库已改变，保留两版数据，须在隔离目标上恢复并对账"
    require(before and layout in REPLAY_LAYOUTS, blocked)
    require(cold_web_data(saved, "legacy") == before, blocked)
    for mode in (layout, "legacy"):
        try:
            observed = cold_web_data(current, mode)
        except (ValueError, subprocess.CalledProcessError):
            continue
        require(observed == before, blocked)
        return
    raise ValueError(blocked)


def restore(name, expected, before=None, layout=""):
    """Only while stopped. Retain every byte of the failed cluster under a separate name."""
    path = snapshot(name)
    kept = path / "failed-data"
    current = ROOT / "data"
    staging = path / "restore"
    archive = path / "data"
    with ExitStack() as guards:
        # Re-enter after either rename with the same protections. A child can
        # still refer to an inode under failed-data even when data is absent.
        check_archive = guards.enter_context(guard_data(archive))
        check_kept = guards.enter_context(guard_data(kept))
        check_current = guards.enter_context(guard_data(current))
        require(snapshot_index(path, ("data",)) == expected, "backup changed, refusing rollback")
        inbox = archived_inbox(archive)
        coordinator = coordinator_version(archive)

        def verify_history(data):
            require(not (data / "postgres/postmaster.pid").exists(), "PostgreSQL must be stopped")
            unchanged_jobs(data, archive)
            require(archived_inbox(data) == inbox, "research inbox changed, reconcile manually")
            require(
                coordinator_version(data) == coordinator,
                "Drive coordinator changed, reconcile manually",
            )

        moved = kept.exists()
        if before is not None and not moved:
            check_restore(name, expected, before, layout)
        check_old = check_kept if moved else check_current
        verify_history(kept if moved else current)
        if moved and current.exists():
            verify_history(current)
            require(
                snapshot_index(ROOT, ("data",), checked_inbox=True)
                == snapshot_index(path, ("data",), checked_inbox=True),
                "verify restored state before restart",
            )
            check_archive()
            check_kept()
            check_current()
            return
        if not moved and not os.path.lexists(staging):
            # Do not overwrite a partially copied tree or the trusted snapshot
            # on a retry. Only expose a complete, synced copy for the swap.
            with tempfile.TemporaryDirectory(dir=path) as temp:
                copied = Path(temp)
                shutil.copytree(path / "data", copied / "data", symlinks=True)
                require(snapshot_index(copied, ("data",)) == expected, "restore copy failed")
                os.sync()
                copied.rename(staging)
                sync(path)
        check_staged = guards.enter_context(guard_data(staging / "data"))
        require(snapshot_index(staging, ("data",)) == expected, "interrupted restore needs review")
        verify_history(staging / "data")
        check_archive()
        check_kept()
        check_current()
        if not moved:
            current.rename(kept)
            # A handle opened just before rename may not yet have executed
            # any SQL. Probe the moved inode again before exposing new files.
            check_old(kept)
            sync(path)
            sync(ROOT)
        check_old(kept)
        check_staged()
        require(not os.path.lexists(current), "data reappeared during restore")
        (staging / "data").rename(current)
        check_staged(current)
        check_old(kept)
        sync(staging)
        sync(ROOT)
        require(snapshot_index(ROOT, ("data",)) == expected, "verify restored state before restart")
        verify_history(current)
        verify_history(kept)
        check_archive()
        check_old(kept)
        check_staged(current)


def switch(sha):
    release = selected(sha)
    require(not os.path.lexists(ACTIVE) or ACTIVE.is_symlink(), "current must be a symbolic link")
    with tempfile.TemporaryDirectory(dir=ROOT) as temp:
        link = Path(temp) / "current"
        link.symlink_to(Path("releases") / release.name)
        check_release_settings(ROOT, sha)
        link.replace(ACTIVE)
    sync(ROOT)


@contextmanager
def hold_admission():
    """Hold the real SQLite writer slot from the last idle check through worker handoff."""
    data = market_data(ROOT, settings())[1]
    with ExitStack() as guards:
        replay = data / JOBS
        require(replay.is_file(), "missing managed worker queue")
        identities = {}
        for name in QUEUES:
            path = data.parent / name
            pin = identities[path] = queue_identity(path)
            if pin:
                require(path.resolve() == path, "unsafe queue path")
                db = guards.enter_context(
                    closing(sqlite3.connect(path.as_uri() + "?mode=rw", uri=True, timeout=2))
                )
                db.execute("BEGIN IMMEDIATE")
        check = guards.enter_context(guard_queue(data.parent, stopped=False))

        def validate():
            check()
            require(
                all(queue_identity(p) == pin for p, pin in identities.items()),
                "queue replaced while admissions were paused",
            )
            require(
                queue_empty(data) and queue_empty(data.parent),
                "queued jobs or leases during handoff",
            )

        validate()
        yield validate
        validate()


def released_worker():
    data = market_data(ROOT, settings())[1]
    lock = data / JOBS.parent / "worker.lock"
    require(lock in queue_locks(data.parent, True), "worker lifetime lock unavailable")
    fd = os.open(lock, os.O_NOFOLLOW | os.O_RDONLY | os.O_NONBLOCK)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
    finally:
        os.close(fd)


def owns_lock(pid, path, access):
    proc = Path("/proc") / str(pid)
    for fd in (proc / "fd").iterdir():
        try:
            if fd.samefile(path):
                info = (proc / "fdinfo" / fd.name).read_text()
                if any(
                    line.startswith("lock:") and "FLOCK" in line and access in line
                    for line in info.splitlines()
                ):
                    return True
        except FileNotFoundError:
            continue
    return False


def replay_writer(pid=None):
    """Verify state ownership and both persistent writer locks or prove a clean sealed stop."""
    data = market_data(ROOT, settings())[1]
    state = data / "finance-state/collector"
    locks = (data / "catalog/.finance-collector/writer.lock", state / "writer.lock")
    report = json.loads((state / "status.json").read_bytes())
    marks = watermarks()
    require(
        report["source"] == "replay"
        and set(marks) == {row["instrument"] for row in report["instruments"]},
        "collector subscription mismatch",
    )
    if pid is None:
        require(
            report["state"] == "stopped" and report["buffered"] == 0,
            "collector did not acknowledge a drained shutdown",
        )
        with ExitStack() as guards:
            for path in (state, *locks):
                fd = os.open(path, os.O_NOFOLLOW | os.O_RDONLY | os.O_NONBLOCK)
                guards.callback(os.close, fd)
                fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
    else:
        require(
            report["state"] == "ready" and owns_lock(pid, state, "WRITE"),
            "collector lost its exclusive state lock",
        )
        # /proc/TID/children is optional on kernels without CHECKPOINT_RESTORE.
        children = []
        for proc in Path("/proc").iterdir():
            if not proc.name.isdecimal():
                continue
            try:
                fields = (proc / "stat").read_text(errors="replace").rsplit(")", 1)[1].split()
                if int(fields[1]) == pid:
                    children.append(int(proc.name))
            except (FileNotFoundError, ProcessLookupError, PermissionError):
                continue
        require(
            any(all(owns_lock(child, path, "WRITE") for path in locks) for child in children),
            "no single writer owns both persistent catalog locks",
        )
    return marks


def watermarks():
    settings()
    data = ROOT / "data/replay"
    state = data / "finance-state/collector"
    marker = json.loads((state / "catalog.json").read_bytes())
    require(
        marker == json.loads((data / "catalog/.finance-collector/source.json").read_bytes())
        and marker["source"] == "replay"
        and marker["spec"] == "1-MINUTE-LAST",
        "replay catalog identity mismatch",
    )
    rows = json.loads((state / "watermarks.json").read_bytes())
    require(
        isinstance(rows, dict)
        and rows
        and len(rows) <= 1000
        and all(
            re.fullmatch(r"[A-Za-z0-9_.-]{1,80}", k) and type(v) is int and 0 < v <= time.time_ns()
            for k, v in rows.items()
        ),
        "missing durable replay watermarks",
    )
    return rows


def catalog_window(start, end):
    # Only the unprivileged application interpreter can load the installed
    # Nautilus distribution. Use its normal Parquet reader for each bar type.
    require(start.keys() == end.keys(), "changed instrument set")
    code = """
import json, sys
from nautilus_trader.persistence.catalog.parquet import ParquetDataCatalog
catalog = ParquetDataCatalog(sys.argv[1])
start, end = json.load(sys.stdin)
counts = {}
for symbol, first in start.items():
    last = end[symbol]
    if not first < last or last-first > 86400*10**9:
        raise ValueError("invalid replay window")
    bars = catalog.bars(bar_types=[symbol + "-1-MINUTE-LAST-EXTERNAL"], start=first, end=last)
    stamps = sorted(b.ts_event for b in bars if first <= b.ts_event <= last)
    if stamps != list(range(first, last + 1, 60_000_000_000)) or stamps[-1] != last:
        raise ValueError("missing or duplicate replay bar")
    counts[symbol] = len(stamps)
print(json.dumps(counts))
"""
    result = subprocess.run(
        [ACTIVE / "runtime/venv/bin/python", "-I", "-B", "-c", code, ROOT / "data/replay/catalog"],
        input=json.dumps([start, end]),
        text=True,
        check=True,
        capture_output=True,
        timeout=50,
    )
    return json.loads(result.stdout)


def retire_pins(previous, target, *readers):
    require(ACTIVE.resolve(strict=True) == selected(target), "hot target not installed")
    selected(previous)
    path = ROOT / "config/service-releases.json"
    if not os.path.lexists(path):
        return
    require(path.resolve() == path and stat.S_ISREG(path.lstat().st_mode), "invalid pin file")
    require(
        json.loads(path.read_bytes())
        == {"version": 1, "base": previous, "services": dict.fromkeys(readers, target)},
        "service pins changed during upgrade",
    )
    path.unlink()
    sync(path.parent)


def managed_web_status(port):
    """Read the private readiness details as the service user, over loopback only."""
    require(1024 <= port <= 65535 and port != 8080, "invalid Web port")
    private = ROOT / "secrets"
    path = private / "web.env"
    require(
        private.resolve() == private
        and path.lstat().st_nlink == 1
        and path.lstat().st_size <= 8192,
        "invalid Web configuration",
    )
    token = read_settings(path, private=True).get("WEB_ADMIN_TOKEN", "")
    require(re.fullmatch(r"[A-Za-z0-9._~+/-]{32,512}=*", token), "invalid Web configuration")
    # HTTPConnection neither uses proxy settings nor follows redirects.
    with closing(HTTPConnection("127.0.0.1", port, timeout=10)) as client:
        client.request("GET", "/api/v1/system/status", headers={"Authorization": f"Bearer {token}"})
        with client.getresponse() as response:
            require(response.status == 200, "private Web status unavailable")
            raw = response.read(1024**2 + 1)
            require(len(raw) <= 1024**2, "unexpected Web status size")
            return json.loads(raw)


def main():
    require(os.getuid() != 0, "runtime operations require a service account")
    require(ROOT.resolve() == ROOT and ROOT.stat().st_uid == os.getuid(), "invalid root")
    os.umask(0o027)
    action, *args = sys.argv[1:]
    if action == "init":
        init(*args)
    elif action == "origin":
        set_origin(*args)
    elif action == "offline":
        install_offline(json.loads(Path(args[0]).read_bytes()))
    elif action == "switch":
        switch(*args)
    elif action == "verify":
        release = selected(args[0])
        receipt = json.loads(Path(args[1]).read_bytes()) if len(args) > 1 else None
        if receipt:
            require(runtime_seal(release) == receipt["runtime"], "installed platform changed")
        check_release(release, receipt["manifest"] if receipt else None)
    elif action == "seal":
        print(runtime_seal(selected(args[0])))
    elif action == "web-status":
        print(json.dumps(managed_web_status(int(args[0]))))
    elif action == "ledger":
        cfg = settings()
        port = int(cfg.get("FERTILE_POSTGRES_PORT", 5432))
        env_path = ACTIVE / "runtime/env.sh"
        env_path = env_path if env_path.exists() else ROOT / "env.sh"
        query = (
            "SELECT version,encode(checksum,'hex'),success FROM "
            "fertile_web._sqlx_migrations ORDER BY version"
        )
        subprocess.run(
            [
                "/bin/bash",
                "-ec",
                'source "$1"; shift; exec psql "$@"',
                "fertile",
                env_path,
                "-XAt",
                "-v",
                "ON_ERROR_STOP=1",
                "-h",
                ROOT / "run/postgres",
                "-p",
                str(port),
                "-d",
                "web",
                "-c",
                query,
            ],
            check=True,
        )
    elif action == "check-pins":
        require(
            not os.path.lexists(ROOT / "config/service-releases.json"),
            "review existing service pins before a stack handoff",
        )
    elif action == "retire-pins":
        retire_pins(*args)
    elif action == "watermarks":
        print(json.dumps(watermarks()))
    elif action == "catalog-window":
        print(json.dumps(catalog_window(*map(json.loads, args))))
    elif action == "upgrade-safety":
        upgrade_safety()
    elif action == "safety":
        ensure_clear()
    elif action == "drain":
        limit = time.monotonic() + 90
        while not quiescent():
            require(time.monotonic() < limit, "backtests still in flight")
            time.sleep(1)
    elif action == "backup":
        backup(*args)
    elif action == "web-data":
        require(len(args) == 1, "expected a single Web data layout")
        print(web_data(args[0]))
    elif action == "verify-archive":
        verify_archive(*args)
    elif action == "restore-postgres":
        restore_postgres(*args)
    elif action == "snapshot-size":
        print(sum(p.lstat().st_size for d in ("data", "config", "secrets") for p in tree(ROOT / d)))
    elif action == "restore":
        restore(*args)
    else:
        raise ValueError("invalid runtime action")


if __name__ == "__main__":
    main()
