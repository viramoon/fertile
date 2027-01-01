"""System privilege boundary for an explicitly selected, local systemd deployment."""

from contextlib import contextmanager
import fcntl
import grp
import json
import os
from pathlib import Path
import platform
import pwd
import re
import shutil
import socket
import stat
import subprocess
import sys
import tempfile
import time
import uuid

from release_control import CONTROL, SUPPORTED, controller_id, write_control
from release_identity import COMMIT, DIGEST, require
from runtime_root import read_settings

LIB = Path("/usr/local/lib/fertile")
STATE = LIB / "state"
LAUNCHER = Path("/usr/local/bin/fertile")
SOURCE = Path("/opt/fertile-src")
USER = "fertile"
SHELL_PATH = "/usr/sbin:/usr/bin:/sbin:/bin"
SAFE = {"PATH": SHELL_PATH, "LANG": "C.UTF-8", "HOME": "/root"}
SYSTEM_PYTHON = ["/usr/bin/python3", "-I", "-B"]
ROOT = Path("/var/lib/fertile")
CONTROL_ROOT = Path(__file__).resolve().parents[1]


def check_os(os_release, arch):
    pair = os_release["ID"], os_release["VERSION_ID"]
    require(pair in SUPPORTED and arch == "x86_64", "仅支持 Debian 12 或 Ubuntu 24.04 x86_64")
    return pair


def safe_root(value):
    path = Path(value)
    require(
        path.is_absolute()
        and path == path.resolve()
        and len(path.parts) >= 3
        and re.fullmatch(r"/[A-Za-z0-9_./-]+", str(path))
        and not any(
            path.is_relative_to(p) or p.is_relative_to(path)
            for p in (
                LIB,
                LAUNCHER,
                SOURCE,
                Path("/etc"),
                Path("/proc"),
                Path("/dev"),
                Path("/sys"),
                Path("/run"),
                Path("/root"),
            )
        ),
        "安装根必须是独立、无符号链接的绝对路径",
    )
    require(
        len(os.fsencode(path / "run/postgres/.s.PGSQL.65535")) < 108,
        "安装路径过长，无法创建 PostgreSQL Unix socket",
    )
    for parent in reversed(path.parents):
        if parent.exists():
            trusted(parent)
    return path


def trusted(path):
    info = path.lstat()
    require(
        stat.S_ISDIR(info.st_mode)
        and info.st_uid == 0
        and not info.st_mode & 0o022
        and path.resolve() == path,
        f"需要 root 管理的安全目录 {path}",
    )


def protected(path):
    for parent in [*reversed(path.parents), path]:
        if not os.path.lexists(parent):
            parent.mkdir(mode=0o755)
        trusted(parent)


def atomic(path, contents, mode=0o644):
    trusted(path.parent)
    with tempfile.NamedTemporaryFile(dir=path.parent, delete=False) as out:
        out.write(contents)
        os.fchmod(out.fileno(), mode)
        out.flush()
        os.fsync(out.fileno())
    os.replace(out.name, path)
    sync(path.parent)


def sync(path):
    fd = os.open(path, os.O_DIRECTORY | os.O_NOFOLLOW)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


def save(path, value, mode=0o644):
    atomic(path, (json.dumps(value, sort_keys=True, indent=2) + "\n").encode(), mode)


def public_config():
    directory = ROOT / "config"
    path = directory / "runtime.env"
    if not os.path.lexists(path):
        return {}
    require(directory.resolve() == directory and path.stat().st_size < 65536, "unsafe runtime.env")
    settings = read_settings(path)
    return {
        k: v
        for k, v in settings.items()
        if k
        in (
            "FINANCE_API_PORT",
            "FINANCE_COLLECTOR_PORT",
            "WEB_PORT",
            "FERTILE_POSTGRES_PORT",
            "FERTILE_PROFILE",
            "FERTILE_MARKET_SOURCE",
        )
    }


def ports(settings):
    values = [
        int(settings.get(k, v))
        for k, v in (
            ("WEB_PORT", 8090),
            ("FINANCE_API_PORT", 8081),
            ("FINANCE_COLLECTOR_PORT", 8082),
        )
    ]
    require(
        all(1024 <= p < 65536 and p != 8080 for p in values) and len(set(values)) == 3,
        "端口无效、重复或占用了保留的 8080",
    )
    return values


def free_ports(values, *, reuse=True):
    for port in values:
        with socket.socket() as sock:
            try:
                if reuse:
                    sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
                sock.bind(("127.0.0.1", port))
                sock.listen(1)
            except OSError as reason:
                raise ValueError(f"请先释放端口 127.0.0.1:{port} 或调整 runtime.env") from reason


def resources(path, source, extra=0):
    while not path.exists():
        path = path.parent
    cpu = os.cpu_count() or 0
    ram = os.sysconf("SC_PHYS_PAGES") * os.sysconf("SC_PAGE_SIZE") // (1024**2)
    free = shutil.disk_usage(path).free
    mib = 1024**2
    disk = (40 if source else 6) * 1024 * mib + extra
    require(cpu >= 2 and ram >= (13500 if source else 2400), "CPU 或物理内存不足")
    require(free >= disk, f"磁盘不足，{path} 需要至少 {(disk + mib - 1) // mib} MiB 可用空间")
    print(f"{cpu} CPU, {ram} MiB RAM, {free // mib} MiB free on {path}", flush=True)


def packages(source):
    distro, _ = check_os(platform.freedesktop_os_release(), platform.machine())
    wanted = [
        "ca-certificates",
        "curl",
        "openssl",
        "python3",
        "tar",
        "zstd",
        "util-linux",
        "libstdc++6",
        "libgcc-s1",
        "zlib1g",
        "libssl3t64" if distro == "ubuntu" else "libssl3",
    ]
    if source:
        wanted.extend(
            [
                "git",
                "build-essential",
                "xz-utils",
                "bzip2",
                "pkg-config",
                "libssl-dev",
                "zlib1g-dev",
                "libtinfo6",
                "libxml2",
                "libz3-4",
                "bison",
                "flex",
                "xvfb",
                "xauth",
                "x11-utils",
                "unzip",
                "libxi6",
                "libxrender1",
                "libxtst6",
                "libxext6",
                "libfontconfig1",
                "fonts-liberation",
                "libnss3",
                "libxrandr2",
                "libxkbcommon0",
                "libxcomposite1",
                "libxdamage1",
                "libxfixes3",
                "libgbm1",
                "libgl1",
            ]
        )
        wanted.extend(
            ["libgtk-3-0t64", "libasound2t64"]
            if distro == "ubuntu"
            else ["libgtk-3-0", "libasound2"]
        )
    return missing_packages(wanted)


def setup_packages(gateway=False):
    wanted = ["rclone", "python3-cryptography"]
    if gateway:
        distro, _ = check_os(platform.freedesktop_os_release(), platform.machine())
        # Match bootstrap-box.sh. The only local compilation is the loopback policy.
        wanted.extend(
            [
                "gcc",
                "libc6-dev",
                "xvfb",
                "xauth",
                "x11-utils",
                "unzip",
                "libxi6",
                "libxrender1",
                "libxtst6",
                "libxext6",
                "libfontconfig1",
                "fonts-liberation",
                "libnss3",
                "libxrandr2",
                "libxkbcommon0",
                "libxcomposite1",
                "libxdamage1",
                "libxfixes3",
                "libgbm1",
                "libgl1",
                "libgtk-3-0t64" if distro == "ubuntu" else "libgtk-3-0",
                "libasound2t64" if distro == "ubuntu" else "libasound2",
            ]
        )
    return missing_packages(wanted)


def missing_packages(wanted):
    status = subprocess.run(
        ["dpkg-query", "-W", "-f=" + "$" + "{Package} $" + "{Status}\n", *wanted],
        env=SAFE,
        capture_output=True,
        text=True,
    )
    installed = {
        row.split()[0] for row in status.stdout.splitlines() if row.endswith("install ok installed")
    }
    return sorted(set(wanted) - installed)


def launch_environ():
    """The environment as exec'd; Python's C locale coercion rewrites os.environ."""
    try:
        raw = Path("/proc/self/environ").read_bytes()
    except OSError:
        return dict(os.environ)
    pairs = (item.split("=", 1) for item in os.fsdecode(raw).split("\0") if "=" in item)
    return dict(pairs)


def plain_terminal(environ=None):
    """Whether the caller chose a terminal that cannot show UTF-8 Chinese text."""
    env = launch_environ() if environ is None else environ
    if env.get("TERM") in ("dumb", "linux"):
        return True
    for key in ("LC_ALL", "LC_CTYPE", "LANG"):
        if env.get(key):
            return not re.search(r"utf-?8", env[key], re.IGNORECASE)
    return False


def say(chinese, english):
    return english if plain_terminal() else chinese


APT_LOCK_WAIT = 600
APT_LOCK_POLL = 5
# apt runs under LANG=C.UTF-8 without translations, so these messages are stable.
APT_LOCK_BUSY = (
    "Could not get lock",
    "Unable to acquire the dpkg frontend lock",
    "Unable to lock directory",
    "Unable to lock the administration directory",
)
APT_NOT_LOCK = ("Permission denied", "are you root?", "dpkg was interrupted")
APT_HOLDER = re.compile(r"held by process ([0-9]+) \(([^)\n]{1,64})\)")


class AptLockTimeout(RuntimeError):
    """Another package manager kept the apt or dpkg lock for the whole wait."""


def apt_lock_busy(code, stderr):
    return (
        code == 100
        and any(text in stderr for text in APT_LOCK_BUSY)
        and not any(text in stderr for text in APT_NOT_LOCK)
    )


def apt_lock_holder(stderr):
    match = APT_HOLDER.search(stderr)
    if not match:
        return say(
            "其他软件包进程（如系统自动更新）", "another package process (e.g. system updates)"
        )
    name = re.sub(r"[^A-Za-z0-9_.+-]", "", match[2]) or "?"
    return say(f"{name}（PID {match[1]}）", f"{name} (PID {match[1]})")


def apt_get(args, env, deadline):
    """Run apt-get, waiting for a busy package lock until ``deadline``."""
    waiting = False
    while True:
        result = subprocess.run(
            ["apt-get", *args], env=env, stderr=subprocess.PIPE, text=True, errors="replace"
        )
        if not apt_lock_busy(result.returncode, result.stderr):
            sys.stderr.write(result.stderr)
            if waiting:
                print(
                    say("软件包锁已释放，继续执行", "Package lock released, continuing"), flush=True
                )
            if result.returncode:
                raise subprocess.CalledProcessError(result.returncode, result.args)
            return
        holder = apt_lock_holder(result.stderr)
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            raise AptLockTimeout(
                say(
                    f"等待软件包锁已达 {APT_LOCK_WAIT} 秒，{holder}仍在占用。"
                    "请等系统更新结束后原地重试，不要删除锁文件或结束更新进程",
                    f"Package lock still held by {holder} after {APT_LOCK_WAIT}s. "
                    "Retry in place after system updates finish; do not delete lock files "
                    "or kill the update process",
                )
            )
        if not waiting:
            print(
                say(
                    f"{holder}正在占用软件包锁，最多等待 {APT_LOCK_WAIT} 秒，释放后自动继续。"
                    "安装器不会删除锁文件、结束进程或停用系统更新",
                    f"{holder} holds the package lock. Waiting up to {APT_LOCK_WAIT}s and "
                    "continuing automatically. Lock files, processes and system updates "
                    "are left untouched",
                ),
                flush=True,
            )
            waiting = True
        time.sleep(min(APT_LOCK_POLL, remaining))


def install_dependencies(missing):
    if not missing:
        return
    args = ["-o", "Acquire::Retries=5", "-o", "Acquire::http::Timeout=30"]
    env = {**SAFE, "DEBIAN_FRONTEND": "noninteractive"}
    # One bounded wait covers both steps so a busy host cannot double the limit.
    deadline = time.monotonic() + APT_LOCK_WAIT
    apt_get([*args, "-o", "APT::Update::Error-Mode=any", "update"], env, deadline)
    apt_get([*args, "install", "--no-install-recommends", "-y", *missing], env, deadline)


def account():
    try:
        user = pwd.getpwnam(USER)
    except KeyError:
        subprocess.run(
            [
                "useradd",
                "--system",
                "--user-group",
                "--home-dir",
                ROOT,
                "--no-create-home",
                "--shell",
                "/usr/sbin/nologin",
                USER,
            ],
            env=SAFE,
            check=True,
        )
        user = pwd.getpwnam(USER)
    groups = {grp.getgrgid(gid).gr_name for gid in os.getgrouplist(USER, user.pw_gid)}
    require(
        user.pw_uid != 0
        and user.pw_gid != 0
        and grp.getgrnam(USER).gr_gid == user.pw_gid
        and not groups.intersection({"root", "sudo", "wheel", "docker", "lxd"}),
        "fertile 必须是无特权专用账户和同名组",
    )
    return user


def prepare_root(path, user):
    protected(path.parent)
    path.mkdir(mode=0o750, exist_ok=True)
    fd = os.open(path, os.O_DIRECTORY | os.O_NOFOLLOW)
    try:
        info = os.fstat(fd)
        if info.st_uid == 0:
            # Only the empty installation skeleton can change hands.
            require(
                set(os.listdir(fd)) <= {"cache", "tools", "logs", "run"},
                "已有 root 管理的数据，请先审查现有目录和备份，禁止递归更改所有者",
            )
            os.fchmod(fd, 0o750)
            os.fchown(fd, user.pw_uid, user.pw_gid)
        else:
            require(
                info.st_uid == user.pw_uid
                and not info.st_mode & 0o022
                and info.st_mode & 0o700 == 0o700,
                "运行目录所有者或权限不正确",
            )
        for name in ("cache", "tools", "logs", "run"):
            if name not in os.listdir(fd):
                continue
            child = os.open(name, os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=fd)
            try:
                if os.fstat(child).st_uid == 0:
                    require(
                        name == "cache" or not os.listdir(child), f"请先审查 root 所有的 {name}"
                    )
                    held = f"{name}.held-{uuid.uuid4().hex}"
                    os.rename(name, held, src_dir_fd=fd, dst_dir_fd=fd)
                    print(f"保留原有 root 目录 {held}，新目录将由服务账户创建")
            finally:
                os.close(child)
    finally:
        os.close(fd)


def user(*command, capture=False, stdin=None, timeout=None):
    env = [
        "env",
        "-i",
        f"HOME={ROOT}",
        f"USER={USER}",
        f"LOGNAME={USER}",
        f"PATH={SHELL_PATH}",
        "LANG=C.UTF-8",
        "PYTHONDONTWRITEBYTECODE=1",
        f"FERTILE_ROOT={ROOT}",
        "FERTILE_PROFILE=stable",
    ]
    if plain_terminal():
        env.append("FERTILE_PLAIN_TERMINAL=1")
    if os.geteuid() == 0:
        env = ["runuser", "-u", USER, "--", *env]
    else:
        require(os.geteuid() == pwd.getpwnam(USER).pw_uid, "请使用 sudo fertile")
    result = subprocess.run(
        [*env, *command],
        cwd="/",
        env=SAFE,
        check=True,
        stdin=stdin,
        stdout=subprocess.PIPE if capture else None,
        timeout=timeout,
    )
    return result.stdout.decode().strip() if capture else ""


def helper(*args, **kwargs):
    return user(*SYSTEM_PYTHON, CONTROL_ROOT / "scripts/install_runtime.py", *args, **kwargs)


def deploy_control(source, expected=None):
    if expected is None:
        expected = controller_id(source)
    require(DIGEST.fullmatch(expected), "invalid controller digest")
    base = LIB / "controllers"
    protected(base)
    target = base / expected
    if not target.exists():
        with tempfile.TemporaryDirectory(dir=base) as staging:
            folder = Path(staging)
            if source.is_dir():
                for item in CONTROL:
                    (folder / item).parent.mkdir(parents=True, exist_ok=True)
                    shutil.copyfile(source / item, folder / item)
            else:
                write_control(source, folder)
            for path in folder.rglob("*"):
                path.chmod(0o755 if path.is_dir() else 0o644)
            folder.chmod(0o755)
            require(controller_id(folder) == expected, "unexpected verified controller")
            folder.rename(target)
            sync(base)
    trusted(target)
    require(controller_id(target) == expected, "controller changed")
    return target


def launcher(controller):
    # Rolling the application back to a pre-handoff receipt must not remove the
    # only controller capable of recovering the current transaction protocol.
    if not (controller / "scripts/controller-protocol.json").exists():
        controller = CONTROL_ROOT
    write_launcher(LAUNCHER, controller, '"$@"')


def recovery_launcher(controller):
    write_launcher(LAUNCHER.with_name("fertile-recover"), controller, "recover")


def write_launcher(path, controller, arguments):
    protected(path.parent)
    require(not path.is_symlink(), "请检查已有的管理命令符号链接")
    mark = "# managed by fertile installer v1"
    if path.exists():
        require(
            path.is_file()
            and path.stat().st_uid == 0
            and mark in path.read_text().splitlines()[:2],
            "请先保存并移开其他来源的 /usr/local/bin/fertile",
        )
    content = (
        f"#!/bin/sh\n{mark}\n"
        f"exec /usr/bin/python3 -I -B {controller}/scripts/fertile_admin.py {arguments}\n"
    )
    atomic(path, content.encode(), 0o755)


@contextmanager
def lock(path, service=False):
    flags = os.O_NOFOLLOW | os.O_NONBLOCK | os.O_CLOEXEC
    if service:
        fd = os.open(path.parent, flags | os.O_DIRECTORY)
        try:
            descriptor = os.open(path.name, flags | os.O_RDONLY, dir_fd=fd)
        finally:
            os.close(fd)
    else:
        trusted(path.parent)
        descriptor = os.open(path, flags | os.O_CREAT | os.O_RDWR, 0o600)
    try:
        info = os.fstat(descriptor)
        require(
            stat.S_ISREG(info.st_mode)
            and info.st_nlink == 1
            and info.st_uid == (pwd.getpwnam(USER).pw_uid if service else 0),
            "unsafe lock file",
        )
        try:
            fcntl.flock(descriptor, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError as error:
            raise RuntimeError("已有安装、构建、升级或恢复操作，稍后重试") from error
        yield descriptor
    finally:
        os.close(descriptor)
