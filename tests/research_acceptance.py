"""Finite synthetic exercise of the packaged inbox, gateway and independent peers."""

import argparse
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager, nullcontext
from hashlib import sha256
import json
import os
from pathlib import Path
import subprocess
import shutil
import socket
import sys
import tempfile
import time

from e2e_smoke import SmokeError, require
from published_queue_readback import ephemeral_port
from research_evidence import exercise_library
from t3b_integration import child, gateway, local_env, postgres, verify_release

ROOT = Path(__file__).resolve().parents[1]
PLANS = "/api/v1/research/plans"
BROWSER_STAGES = frozenset(
    b"""launch login article history-link history-filter history-row
        prediction-link prediction-filter prediction-row open-study native-form
        preview edit-after-preview revoke renew json-import register report
        return-table return-article logout control""".split()
)


class BrowserFailure(SmokeError):
    """A bounded diagnostic without a browser trace, session or request body."""


def encode(value):
    return json.dumps(value, separators=(",", ":"), sort_keys=True).encode()


@contextmanager
def permission_channel(change):
    """One local test-only handshake. The browser gets no access to policy files."""
    if change is None:
        yield ()
        return
    control, worker = socket.socketpair()

    def coordinate():
        with control:
            control.settimeout(140)
            for message, allow in ((b"-", False), (b"+", True)):
                require(control.recv(1) == message, "unexpected authorization step")
                change(allow)
                control.sendall(b"K")

    with ThreadPoolExecutor(max_workers=1) as pool:
        task = pool.submit(coordinate)
        with worker:
            yield (worker.fileno(),)
        task.result()


def browser_step(work, http, token, *, change_permission=None, **payload):
    browser = shutil.which("google-chrome") or shutil.which("chromium")
    require(browser is not None, "install the frontend test browser for --browser")
    phase = "readback" if "report" in payload else "registration"
    case = "daily"
    if "card" in payload:
        case = "projection" if payload["card"].get("study_ready") else "simulation"
    if change_permission is not None:
        case = "native"
    output = b""
    try:
        with permission_channel(change_permission) as descriptors:
            if descriptors:
                payload["permissionFd"] = descriptors[0]
            result = subprocess.run(
                ["node", ROOT / "tests/research_browser.mjs"],
                input=encode(
                    dict(origin=http.origin, synthetic=token, browser=browser, **payload)
                ),
                cwd=work,
                env=local_env(work),
                pass_fds=descriptors,
                stdout=subprocess.PIPE,
                stderr=subprocess.DEVNULL,
                timeout=150,
            )
            output = result.stdout
            # Diagnose a premature exit before the test-only channel sees EOF.
            require(result.returncode == 0, "browser failed")
    except (SmokeError, OSError, subprocess.SubprocessError) as error:
        if isinstance(error, subprocess.TimeoutExpired):
            output = error.stdout or b""
        stage = next(
            (s.decode("ascii") for s in reversed(output.splitlines()) if s in BROWSER_STAGES),
            "startup",
        )
        raise BrowserFailure(f"isolated {case} browser {phase} failed at {stage}") from None


def verify_search(study):
    report = study("benchmark", "--details")
    brief = study("benchmark")
    rows = report.pop("trials")
    require(
        report == brief
        and report["source"] == "synthetic"
        and sha256(encode(rows)).hexdigest() == report["trials_sha256"],
        "synthetic benchmark did not reproduce the same evidence",
    )
    methods = {"grid", "random", "sobol", "bayes"}
    cases = {
        "smooth_left",
        "smooth_middle",
        "smooth_right",
        "isolated",
        "flat",
        "flat_noise",
        "regime_shift",
        "undefined",
    }
    seeds = set(report["seeds"])
    expected = {(c, m, s) for c in cases for m in methods for s in seeds}
    require(
        len(seeds) > 1
        and len(rows) == len(expected)
        and {(r["case"], r["method"], r["seed"]) for r in rows} == expected,
        "incomplete or duplicate synthetic comparisons",
    )
    for row in rows:
        selected = [lag for batch in row["rounds"] for lag in batch["candidates"]]
        require(
            selected == [lag for lag, _ in row["observations"]]
            and len(set(selected))
            == len(selected)
            == row["search_evaluations"]
            == report["budget_per_search"],
            "unequal or unaccounted search evaluations",
        )
        resolved = row["case"] != "undefined"
        require(
            row["transfer_evaluations"] == int(resolved)
            and (row["best_lag"] in selected if resolved else row["best_lag"] is None)
            and (row["transfer"] is not None) == resolved,
            "transfer used an unobserved or undefined winner",
        )


@contextmanager
def read_only_catalog(registry):
    """Pre-provision only the private inbox for the browser scenario."""
    inbox = registry / "research-v2"
    inbox.mkdir(mode=0o700)
    registry.chmod(0o500)
    try:
        yield
        require(
            list(registry.iterdir()) == [inbox]
            and registry.stat().st_mode & 0o777 == 0o500
            and inbox.stat().st_mode & 0o777 == 0o700
            and (inbox / "requests.sqlite").is_file(),
            "study writes escaped the private inbox or changed permissions",
        )
    finally:
        registry.chmod(0o700)


def exercise(release, work, *, browser=False):
    data, registry = work / "data", work / "registry"
    for path in (data, registry):
        path.mkdir(mode=0o700)
    exchange = work / "exchange"
    publisher = work / "publisher"
    start = int(time.time()) - 1
    tool = [
        sys.executable,
        "-I",
        "-B",
        ROOT / "scripts/research.py",
        "--release",
        release,
    ]

    def study(*args, doc=None):
        result = subprocess.run(
            [*tool, *args],
            cwd=work,
            env=local_env(work),
            timeout=120,
            input=b"" if doc is None else encode(doc),
            capture_output=True,
        )
        require(
            result.returncode == 0, f"isolated {args[0]} failed ({result.returncode})"
        )
        return json.loads(result.stdout)

    def rejected(operation, doc, code):
        result = subprocess.run(
            [*tool, operation, registry],
            cwd=work,
            env=local_env(work),
            timeout=120,
            input=encode(doc),
            capture_output=True,
        )
        require(
            result.returncode != 0 and code in result.stderr and not result.stdout,
            f"expected the CLI to reject {operation}",
        )

    def sync(*extra):
        return study(
            "sync",
            "--registry",
            registry,
            "--fixture",
            exchange,
            "--root",
            publisher,
            *extra,
        )

    def peer(name, steps=1):
        return study(
            "worker",
            "--root",
            work / name,
            "--fixture",
            exchange,
            "--steps",
            str(steps),
        )["outcomes"]

    port = ephemeral_port()
    address = f"127.0.0.1:{port}"
    api = [release / "bin/finance-api", "serve-isolated", data, registry, str(port)]
    with (
        read_only_catalog(registry) if browser else nullcontext(),
        postgres(work) as database,
        child(
            api,
            work,
            local_env(work),
            "research-api",
            lambda log: address.encode() in log.splitlines(),
        ),
        gateway(release, work, database, "http://" + address) as (http, token),
    ):
        http.read(PLANS, expected=401)
        if browser:
            # Use a new fixture for this scenario. The regular gateway limits
            # and the same package serve both the CLI and browser exercises.
            document = study("example")
            inbox = registry / "research-v2"
            inbox.chmod(0o750)
            try:
                rejected("register", document, b"study_unavailable")
                require(not list(inbox.iterdir()), "unsafe inbox received a write")
            finally:
                inbox.chmod(0o700)
            preview = study("preview", registry, doc=document)
            digest = preview["digest"]
            browser_step(work, http, token, document=document, digest=digest)
            row = study("list", registry)["items"][0]
            require(
                row["plan"] == preview
                and row["state"] == "active"
                and [a["action"] for a in row["actions"]] == ["pause", "resume"],
                "browser and CLI disagree about the version or actions",
            )
            sync()
            require(peer("first") == {"accepted": 1}, "browser plan not discovered")
            require(
                peer("second", 8).get("accepted") == 3,
                "new peer did not finish browser plan",
            )
            require(
                sync("--verify")["studies"][digest] == "complete",
                "report failed verification",
            )
            result = study("list", registry)["items"][0]["progress"]
            report = result["report"]
            raw = (publisher / f"report-{report}.json").read_bytes()
            require(
                sha256(raw).hexdigest() == report and result["verdict"] == "simulation",
                "browser evidence does not match the report",
            )
            browser_step(work, http, token, report=report)
            require(
                sync()["studies"][digest] == "cancelled",
                "browser cancellation not applied",
            )
            print(
                "PASS isolated browser: CLI import, confirmation, peers, report and cancel"
            )
            return

        def request(suffix="", body=None, status=200):
            headers = {
                "Authorization": "Bearer " + token,
                "Content-Type": "application/json",
            }
            return http.read(
                PLANS + suffix,
                data=None if body is None else encode(body),
                headers=headers,
                expected=status,
            )

        require(request() == {"items": []}, "the isolated inbox must start empty")
        document = study("example")
        preview = study("preview", registry, doc=document)
        require(
            request("/preview", document) == preview,
            "different browser and CLI compilation",
        )
        digest = preview["digest"]
        require(
            sha256(preview["canonical"].encode()).hexdigest() == digest,
            "incorrect plan digest",
        )
        require(request() == {"items": []}, "preview registered a version")
        # Use the local compiler for two negative cases. Keep the HTTP exercise
        # within the gateway's normal write allowance, with no test override.
        duplicate = document["content"][:-1] + ',"seed":42}'
        rejected("preview", {"content": duplicate}, b"invalid_study")
        registered = request(body=document)
        require(
            registered == study("register", registry, doc=document),
            "lost receipt did not reconcile",
        )
        changed = json.loads(document["content"])
        changed["seed"] += 1
        request(body={"content": encode(changed).decode()}, status=409)
        require(
            request()["items"] == [registered],
            "same-version conflict overwrote or duplicated the plan",
        )

        def control(action, revision, value=0, expected=200):
            change = dict(
                digest=digest, expected_revision=revision, action=action, value=value
            )
            result = request("/control", change, expected)
            if expected == 200:
                require(
                    result == study("control", registry, doc=change),
                    "control replay was not idempotent",
                )
                require(
                    result["revision"] == revision + 1, "unexpected control revision"
                )
            return result

        sync()
        # The publisher is not running while a new node discovers the work.
        require(
            peer("first") == {"accepted": 1}, "cold start did not finish a candidate"
        )
        sync()
        progress = request()["items"][0]["progress"]
        require(len(progress["accepted"]) == 1, "partial progress was not visible")
        control("pause", 0)
        control("resume", 0, expected=409)
        require(sync()["studies"][digest] == "paused", "stop was not delivered")
        require(peer("second") == {"idle": 1}, "paused work was claimed")
        control("priority", 1, 4)
        rejected(
            "control",
            dict(
                digest=digest,
                expected_revision=2,
                action="lower_budget",
                value=preview["max_attempts"],
            ),
            b"study_conflict",
        )
        control("lower_budget", 2, preview["max_attempts"] - 1)
        control("resume", 3)
        sync()
        require(
            peer("second", 8).get("accepted") == 3,
            "second node failed to resume from shared results",
        )
        require(
            sync("--verify")["studies"][digest] == "complete",
            "independent verification failed",
        )
        require(
            peer("first") == {"idle": 1},
            "returning node repeated a completed experiment",
        )
        require(
            request() == study("list", registry),
            "gateway and CLI disagree after verification",
        )
        item = request()["items"][0]
        p = item["progress"]
        require(
            item["revision"] == p["revision"] == 4 and len(item["actions"]) == 4,
            "incomplete audit",
        )
        require(
            p["status"] == "complete"
            and p["verdict"] == "simulation"
            and p["permission"] == "generated",
            "unverified conclusion or incorrect data classification",
        )
        require(
            len(set(p["accepted"])) == 3 and not p["pending"] and p["attempts"] == 4,
            "results were lost or double-counted",
        )
        require(
            p["conflicts"] == p["duplicates"] == p["failures"] == 0,
            "unexpected attempt outcome",
        )
        require(isinstance(p["finding"]["net_return"], str), "exact decimal lost")
        report = p["report"]
        raw = (publisher / f"report-{report}.json").read_bytes()
        require(sha256(raw).hexdigest() == report, "report readback digest differs")
        summary = study(
            "inspect", "--root", work / "reader", "--fixture", exchange, "--brief"
        )["items"]
        require(
            len(summary) == 1
            and summary[0]["digest"] == digest
            and summary[0]["summary"]["report"] == report,
            "new reader could not trace the report",
        )
        control("cancel", 4)
        control("resume", 5, expected=409)
        require(
            sync()["studies"][digest] == "cancelled" and peer("second") == {"idle": 1},
            "cancel was not terminal",
        )
        require(
            (publisher / f"report-{report}.json").read_bytes() == raw,
            "cancel removed historical evidence",
        )

    week = study(
        "weekly",
        "--root",
        work / "first",
        "--start",
        str(start),
        "--end",
        str(int(time.time()) + 1),
    )
    require(
        set(week)
        == {"reference", "resource_trend", "coverage", "paper", "observation"},
        "local measurements escaped the private report",
    )
    require(
        week["observation"] == week["resource_trend"] == "unknown",
        "missing samples became measurements",
    )
    record = (work / "first" / f"week-{week['reference']}.json").read_bytes()
    require(
        sha256(record).hexdigest() == week["reference"],
        "weekly report did not round-trip",
    )
    require(
        json.loads(record)["attempts"]["accepted"] == 1,
        "local attempts disagree with the shared result",
    )
    verify_search(study)
    for case in ("drive", "archive"):
        result = subprocess.run(
            [
                release / "runtime/venv/bin/python",
                "-I",
                "-B",
                ROOT / f"tests/research_{case}.py",
                release,
            ],
            cwd=work,
            env=local_env(work),
            capture_output=True,
            timeout=180,
        )
        require(result.returncode == 0, f"isolated synthetic {case} exercise failed")
        print(f"PASS isolated synthetic {case} exercise")
    for kind in ("paper", "coverage"):
        result = study(kind, "drill")
        require(
            result["source"] == "synthetic" and result["passed"] == result["total"] > 0,
            f"synthetic {kind} drill failed",
        )
    print(
        "PASS synthetic study: common compiler, control replay, cold peers, report, private week, equal budgets and drills"
    )


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--release", type=Path, required=True)
    parser.add_argument(
        "--browser", action="store_true", help="also test the built UI using Chrome"
    )
    args = parser.parse_args()
    release = args.release.resolve(strict=True)
    verify_release(release)
    subprocess.run(
        [
            release / "runtime/venv/bin/python",
            "-I",
            "-B",
            "-S",
            ROOT / "tests/research_calendar.py",
        ],
        env={"LANG": "C.UTF-8", "PATH": os.defpath},
        timeout=120,
        check=True,
    )
    # Keep all study data outside source checkouts, including builds rooted in /tmp.
    with tempfile.TemporaryDirectory(
        prefix="research-check.", dir="/var/tmp"
    ) as directory:
        exercise(release, Path(directory))
    if args.browser:
        with tempfile.TemporaryDirectory(
            prefix="research-ui.", dir="/var/tmp"
        ) as directory:
            exercise(release, Path(directory), browser=True)
    with tempfile.TemporaryDirectory(
        prefix="research-card.", dir="/var/tmp"
    ) as directory:
        work = Path(directory).resolve()
        subprocess.run(
            [
                release / "runtime/venv/bin/python",
                "-I",
                "-B",
                ROOT / "tests/research_components.py",
                release,
            ],
            cwd=work,
            env={**local_env(work), "TMPDIR": str(work)},
            timeout=360,
            check=True,
        )
        exercise_library(
            release,
            work,
            read_only_catalog,
            browser_step=browser_step if args.browser else None,
        )
    with tempfile.TemporaryDirectory(
        prefix="research-projection.", dir="/var/tmp"
    ) as directory:
        exercise_library(
            release,
            Path(directory).resolve(),
            read_only_catalog,
            projected=True,
            browser_step=browser_step if args.browser else None,
        )
    if args.browser:
        # Keep the exact JSON import and exercise the native card editor against
        # an independent empty registry. No duplicate registration can mask a bug.
        with tempfile.TemporaryDirectory(
            prefix="research-form.", dir="/var/tmp"
        ) as directory:
            exercise_library(
                release,
                Path(directory).resolve(),
                read_only_catalog,
                projected=True,
                native=True,
                browser_step=browser_step,
            )


if __name__ == "__main__":
    try:
        main()
    except BrowserFailure as error:
        raise SystemExit(str(error)) from None
