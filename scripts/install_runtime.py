"""Only the service UID may unpack, build, access service data or run application code."""

from contextlib import ExitStack, closing, contextmanager
import fcntl
import json
import os
from pathlib import Path
import re
import shutil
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


def init():
    for name in ("releases", "tools", "tools/production", "logs", "run", "config", "data", "cache"):
        directory(ROOT / name)
    for name in ("secrets", "backups"):
        directory(ROOT / name, 0o700)
    for path, contents, mode in (
        (CONFIG, ENV, 0o640),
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


def platform_env(tools):
    return {
        "PATH": f"{tools}/bin:{tools}/python/bin:{tools}/postgres/bin:/usr/bin:/bin",
        "LD_LIBRARY_PATH": f"{tools}/postgres/lib:{tools}/python/lib",
        "PYTHONDONTWRITEBYTECODE": "1",
        "UV_PYTHON_DOWNLOADS": "never",
        "UV_OFFLINE": "1",
        "FERTILE_ROOT": str(ROOT),
    }


def runtime_seal(release):
    """Bind host-specific launchers, libraries and interpreters after relocation.

    Application modules and binaries have independent, portable manifest digests.
    Ignore interpreter bytecode generated at first start.
    """
    registered = {}
    tools = PLATFORM / release.name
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


def install_environments(stage, release, tools):
    env = {**os.environ, **platform_env(tools)}
    executable = tools / "python/bin/python3.12"
    uv = [tools / "bin/uv", "--offline", "--no-cache", "--no-config"]
    for group in ("venv", "supervisor"):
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


def tree(folder):
    require(folder.resolve() == folder and folder.is_dir(), f"unsafe directory {folder}")
    for base, dirs, files in os.walk(folder, onerror=raise_error):
        for name in sorted(dirs + files):
            path = Path(base) / name
            info = path.lstat()
            require(
                stat.S_ISREG(info.st_mode) or stat.S_ISDIR(info.st_mode),
                f"unsupported link or device in {folder}",
            )
            require(
                info.st_uid == os.getuid() and info.st_dev == folder.stat().st_dev,
                "foreign owner or nested mount, use manual backup",
            )
            yield path


def raise_error(error):
    raise error


def snapshot_index(base, names):
    items = {}
    for name in names:
        folder = base / name
        for path in tree(folder):
            info = path.stat()
            items[str(path.relative_to(base))] = [
                stat.S_IMODE(info.st_mode),
                digest(path) if path.is_file() else "dir",
            ]
    return fingerprint(items)


def queue_locks(data, stopped):
    """Find both names of an execution guard, even after the lease row is gone."""
    directory = data / "replay/finance-state/backtests"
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

    def verify():
        if queue_locks(data, stopped) != locks:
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
            return queue_empty(data)
    except (BlockingIOError, FileNotFoundError):
        # A finishing worker may move or remove a guard. Retry during the drain.
        return False


def queue_empty(data):
    path = data / "finance-state/backtests/jobs.sqlite3"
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


def backup(name):
    ensure_clear(drained=True)
    require(not (ROOT / "data/postgres/postmaster.pid").exists(), "PostgreSQL is still active")
    require(not os.path.ismount(ROOT / "data"), "external mount requires manual recovery")
    with guard_queue(ROOT / "data") as verify:
        require(queue_empty(ROOT / "data/replay"), "backtests still in flight")
        copy_backup(name, verify)


def copy_backup(name, verify):
    data = ("data", "config", "secrets")
    before = snapshot_index(ROOT, data)
    path = snapshot(name)
    path.mkdir(mode=0o700)
    for item in data:
        shutil.copytree(ROOT / item, path / item, symlinks=True)
    require(snapshot_index(path, data) == before, "backup verification failed")
    checksum = snapshot_index(path, ("data",))
    verify()
    (path / "checksums.json").write_text(json.dumps({"backup": before, "data": checksum}))
    # Commit the entire stopped snapshot to disk before any migration is attempted.
    os.sync()
    print(checksum)


def restore(name, expected):
    """Only while stopped. Retain every byte of the failed cluster under a separate name."""
    path = snapshot(name)
    kept = path / "failed-data"
    current = ROOT / "data"
    staging = path / "restore"
    with ExitStack() as guards:
        # Re-enter after either rename with the same protections. A child can
        # still refer to an inode under failed-data even when data is absent.
        guards.enter_context(guard_queue(path / "data"))
        guards.enter_context(guard_queue(kept))
        check_current = guards.enter_context(guard_queue(current))
        require(snapshot_index(path, ("data",)) == expected, "backup changed, refusing rollback")
        require(not (current / "postgres/postmaster.pid").exists(), "PostgreSQL must be stopped")
        if not kept.exists() and not os.path.lexists(staging):
            # Do not overwrite a partially copied tree or the trusted snapshot
            # on a retry. Only expose a complete, synced copy for the swap.
            with tempfile.TemporaryDirectory(dir=path) as temp:
                copied = Path(temp)
                shutil.copytree(path / "data", copied / "data", symlinks=True)
                require(snapshot_index(copied, ("data",)) == expected, "restore copy failed")
                os.sync()
                copied.rename(staging)
                sync(path)
        if not kept.exists() or not current.exists():
            check_staged = guards.enter_context(guard_queue(staging / "data"))
            require(
                snapshot_index(staging, ("data",)) == expected, "interrupted restore needs review"
            )
            if not kept.exists():
                check_current()
                current.rename(kept)
                sync(path)
                sync(ROOT)
            check_staged()
            (staging / "data").rename(current)
            sync(staging)
            sync(ROOT)
        require(snapshot_index(ROOT, ("data",)) == expected, "verify restored state before restart")


def switch(sha):
    release = selected(sha)
    require(not os.path.lexists(ACTIVE) or ACTIVE.is_symlink(), "current must be a symbolic link")
    with tempfile.TemporaryDirectory(dir=ROOT) as temp:
        link = Path(temp) / "current"
        link.symlink_to(Path("releases") / release.name)
        check_release_settings(ROOT, sha)
        link.replace(ACTIVE)
    sync(ROOT)


def main():
    require(os.getuid() != 0, "runtime operations require a service account")
    require(ROOT.resolve() == ROOT and ROOT.stat().st_uid == os.getuid(), "invalid root")
    os.umask(0o027)
    action, *args = sys.argv[1:]
    if action == "init":
        init()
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
    elif action == "safety":
        ensure_clear()
    elif action == "drain":
        limit = time.monotonic() + 90
        while not quiescent():
            require(time.monotonic() < limit, "backtests still in flight")
            time.sleep(1)
    elif action == "backup":
        backup(*args)
    elif action == "snapshot-size":
        print(sum(p.stat().st_size for d in ("data", "config", "secrets") for p in tree(ROOT / d)))
    elif action == "restore":
        restore(*args)
    else:
        raise ValueError("invalid runtime action")


if __name__ == "__main__":
    main()
