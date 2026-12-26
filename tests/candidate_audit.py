"""Bind the complete Finance audit to this candidate without sharing read credentials."""

from datetime import datetime
import hashlib
from io import BytesIO
import json
import os
from pathlib import Path
import re
import runpy
import subprocess
import sys
import time
import urllib.request


ROOT = Path(__file__).resolve().parents[1]
FINANCE = ROOT / "finance"
# The credential boundary depends on these exact commands, imports and API calls.
SCRIPTS = {
    "nautilus-audit.sh": "b09a25d6546da133364c0809a779f8cfea5dc07ada22f7a056321285d9ce78b4",
    "nautilus_upstream.py": "32ae1209059c2830e93be21d895081a3404a3a5318e35fff54f5cf694de02910",
    "nautilus_inputs.py": "ed86bc118c4f7130ca261c59084f72bca57c9205e00f2499ba67e89eeec65fdb",
    "nautilus_security.py": "b3cac963b97e20264a0d6aa8aa02bb817ef8baf9506b5ddbcb57273f27846a20",
}
# Keep the existing Finance gitlink usable until the integration PR lands.
# Review each set as a unit. Mixing the old and new programs is not allowed.
MIRROR_SCRIPTS = {
    "nautilus-audit.sh": SCRIPTS["nautilus-audit.sh"],
    "nautilus_upstream.py": "46ea3acbfb8938926a273ce69e073117d5ec1a6b5e9703f30cca566b41609d51",
    "nautilus_inputs.py": "b1f48da1bd96f104a96ad243d77f3f31f5e53e8494eeccfe06130c36db89ce41",
    "nautilus_security.py": "dbc9f9306c98ce45dc13ee374dcdf8c6672ca37e5de5d5eecffb29af385b1b3f",
}
REVIEWED_SOURCES = {
    "4c18222a9f32a7b947a147d03002f674f18a33284fab55c9f807ea209f28e245": SCRIPTS,
    "aff5c2995a90421484b9222bc3f5a012ac3a35fbdb6d633cd503c2ffab38a6f0": MIRROR_SCRIPTS,
}
RELEASES = "https://api.github.com/repos/nautechsystems/nautilus_trader/releases"
REPORTS = (
    "upstream.json",
    "upstream.md",
    "security.json",
    "security.md",
    "finance-rustsec.json",
    "nautilus-rustsec.json",
    "uv-audit.json",
    "compiled-tree.txt",
)


def require(condition, message):
    if not condition:
        raise ValueError(message)


def digest(path):
    require(path.is_file() and not path.is_symlink() and path.stat().st_size, "invalid audit file")
    return hashlib.sha256(path.read_bytes()).hexdigest()


def pins():
    def versions(path):
        return dict(
            line.split("=", 1)
            for line in path.read_text().splitlines()
            if line and not line.startswith("#")
        )

    values = versions(ROOT / "deploy/toolchain.env")
    finance = versions(FINANCE / "toolchain.env")
    for name in (
        "RUST_VERSION",
        "RUSTUP_VERSION",
        "UV_VERSION",
        "PYTHON_VERSION",
        "NAUTILUS_COMMIT",
    ):
        require(values[name] == finance[name], f"Finance toolchain mismatch: {name}")
    scripts = REVIEWED_SOURCES.get(digest(FINANCE / ".gitmodules"))
    require(scripts is not None, "Finance source changed, review before authorizing")
    for name, expected in scripts.items():
        require(
            digest(FINANCE / "scripts" / name) == expected,
            f"Finance audit changed, review before authorizing: {name}",
        )
    return values


def tools(directory):
    versions = pins()
    env = dict(
        os.environ,
        RUSTUP_HOME=str(directory / "rustup"),
        RUSTUP_TOOLCHAIN=(directory / "rust-version").read_text().strip(),
    )
    for binary, pin in (
        ("bin/python3", "PYTHON_VERSION"),
        ("bin/uv", "UV_VERSION"),
        ("cargo/bin/rustup", "RUSTUP_VERSION"),
        ("cargo/bin/rustc", "RUST_VERSION"),
        ("cargo/bin/cargo", "RUST_VERSION"),
    ):
        version = subprocess.check_output([directory / binary, "--version"], env=env, text=True)
        require(version.split()[1] == versions[pin], f"unexpected audit tool version: {binary}")


class NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, *args, **kwargs):
        raise ValueError("upstream API redirect refused")


class ReleaseResponses(urllib.request.BaseHandler):
    # Run after HTTPErrorProcessor. Finance selects the tags from the original
    # bytes, but an empty object or a partial response must never mean no match.
    handler_order = 1100
    checked = 0

    def https_response(self, request, response):
        with response:
            require(response.status == 200, "incomplete upstream response")
            raw = response.read()
        rows = json.loads(raw)
        if request.full_url == RELEASES + "/latest":
            rows = [rows]
        require(
            isinstance(rows, list)
            and len(rows) <= 30
            and all(
                isinstance(row, dict)
                and isinstance(row.get("draft"), bool)
                and isinstance(row.get("prerelease"), bool)
                and isinstance(row.get("tag_name"), str)
                and row["tag_name"]
                for row in rows
            ),
            "invalid upstream release metadata",
        )
        self.checked += 1
        return BytesIO(raw)


def query(directory):
    pins()
    require(
        Path.cwd() == FINANCE
        and directory == Path(os.environ["RUNNER_TEMP"]) / "nautilus-audit"
        and not directory.is_symlink()
        and not any(directory.iterdir()),
        "invalid audit destination",
    )
    token = sys.stdin.read()
    require(
        token and token.isascii() and token.isprintable() and " " not in token,
        "missing or invalid GitHub read authorization",
    )
    expected = [RELEASES + "/latest", RELEASES + "?per_page=30"]

    def boundary(event, args):
        if event == "urllib.Request":
            url, data, headers, method = args
            require(
                expected
                and url == expected.pop(0)
                and method == "GET"
                and data is None
                and headers.get("Authorization") == "Bearer " + token,
                "unexpected upstream request",
            )
        elif event == "subprocess.Popen":
            # Finance calls only the public Git client here, with no explicit environment.
            require(args[0] == "git" and args[3] is None, "unexpected upstream child")

    responses = ReleaseResponses()
    urllib.request.install_opener(urllib.request.build_opener(NoRedirect(), responses))
    sys.addaudithook(boundary)
    # CPython's unsetenv removes the process variable without changing the
    # os.environ mapping. Finance's own releases() still reads the token
    # through getenv, while exec children inherit no GH_TOKEN.
    os.environ["GH_TOKEN"] = token
    os.unsetenv("GH_TOKEN")
    script = FINANCE / "scripts/nautilus_upstream.py"
    sys.path.append(str(script.parent))
    sys.argv = [str(script), "--output", str(directory)]
    runpy.run_path(str(script), run_name="__main__")
    require(not expected and responses.checked == 2, "incomplete upstream requests")


def binding(directory, *, started=None):
    # Keep the packaging modules out of the authenticated query process.
    if str(ROOT / "scripts") not in sys.path:
        sys.path.insert(0, str(ROOT / "scripts"))
    from release_bundle import validate_upstream

    versions = pins()
    require(
        not directory.is_symlink() and {p.name for p in directory.iterdir()} == set(REPORTS),
        "incomplete or unexpected audit evidence",
    )
    reports = {name: digest(directory / name) for name in REPORTS}
    source = os.environ["GITHUB_SHA"]
    run, attempt = (os.environ[key] for key in ("GITHUB_RUN_ID", "GITHUB_RUN_ATTEMPT"))
    require(
        re.fullmatch("[0-9a-f]{40}", source) and run.isdecimal() and attempt.isdecimal(),
        "invalid audit identity",
    )
    upstream = json.loads((directory / "upstream.json").read_bytes())
    validate_upstream(upstream)
    security = json.loads((directory / "security.json").read_bytes())
    require(
        upstream["pinned"]["commit"] == versions["NAUTILUS_COMMIT"]
        and upstream["auto_upgrade"] is False
        and security["uv"].split()[:2] == ["uv", versions["UV_VERSION"]],
        "audit pin or tool mismatch",
    )
    if started is not None:
        first, last = (
            datetime.fromisoformat(report["checked_at"]) for report in (upstream, security)
        )
        require(
            first.tzinfo
            and last.tzinfo
            and started <= first.timestamp() <= last.timestamp() <= time.time(),
            "stale audit evidence",
        )
    # Only the public reports and candidate identity cross into the builder.
    data = json.dumps([source, run, attempt, reports], sort_keys=True).encode()
    return hashlib.sha256(data).hexdigest()


def main():
    require(
        not any(key in os.environ for key in ("GH_TOKEN", "GITHUB_TOKEN", "audit_read")),
        "unexpected exported authorization",
    )
    _, action, path = sys.argv
    directory = Path(path)
    if action == "tools":
        tools(directory)
    elif action == "query":
        query(directory)
    elif action == "bind":
        value = binding(directory, started=int(os.environ["AUDIT_STARTED"]))
        print("digest=" + value)
    elif action == "verify":
        require(os.statvfs(directory).f_flag & os.ST_RDONLY, "audit mount must be read-only")
        require(binding(directory) == os.environ["AUDIT_DIGEST"], "wrong run or modified audit")
    else:
        raise ValueError("unknown audit operation")


if __name__ == "__main__":
    main()
