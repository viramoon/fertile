"""Supervise one bounded process tree, including loss of either supervisor.

Only the two Linux subreapers inherit the activity lock. The inner one
watches the scheduler's private pipe. The outer one adopts the entire tree
if the inner guardian dies before cleanup. Neither scans unrelated processes.
"""

import ctypes
from contextlib import suppress
import os
from pathlib import Path
import select
import signal
import subprocess
import sys
import time

EXPIRED = 73


def generation(home):
    try:
        info = (home / "enabled.json").lstat()
    except FileNotFoundError:
        return "absent"
    return f"{info.st_dev}.{info.st_ino}.{info.st_mtime_ns}"


def subreaper():
    # Linux PR_SET_CHILD_SUBREAPER is not inherited across fork.
    if ctypes.CDLL(None).prctl(36, 1, 0, 0, 0) != 0:
        raise RuntimeError("subreaper")


def drain():
    with suppress(ChildProcessError):
        while True:
            os.waitpid(-1, 0)


def accounting(*, begin=False, key="", deadline=None):
    # Bind the final committed accounting prefix on every exit, even if the
    # controller can no longer receive a result. No Finance operation remains.
    sys.path.insert(0, str(Path(__file__).resolve().parent))
    import research_account
    from research_service_config import load, locked

    role = load(Path.cwd(), verify=False)
    pending = role.home / "accounting.json"
    with locked(role.root):
        if begin:
            research_account.begin(role, key, deadline=deadline)
        elif pending.exists():
            intent = research_account.interrupted(role)
            current = role.account(runtime=True)
            with research_account.readonly(role.root / "charges.sqlite") as db:
                research_account.check_reservations(db)
            research_account.commit(role, intent, current)


# No Finance code can run until the outer subreaper has a durable-in-pipe
# reference to this session leader. EOF before the release byte aborts exec.
LAUNCH = """
import os, sys
if os.read(0, 1) != b'+':
    raise SystemExit(2)
os.dup2(os.open(os.devnull, os.O_RDONLY), 0)
os.execv(sys.argv[1], sys.argv[1:])
"""


def supervise(parent, handoff, expected, until, argv):
    os.setsid()
    subreaper()
    stopping = False
    cutoff = time.monotonic() + until - time.time() if until else None

    def request_stop(*_):
        nonlocal stopping
        stopping = True

    for sig in (signal.SIGTERM, signal.SIGINT):
        signal.signal(sig, request_stop)

    def expired():
        return cutoff is not None and (time.monotonic() >= cutoff or time.time() >= until)

    def stopped(timeout):
        nonlocal cutoff, until
        if cutoff is not None:
            # Leave a small teardown margin. A late renewal cannot revive
            # work after its last independent authorization has expired.
            left = min(cutoff - time.monotonic(), until - time.time()) - 0.1
            if left <= 0:
                return True
            timeout = min(timeout, left)
        if select.select([0], [], [], timeout)[0]:
            renewal = os.read(0, 8)
            if len(renewal) != 8 or expired():
                return True
            until = int.from_bytes(renewal, "big")
            cutoff = time.monotonic() + until - time.time()
        return (
            stopping
            or expired()
            or os.getppid() != parent
            or generation(Path(".")) != expected
            or (cutoff is not None and cutoff - time.monotonic() <= 0.1)
        )

    if stopped(0):
        return EXPIRED if cutoff is not None and cutoff - time.monotonic() <= 0.1 else 2
    child = subprocess.Popen(
        [sys.executable, "-I", "-B", "-S", "-c", LAUNCH, *argv],
        stdin=subprocess.PIPE,
        start_new_session=True,
    )
    try:
        os.write(handoff, child.pid.to_bytes(8, "big"))
        if child.stdin is not None:
            if not stopped(0):
                child.stdin.write(b"+")
            child.stdin.close()
        # Keep the group leader unreaped until every group signal is sent.
        while not stopped(0.1):
            if os.waitid(os.P_PID, child.pid, os.WEXITED | os.WNOHANG | os.WNOWAIT):
                break
    finally:
        with suppress(ProcessLookupError):
            os.killpg(child.pid, signal.SIGKILL)
        # Tell the fallback it no longer owns this group *before* wait()
        # makes the PID reusable. A dead fallback needs no notification.
        with suppress(BrokenPipeError):
            os.write(handoff, b".")
        child.wait()
        drain()
    if cutoff is not None and cutoff - time.monotonic() <= 0.1:
        return EXPIRED
    return child.returncode if child.returncode >= 0 else 2


def guard(expected, until, account, deadline, argv):
    subreaper()
    reader, writer = os.pipe()
    parent = os.getpid()
    guardian = os.fork()
    if guardian == 0:
        os.close(reader)
        if account:
            accounting(begin=True, key=argv[argv.index("--request") + 1], deadline=deadline)
        code = supervise(parent, writer, expected, until, argv)
        if account:
            accounting()
        os._exit(code)
    os.close(writer)
    _, status = os.waitpid(guardian, 0)
    with os.fdopen(reader, "rb") as pipe:
        notice = pipe.read()
    if len(notice) == 8:
        # A killed guardian could not send the completion byte. We now
        # own its unreaped group leader and every orphan it left behind.
        with suppress(ProcessLookupError):
            os.killpg(int.from_bytes(notice, "big"), signal.SIGKILL)
    drain()
    if account and status:
        accounting()
    result = os.waitstatus_to_exitcode(status)
    return result if result >= 0 else 2


if __name__ == "__main__":
    try:
        result = guard(
            sys.argv[1], int(sys.argv[2]), sys.argv[3] == "account", int(sys.argv[4]), sys.argv[5:]
        )
    except Exception:
        # A supervisor failure must never be mistaken for Finance exit 1.
        result = 2
    raise SystemExit(result)
