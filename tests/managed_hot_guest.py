"""One offline systemd guest. Use a twin of the accepted bits, never issue a release receipt for it."""

import base64
from contextlib import closing
from http.client import HTTPConnection
import json
import os
from pathlib import Path
import pwd
import re
import secrets
import subprocess
import sys
import time

DRILL = Path("/opt/drill")
TWIN = "0" * 40


def browser(root, port):
    """Only the unprivileged guest client handles its disposable local credential and cookies."""
    assert os.getuid() == pwd.getpwnam("fertile").pw_uid
    origin = f"http://127.0.0.1:{port}"
    token = (root / "secrets/web.env").read_text().strip().split("=", 1)[1]

    def request(method, url, headers):
        with closing(HTTPConnection("127.0.0.1", port, timeout=10)) as client:
            client.request(method, url, headers={"Origin": origin, **headers})
            result = client.getresponse()
            assert result.status == (201 if method == "POST" else 200)
            return result.headers, json.loads(result.read())

    def subject(cookie):
        return request("GET", "/api/v1/me/capabilities", {"Cookie": cookie})[1][
            "subject"
        ]

    def connect():
        headers, _ = request(
            "POST", "/api/v1/admin/session", {"Authorization": "Bearer " + token}
        )
        cookie = headers["Set-Cookie"].split(";", 1)[0]
        assert subject(cookie) == "admin"
        with closing(HTTPConnection("127.0.0.1", port, timeout=10)) as client:
            client.request(
                "GET",
                "/api/v1/stream/market",
                headers={
                    "Cookie": cookie,
                    "Origin": origin,
                    "Upgrade": "websocket",
                    "Connection": "Upgrade",
                    "Sec-WebSocket-Key": base64.b64encode(os.urandom(16)).decode(),
                    "Sec-WebSocket-Version": "13",
                    "Sec-Fetch-Site": "same-origin",
                },
            )
            with client.getresponse() as response:
                assert (
                    response.status == 101 and response.headers["Sec-WebSocket-Accept"]
                )
                payload = b'{"type":"unsubscribe"}'
                mask = os.urandom(4)
                data = bytes(byte ^ mask[i % 4] for i, byte in enumerate(payload))
                client.send(bytes((0x81, 0x80 | len(data))) + mask + data)
                opcode, length = response.fp.read(2)
                assert opcode == 0x81 and length < 126
                assert json.loads(response.fp.read(length))["type"] == "unsubscribed"
        return cookie

    previous = connect()
    print("connected", flush=True)
    assert input() == "switched"
    assert subject(previous) == "anonymous"
    assert connect() != previous


def check_upgrade(controller, root, target):
    assert os.geteuid() == 0 and re.fullmatch("[a-f0-9]{40}", target)
    assert controller.parent == Path("/usr/local/lib/fertile/controllers")
    assert re.fullmatch("[a-f0-9]{64}", controller.name)
    assert controller == controller.resolve() and controller.stat().st_uid == 0
    sys.path.insert(0, str(controller / "scripts"))
    import admin_host as host
    import admin_transaction as trx
    import admin_upgrade as up
    import systemd_units as units

    host.ROOT = host.safe_root(root)
    assert trx.current() == target and controller == trx.controller(target)
    assert not trx.receipt(TWIN).exists() and not trx.release(TWIN).exists()
    assert not trx.PENDING.exists()
    with (
        host.lock(host.STATE / "operation.lock"),
        host.lock(root / "run/control.lock", service=True),
    ):
        accepted = trx.verify(target)
        identity = accepted["manifest"]
        assert not up.differences(identity, identity)["maintenance_reasons"]
        trx.check_running(target)
        host.helper("safety")
        host.helper("check-pins")
        # There is only one compatible signed package. Start a second physical
        # copy as an unregistered fixture. No manifest, signature, controller or
        # release history of the accepted package is modified for this drill.
        host.user(
            "/usr/bin/cp",
            "-a",
            "--reflink=auto",
            trx.release(target),
            trx.release(TWIN),
        )
        host.user(*host.SYSTEM_PYTHON, __file__, "--seed", root)
        trx.systemctl("stop", units.TARGET)
        host.helper("switch", TWIN)
        units.install(root, host.USER, host.USER)
        trx.systemctl("start", units.TARGET)
        end = time.monotonic() + trx.STARTUP_TIMEOUT
        while True:
            try:
                info = trx.probe(
                    TWIN, identity["fertile_version"], identity["components"]["web"]
                )
                break
            except (KeyError, OSError, ValueError, subprocess.SubprocessError):
                if time.monotonic() > end:
                    raise
                time.sleep(2)
        initial = {
            name: trx.identity(info["services"][name]["pid"]) for name in trx.CORE
        }
        trx.owned(TWIN)
        units.rebase(root, TWIN, target, host.USER, host.USER)
        trx.validate_schema(TWIN, trx.ledger())
        # Exercise the production handoff and commit logic directly. Force all
        # four roles into the plan because the twin has byte-identical payloads.
        # Keep the twin out of the installation's real rollback inventory.
        trx.HISTORY = DRILL / "hot-drill-history.json"
        account = pwd.getpwnam(host.USER)
        with subprocess.Popen(
            [
                *host.SYSTEM_PYTHON,
                __file__,
                "--client",
                root,
                str(host.ports(host.public_config())[0]),
            ],
            user=account.pw_uid,
            group=account.pw_gid,
            extra_groups=[],
            cwd="/",
            env={"PATH": host.SHELL_PATH, "LANG": "C.UTF-8"},
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            text=True,
        ) as client:
            assert client.stdin is not None and client.stdout is not None
            assert client.stdout.readline().strip() == "connected"
            change = up.start(TWIN, target, list(up.SUPPORTED), info)
            print("switched", file=client.stdin, flush=True)
            assert client.wait(30) == 0
        assert change["phase"] == "accepted" and change["completed"] == list(
            up.SUPPORTED
        )
        proof = change["collection"]
        assert proof["missing"] == 0 and proof["records"]
        assert all(n >= 2 for n in proof["records"].values())
        assert not trx.PENDING.exists() and not trx.receipt(TWIN).exists()
        assert trx.current() == target and trx.verify(target) == accepted
        host.helper("check-pins")
        host.helper("safety")
        result = trx.check_running(target)
        assert trx.same_process(
            initial["postgres"], result["services"]["postgres"]["pid"]
        )
        status = up.status()
        assert status["result"] == "accepted" and not status["pending"]
        for role in up.SUPPORTED:
            row = status["services"][role]
            assert not trx.same_process(initial[role], row["pid"])
            assert row["selected"] == row["running"] == target
        journals = [
            json.loads(path.read_bytes())
            for path in (root / "state/hot-upgrade").glob("*.json")
        ]
        assert {j["service"] for j in journals if j["status"] == "complete"} == set(
            up.SUPPORTED
        )
    print(
        "PASS offline twin handoff, worker leases, API, Web session and WebSocket reconnect, replay catalog",
        flush=True,
    )


def main():
    assert Path("/run/fertile-disposable-drill").is_file()
    assert Path(__file__).resolve() == DRILL / "managed_hot_guest.py"
    assert Path("/proc/1/comm").read_text().strip() == "systemd"
    action, base, *args = sys.argv[1:]
    root = Path(base)
    assert root in (Path("/var/lib/fertile"), Path("/srv/fertile-replay"))
    if action == "--seed":
        assert os.getuid() == pwd.getpwnam("fertile").pw_uid
        os.umask(0o077)
        with (root / "secrets/web.env").open("x") as secret:
            print("WEB_ADMIN_TOKEN=" + secrets.token_hex(32), file=secret)
    elif action == "--client":
        browser(root, int(args[0]))
    else:
        os.umask(0o022)
        Path(__file__).chmod(0o644)
        check_upgrade(Path(action), root, args[0])


if __name__ == "__main__":
    main()
