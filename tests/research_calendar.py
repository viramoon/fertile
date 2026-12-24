"""A bare research node must stop before transport if its market calendar is missing."""

import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import venv

SERVICE = Path(__file__).resolve().parents[1] / "scripts/research_service.py"


def exercise(work):
    # The service starts a separate interpreter for its runtime probe. An empty
    # venv keeps that child bare too, even if the runner has the locked calendar.
    venv.EnvBuilder(symlinks=True, with_pip=False).create(work / "bare")
    python = work / "bare/bin/python"
    remote = work / "rclone"
    remote.write_text('#!/bin/sh\n: > "$0.invoked"\nexit 1\n')
    remote.chmod(0o700)
    env = {"HOME": str(work), "LANG": "C.UTF-8", "PATH": os.defpath}

    def service(home, action, *args, expected=0):
        result = subprocess.run(
            [python, "-I", "-B", "-S", SERVICE, action, "--home", home, *args],
            cwd=work,
            env=env,
            stdin=subprocess.DEVNULL,
            capture_output=True,
            timeout=30,
        )
        assert result.returncode == expected and not result.stderr, action
        return json.loads(result.stdout)

    for name, options in (
        ("dedicated", ["--offline-host"]),
        ("shared", ["--signals", work / "signals.json", "--signals-owner", "0"]),
    ):
        home = work / name
        assert service(
            home, "init", "--mode", "research", "--rclone", remote, *options
        ) == {"role": "worker", "status": "configured"}
        assert json.loads((home / "policy.json").read_bytes())["protect_market"] is True
        assert service(home, "doctor", expected=2) == {
            "status": "blocked",
            "reason": "calendar_unavailable",
        }
        assert service(home, "status")["enabled"] is False
        assert not (home / "enabled.json").exists()
        assert not (home / "state/charges.sqlite").exists()
        assert not (work / "rclone.invoked").exists()
    print("PASS missing XNYS calendar blocks both research modes before transport")


if __name__ == "__main__":
    os.umask(0o077)
    assert sys.flags.isolated and sys.flags.no_site and sys.dont_write_bytecode
    with tempfile.TemporaryDirectory(prefix="bare-study.", dir="/var/tmp") as root:
        exercise(Path(root))
