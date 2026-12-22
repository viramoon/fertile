"""Supervise a finite Finance process group even if the scheduler itself is killed.

The parent keeps the write end of a private pipe. Only this guardian inherits
the active-operation lock. Finance and rclone inherit neither capability.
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


def generation(home):
    try:
        info = (home / "enabled.json").lstat()
    except FileNotFoundError:
        return "absent"
    return f"{info.st_dev}.{info.st_ino}.{info.st_mtime_ns}"


def supervise(expected, argv):
    # Linux PR_SET_CHILD_SUBREAPER. Reap descendants orphaned by terminating
    # their direct parent, including a transfer still blocked in the provider.
    if ctypes.CDLL(None).prctl(36, 1, 0, 0, 0) != 0:
        return 2
    stopping = False

    def request_stop(*_):
        nonlocal stopping
        stopping = True

    for sig in (signal.SIGTERM, signal.SIGINT):
        signal.signal(sig, request_stop)

    def stopped(timeout):
        return (
            stopping
            or bool(select.select([0], [], [], timeout)[0])
            or generation(Path(".")) != expected
        )

    if stopped(0):
        return 2
    child = subprocess.Popen(argv, stdin=subprocess.DEVNULL, start_new_session=True)
    try:
        # Hold the group leader's PID until all signals have been sent. The
        # group identifier must not become reusable during teardown.
        while not stopped(0.1):
            if os.waitid(os.P_PID, child.pid, os.WEXITED | os.WNOHANG | os.WNOWAIT):
                break
    finally:
        with suppress(ProcessLookupError):
            os.killpg(child.pid, signal.SIGTERM)
            if not os.waitid(os.P_PID, child.pid, os.WEXITED | os.WNOHANG | os.WNOWAIT):
                time.sleep(0.3)
            os.killpg(child.pid, signal.SIGKILL)
        child.wait()
        with suppress(ChildProcessError):
            while True:
                os.waitpid(-1, 0)
    return child.returncode if child.returncode >= 0 else 2


if __name__ == "__main__":
    raise SystemExit(supervise(sys.argv[1], sys.argv[2:]))
