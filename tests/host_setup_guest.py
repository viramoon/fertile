"""Run only on a disposable, offline systemd guest. Never log key material."""

from http.client import HTTPConnection
import json
from pathlib import Path
import secrets
import stat
import subprocess
import sys
import time

UNIT = "fertile-host-setup.service"


def terminal(command):
    import shlex

    p = subprocess.run(
        ["script", "-qec", shlex.join(command), "/dev/null"],
        stdin=subprocess.DEVNULL,
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        timeout=480,
    )
    if p.returncode:
        # Only disclose diagnostic categories from the test guest.
        print("host setup failed", command[0], p.returncode)
        subprocess.run(["systemctl", "show", "-p", "ActiveState,Result,SubState", UNIT])
        for label in ("未就绪", "受信终端", "无法启动", "未注册", "端口", "安装失败"):
            if label.encode() in p.stdout:
                print(label)
        raise AssertionError("host setup command failed")
    assert b"127.0.0.1:8091" in p.stdout
    return p.stdout


def request(token, action="login", args=None, revision=""):
    conn = HTTPConnection("127.0.0.1", 8091, timeout=10)
    conn.request(
        "POST",
        "/api",
        json.dumps(dict(action=action, args=args or {}, revision=revision)),
        {
            "Authorization": "Bearer " + token,
            "Origin": "http://127.0.0.1:8091",
            "Content-Type": "application/json",
        },
    )
    response = conn.getresponse()
    raw = response.read()
    conn.close()
    assert token.encode() not in raw
    return response.status, json.loads(raw)


def main():
    assert Path("/run/fertile-disposable-drill").exists()
    root = Path(sys.argv[1])
    assert root in (Path("/var/lib/fertile"), Path("/srv/fertile-replay"))
    private = root / "secrets"
    key_file = private / "web.env"
    assert not key_file.exists() and not (private / "host-setup.enabled").exists()
    assert subprocess.run(["systemctl", "is-active", "--quiet", UNIT]).returncode
    output = terminal(sys.argv[2:])
    assert (
        key_file.owner() == "fertile" and stat.S_IMODE(key_file.stat().st_mode) == 0o600
    )
    key = key_file.read_text().strip().split("=", 1)[1]
    assert len(key) >= 32 and output.count(key.encode()) == 1
    status, login = request(key)
    assert (
        status == 200
        and not login["status"]["orders"]
        and not login["status"]["signals"]
    )
    session = login["session"]
    api_key = secrets.token_urlsafe(24)
    status, value = request(
        session, "theta", {"value": api_key}, login["status"]["revision"]
    )
    assert status == 200 and api_key not in json.dumps(value)
    assert (
        private / "thetadata/.env"
    ).read_text() == "THETADATA_API_KEY=" + api_key + "\n"
    assert key.encode() not in terminal(["fertile", "setup"])
    assert request(session, "status")[0] == 200
    rotation = terminal(["fertile", "setup", "--rotate"])
    replacement = key_file.read_text().strip().split("=", 1)[1]
    assert replacement != key and rotation.count(replacement.encode()) == 1
    assert request(session, "status")[0] == 401 and request(key)[0] == 401
    assert request(replacement)[0] == 200
    subprocess.run(["fertile", "setup", "--disable"], check=True)
    assert not (private / "host-setup.enabled").exists()
    assert subprocess.run(["systemctl", "is-active", "--quiet", UNIT]).returncode
    assert replacement in key_file.read_text()
    logs = subprocess.check_output(
        ["journalctl", "-q", "-b", "-u", UNIT, "-u", "fertile-web.service"]
    )
    assert all(x.encode() not in logs for x in (key, session, replacement, api_key))
    deadline = time.monotonic() + 90
    while subprocess.run(
        ["fertile", "doctor"], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL
    ).returncode:
        assert time.monotonic() < deadline
        time.sleep(1)
    print(
        "PASS opt-in install, real systemd loopback login, secret storage, rotation and shutdown"
    )


if __name__ == "__main__":
    main()
