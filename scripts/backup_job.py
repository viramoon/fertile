"""Bound a single scheduled backup and reap its descendants on Linux."""

import fcntl
import os
from pathlib import Path
import signal
import subprocess
import sys
import time

JOB_ENV = "FERTILE_HEALTHWATCH_BACKUP_JOB"
TIMEOUT = 124
INTERRUPTED = 125
TERM_GRACE = 3
CHECK_INTERVAL = 0.2


def adopted_children():
    """List only children owned by this single-threaded subreaper."""
    try:
        return [int(pid) for pid in Path("/proc/thread-self/children").read_text().split()]
    except FileNotFoundError:
        # Linux kernels without CONFIG_PROC_CHILDREN still expose the parent
        # in /proc/<pid>/stat. Use this fallback only during forced cleanup.
        children = []
        owner = str(os.getpid()).encode()
        for entry in Path("/proc").iterdir():
            if entry.name.isdecimal():
                try:
                    fields = (entry / "stat").read_bytes().rpartition(b") ")[2].split()
                except OSError:
                    continue
                if len(fields) > 1 and fields[1] == owner:
                    children.append(int(entry.name))
        return children


def reap(worker):
    """Return whether this single scheduled job still has live children."""
    while True:
        try:
            pid, status = os.waitpid(-1, os.WNOHANG)
        except ChildProcessError:
            return False
        if pid == 0:
            return True
        if worker is not None and pid == worker.pid:
            worker.returncode = os.waitstatus_to_exitcode(status)


def cleanup(worker):
    deadline = time.monotonic() + TERM_GRACE
    signaled = {}
    while reap(worker):
        sig = signal.SIGTERM if time.monotonic() < deadline else signal.SIGKILL
        # Never target a group after its leader has been reaped. A detached
        # helper or survivor becomes our direct child as its own parent exits.
        if worker is not None and worker.returncode is None:
            children = [-worker.pid]
        else:
            children = adopted_children()
        for pid in children:
            if signaled.get(pid) == sig:
                continue
            try:
                os.kill(pid, sig)
            except ProcessLookupError:
                pass
            signaled[pid] = sig
        time.sleep(0.05)


def subreaper():
    import ctypes

    # PR_SET_CHILD_SUBREAPER. Adopt helpers even if they create a new session.
    prctl = ctypes.CDLL(None).prctl
    if prctl(36, 1, 0, 0, 0) != 0:
        raise OSError("cannot supervise backup children")
    return prctl


def protect_worker(guardian):
    """Keep the inherited lease until our children exit even if the guardian dies."""

    def lost_guardian(*_):
        if os.getppid() == guardian:
            return
        signal.signal(signal.SIGUSR1, signal.SIG_IGN)
        try:
            cleanup(None)
        finally:
            os._exit(INTERRUPTED)

    prctl = subreaper()
    signal.signal(signal.SIGUSR1, lost_guardian)
    signal.pthread_sigmask(signal.SIG_UNBLOCK, {signal.SIGUSR1})
    # PR_SET_PDEATHSIG only catches future exits. Check the original parent
    # afterward as well, before this worker opens any files or starts helpers.
    if prctl(1, signal.SIGUSR1, 0, 0, 0) != 0:
        raise OSError("cannot monitor backup guardian")
    lost_guardian()


def supervise(parent, deadline, lease):
    subreaper()
    cancelled = False

    def stop(*_):
        nonlocal cancelled
        cancelled = True

    for sig in (signal.SIGTERM, signal.SIGINT):
        signal.signal(sig, stop)
    if cancelled or os.getppid() != parent:
        return INTERRUPTED
    if time.monotonic() >= deadline:
        return TIMEOUT
    worker = subprocess.Popen(
        [sys.executable, "-B", *sys.argv],
        start_new_session=True,
        pass_fds=(lease,),
        env={**os.environ, JOB_ENV: f"worker/{os.getpid()}"},
    )
    try:
        while reap(worker):
            if worker.returncode is not None:
                # A worker cannot report success while a helper is still writing.
                return INTERRUPTED
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                return TIMEOUT
            if cancelled or os.getppid() != parent:
                return INTERRUPTED
            time.sleep(min(CHECK_INTERVAL, remaining))
        return worker.returncode if worker.returncode >= 0 else INTERRUPTED
    finally:
        cleanup(worker)


def guard_if_scheduled():
    marker = os.environ.pop(JOB_ENV, None)
    if marker is None:
        return
    try:
        if len(sys.argv) != 2 or sys.argv[1] not in ("backup", "full", "hourly"):
            raise ValueError("invalid scheduled job")
        if marker.startswith("worker/"):
            protect_worker(int(marker.removeprefix("worker/")))
            return
        parent, deadline = map(int, marker.split("/"))
        path = Path(os.environ["FERTILE_ROOT"]) / f"run/healthwatch-{sys.argv[1]}.lock"
        os.umask(0o077)
        with path.open("a") as lock:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
            code = supervise(parent, deadline / 1_000_000_000, lock.fileno())
    except (KeyError, ValueError, OSError, OverflowError, subprocess.SubprocessError):
        code = INTERRUPTED
    if code in (TIMEOUT, INTERRUPTED):
        reason = "timed out" if code == TIMEOUT else "interrupted or already running"
        print(f"Scheduled backup {reason}", file=sys.stderr)
    raise SystemExit(code)
