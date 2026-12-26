"""Check the installed service account, CLI and Web on disposable replay guests."""

from hashlib import sha256
from http.client import HTTPConnection
from importlib import import_module
import json
import os
from pathlib import Path
import pwd
import re
import stat
import subprocess
import sys
from zoneinfo import ZoneInfo

PLANS = "/api/v1/research/plans"
LIBRARY = "/api/v1/research/library"
CALENDAR = "/api/v1/market/calendar/external"


def read(path, expected, *, method="GET", token=None):
    headers = {} if token is None else {"Authorization": "Bearer " + token}
    connection = HTTPConnection("127.0.0.1", 8090, timeout=10)
    try:
        connection.request(method, path, headers=headers)
        response = connection.getresponse()
        assert response.status == expected, (method, path, response.status)
        body = response.read(1024**2)
        if token:
            assert token.encode() not in body
        return body
    finally:
        connection.close()


def private(path, mode):
    info = path.lstat()
    assert not path.is_symlink() and info.st_uid == os.getuid()
    assert stat.S_IMODE(info.st_mode) == mode


def verify_web(root, entries):
    pages = (
        "/dashboard",
        "/research-library",
        "/strategies?library=studies",
        "/factors",
    )
    index = read("/", 200)
    assert b"<script" in index and all(read(path, 200) == index for path in pages)
    secret = root / "secrets/web.env"
    for path in (PLANS, LIBRARY, CALENDAR):
        for method in ("GET", "HEAD"):
            read(path, 401 if secret.exists() else 403, method=method)
    if secret.exists():
        # The offline guest alone generated this temporary token via --setup.
        private(secret, 0o600)
        token = secret.read_text().strip().split("=", 1)[1]
        assert json.loads(read(PLANS, 200, token=token)) == entries
        for suffix, code in (("", 405), ("/preview", 404), ("/control", 404)):
            read(PLANS + suffix, code, method="POST", token=token)
        assert json.loads(read(PLANS, 200, token=token)) == entries
        assert b"library_unconfigured" in read(LIBRARY, 503, token=token)
        calendar = json.loads(read(CALENDAR, 200, token=token))
        assert calendar["status"] == "disconnected" and not calendar["events"]


def verify_tools(release):
    # Imports exercise native module linkage and bundled zone data on both
    # operating systems, including the network-disabled minimal guest.
    for name in ("apsw", "exchange_calendars", "pyarrow.parquet", "tzdata"):
        import_module(name)
    assert ZoneInfo("America/New_York").key == "America/New_York"
    python = release / "runtime/venv/bin/python"
    env = {"PATH": os.defpath, "LANG": "C.UTF-8", "FINANCE_PYTHON": str(python)}
    for command, marker in (
        ([python, "-I", "-B", release / "web/scripts/research_library.py"], b"--revoke"),
        ([release / "finance/scripts/finance-macro"], b"audit-seed"),
        ([python, "-I", "-B", release / "fertile/scripts/research_service.py"], b"status"),
    ):
        help_text = subprocess.check_output([*command, "--help"], env=env, timeout=30)
        assert marker in help_text


def verify_registry(release, registry, seed):
    command = [
        release / "runtime/venv/bin/python",
        "-I",
        "-B",
        release / "fertile/scripts/research.py",
        "--release",
        release,
    ]

    def study(*args, document=None):
        result = subprocess.run(
            [*command, *args],
            env={"LANG": "C.UTF-8", "PATH": os.defpath},
            input=b"" if document is None else json.dumps(document).encode(),
            capture_output=True,
            timeout=120,
        )
        assert result.returncode == 0, (args[0], result.returncode)
        return json.loads(result.stdout)

    # A fixed synthetic expiry gives every guest and every boot the same
    # digest. Verification never recreates a lost request.
    document = study("example", "--expires-at", "4102444800")
    sys.path.insert(0, str(Path(__file__).resolve().parent))
    from historical_studies import HistoricalStudies
    spec = json.loads(document["content"])
    canonical = json.dumps(spec, sort_keys=True, separators=(",", ":"))
    key = sha256(canonical.encode()).hexdigest()
    if seed:
        verify_tools(release)
        assert study("list", registry) == {"items": []}
        history = HistoricalStudies(release, registry)
        record = history.seed(document)
        history.verify_closed(document, key)
        assert history.read()["items"] == [record]
        sample = study("demo")
        assert sample["source"] == "synthetic" and sample["completed"] == 4
        assert sample["status"] == "complete" and sample["verdict"] == "simulation"
        assert sample["holdout"] == "cpu_verified"
    private(registry / "research-v2", 0o700)
    private(registry / "research-v2/requests.sqlite", 0o600)
    entries = study("list", registry)
    (item,) = entries["items"]
    assert item["state"] == "active" and item["plan"]["canonical"] == canonical
    assert item["plan"]["digest"] == key and item["revision"] == 0 and item["actions"] == []
    return entries


def main():
    root, commit, action = sys.argv[1:]
    root = Path(root)
    assert Path("/run/fertile-disposable-drill").is_file()
    assert root in (Path("/var/lib/fertile"), Path("/srv/fertile-replay"))
    assert pwd.getpwuid(os.getuid()).pw_name == "fertile" and os.getuid() != 0
    assert re.fullmatch("[0-9a-f]{40}", commit) and action in {"seed", "verify"}
    os.umask(0o077)
    release = (root / "current").resolve(strict=True)
    assert release == root / "releases" / commit
    assert Path(sys.prefix).resolve() == release / "runtime/venv"
    assert sys.version_info[:2] == (3, 12)
    toolchain = (release / "fertile/deploy/toolchain.env").read_text().splitlines()
    assert f"PYTHON_VERSION={sys.version.split()[0]}" in toolchain
    config = (root / "config/runtime.env").read_text().splitlines()
    assert "FERTILE_MARKET_SOURCE=replay" in config
    assert "FERTILE_ENABLE_STRATEGY_SYNC=0" in config
    for name in ("secrets", "backups", "data/research"):
        private(root / name, 0o700)
    entries = verify_registry(release, root / "data/research", action == "seed")
    verify_web(root, entries)
    print("PASS installed research CLI, retained pending study, Web routes and access")


if __name__ == "__main__":
    main()
