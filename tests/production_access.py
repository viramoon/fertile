"""Real loopback TLS and holder RPC on the offline disposable production guest only."""

from contextlib import closing
from http.client import HTTPSConnection
import json
import os
from pathlib import Path
import shlex
import shutil
import subprocess
import sys
import time
from urllib.parse import urlsplit

# Caddy 2.6.2 in both guests treats .internal as a public ACME name.
# Only the managed names rely on automatic issuance from the guest's local CA.
SEED = "seed.local"
MANAGED = "managed.local"
RELAY = "https://relay.internal:8443"
SESSION = "/api/v1/admin/session"
PAGE = "/manage/production/"


def run(*command):
    return subprocess.check_output(command, timeout=480, stdin=subprocess.DEVNULL)


def collector(root):
    unit = run(
        "systemctl",
        "show",
        "-p",
        "InvocationID,MainPID,NRestarts",
        "fertile-finance-collector.service",
    )
    path = root / "data/replay/finance-state/collector/watermarks.json"
    marks = json.loads(path.read_bytes())
    assert marks and b"MainPID=0\n" not in unit
    return unit, marks


def continuity(root, previous):
    before, marks = previous
    for _ in range(75):
        current, now = collector(root)
        assert current == before and now.keys() == marks.keys()
        assert all(now[key] >= mark for key, mark in marks.items())
        if all(now[key] > mark for key, mark in marks.items()):
            return
        time.sleep(1)
    raise AssertionError("no durable collector progress during access change")


def origin(root, expected):
    lines = (root / "config/runtime.env").read_text().splitlines()
    actual = [
        line.split("=", 1)[1] for line in lines if line.startswith("WEB_PUBLIC_ORIGIN=")
    ]
    assert actual == ([expected] if expected else [])
    for line in run("ss", "-Htnl").decode().splitlines():
        host, port = line.split()[3].rsplit(":", 1)
        if port in {"8090", "8091", "8081", "8082", "5432"}:
            assert host in ("127.0.0.1", "[::1]"), "an internal service is exposed"


def exercise(root, address, expected, save=None):
    url = urlsplit(address)
    token = (root / "secrets/web.env").read_text().strip().split("=", 1)[1]
    assert token and url.scheme == "https"

    def request(method, path, status, headers=None, data=None):
        fields = {"Origin": address, **(headers or {})}
        if data:
            fields["Content-Type"] = "application/json"
        with closing(
            HTTPSConnection(url.hostname or "", url.port, timeout=10)
        ) as connection:
            connection.request(method, path, json.dumps(data) if data else None, fields)
            response = connection.getresponse()
            raw = response.read()
            assert response.status == status, (method, path, response.status)
            assert token.encode() not in raw and token not in str(response.headers)
            return response.headers, raw

    request("GET", PAGE, 401)
    headers, body = request("POST", SESSION, 201, {"Authorization": "Bearer " + token})
    cookie = headers["Set-Cookie"]
    assert all(flag in cookie for flag in ("Secure", "HttpOnly", "SameSite=Strict"))
    session = {"Cookie": cookie.split(";", 1)[0]}
    request("GET", PAGE, 200, session)
    query = {"action": "status", "args": {}, "revision": ""}
    request("POST", PAGE + "action", 403, session, query)
    session["X-CSRF-Token"] = json.loads(body)["csrf_token"]

    def action(payload):
        return json.loads(request("POST", PAGE + "action", 200, session, payload)[1])[
            "status"
        ]

    current = action(query)
    assert current["production"]["budget_gib"] == expected
    if save:
        # No provider, real instrument, account, strategy, storage credential or remote access.
        settings = dict(
            ib=False,
            ib_license="private-underlying",
            indexes=[],
            vx=False,
            theta="off",
            theta_license="private-options",
            archive_ib=False,
            archive_theta=False,
            budget_gib=save,
            cache="",
            primary="",
            backup="",
            macro_source="",
            macro_license="",
            macro_until="",
            news_text=False,
        )
        action(
            {
                "action": "production",
                "args": {"value": settings},
                "revision": current["revision"],
                "confirmation": token,
            }
        )
        stored = action(query)
        assert stored["revision"] != current["revision"]
        assert stored["production"]["budget_gib"] == save
    request("DELETE", SESSION, 204, session)
    request("GET", PAGE, 401, session)
    anonymous = json.loads(request("GET", "/api/v1/me/capabilities", 200, session)[1])
    assert anonymous["subject"] == "anonymous" and anonymous["products"] == []


def trust(cert, name):
    shutil.copyfile(cert, Path("/usr/local/share/ca-certificates") / name)
    run("update-ca-certificates")


def existing_gateway(root, args):
    # Existing Caddy is independently managed and listens only on loopback.
    run(
        "openssl",
        "req",
        "-x509",
        "-newkey",
        "ec",
        "-pkeyopt",
        "ec_paramgen_curve:P-256",
        "-nodes",
        "-days",
        "2",
        "-keyout",
        "relay.key",
        "-out",
        "relay.crt",
        "-subj",
        "/CN=relay.internal",
        "-addext",
        "subjectAltName=DNS:relay.internal",
    )
    Path("relay.Caddyfile").write_text("""{
    admin off
    auto_https off
}
https://relay.internal:8443 {
    bind 127.0.0.1
    tls /opt/drill/relay.crt /opt/drill/relay.key
    reverse_proxy 127.0.0.1:8090
}
""")
    with subprocess.Popen(
        [
            "package/usr/bin/caddy",
            "run",
            "--adapter",
            "caddyfile",
            "--config",
            "relay.Caddyfile",
        ],
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
    ) as gateway:
        try:
            previous = collector(root)
            change = ["fertile", "access", "--public-origin", RELAY]
            bad = subprocess.run(change, capture_output=True, timeout=150)
            assert bad.returncode and b"CERTIFICATE_VERIFY_FAILED" in bad.stderr
            origin(root, "")
            trust("relay.crt", "drill-relay.crt")
            run(*change)
            origin(root, RELAY)
            exercise(root, RELAY, 32, 16)
            continuity(root, previous)
            run(
                "bash", "candidate/install.sh", "production", "--root", str(root), *args
            )
            origin(root, RELAY)
            maintenance = (
                ["--maintenance"]
                if b"--maintenance" in run("fertile", "upgrade", "--help")
                else []
            )
            run("fertile", "upgrade", *maintenance, *args)
            origin(root, RELAY)
            exercise(root, RELAY, 16)
            run("fertile", "access", "--local-only")
            origin(root, "")
        finally:
            gateway.terminate()


def auto_gateway(root):
    # Pre-stage the distro binary while offline. Use the actual installed systemd
    # unit and its persistent Caddy CA, then request a second local name.
    run("fertile", "access", "--dry-run", "--domain", MANAGED)
    origin(root, "")
    launcher = Path("/usr/local/bin/fertile").read_text().splitlines()[-1]
    controller = Path(shlex.split(launcher)[4]).parent
    assert (
        controller.is_relative_to("/usr/local/lib/fertile/controllers")
        and controller.stat().st_uid == 0
    )
    sys.path.insert(0, str(controller))
    import admin_access as access

    shutil.copy("package/usr/bin/caddy", access.BINARY)
    access.prepare()
    access.publish(access.site(SEED, 8090))
    roots = []
    for _ in range(60):
        roots = list(
            Path("/var/lib/fertile-https").rglob("pki/authorities/local/root.crt")
        )
        if roots:
            break
        time.sleep(1)
    assert len(roots) == 1, "managed Caddy failed to initialize the guest-only CA"
    trust(roots[0], "drill-managed.crt")
    access.publish(None)
    previous = collector(root)
    run("fertile", "access", "--domain", MANAGED)
    origin(root, "https://" + MANAGED)
    exercise(root, "https://" + MANAGED, 16, 12)
    continuity(root, previous)


def main(root, phase, args):
    if (
        not __debug__
        or os.getuid() != 0
        or Path.cwd() != Path("/opt/drill")
        or not Path("/run/fertile-disposable-drill").is_file()
        or {interface.name for interface in Path("/sys/class/net").iterdir()} != {"lo"}
    ):
        raise RuntimeError("requires a disposable network-disabled task guest")
    # Simulate the DNS preflight on the guest loopback only. No gateway or external interfaces.
    run("ip", "address", "replace", "192.0.0.9/32", "dev", "lo")
    hosts = Path("/etc/hosts")
    if MANAGED not in hosts.read_text():
        with hosts.open("a") as out:
            out.write(f"\n192.0.0.9 {MANAGED}\n127.0.0.1 relay.internal\n")
    if phase == "fresh":
        origin(root, "")
        existing_gateway(root, args)
        auto_gateway(root)
    else:
        assert phase == "reboot"
        run("systemctl", "is-active", "fertile-https.service")
        origin(root, "https://" + MANAGED)
        exercise(root, "https://" + MANAGED, 12)
        run("fertile", "access", "--local-only")
        origin(root, "")
        assert subprocess.run(
            ["systemctl", "is-active", "--quiet", "fertile-https.service"]
        ).returncode
    run("fertile", "doctor")
    print(
        "PASS guest HTTPS, session revocation, synthetic settings and collection", phase
    )


if __name__ == "__main__":
    main(Path(sys.argv[1]), sys.argv[2], sys.argv[3:])
