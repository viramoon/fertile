"""Run one finite research operation with a minimal process environment."""

import os
from pathlib import Path
import re
import sys
from typing import NoReturn

PLANS = frozenset({"preview", "register", "list", "control"})
PEER = frozenset({"worker", "inspect", "measure", "qualify", "weekly", "example", "demo"})
TEMPLATES = frozenset(
    {
        "prediction-audit-v1",
        "drawdown-audit-v1",
        "expiry-pricing-v1",
        "intraday-direction-v1",
        "event-surprise-v1",
        "decision-window-v1",
        "news-window-v1",
    }
)
LOCAL_EVIDENCE = {
    "macro-input": {"spec", "tape", "config", "output", "tape-sha256", "checkpoint"},
    "review-input": {"spec", "records", "input-sha256"},
    "project": {"spec", "records", "approval", "source", "holdout-source"},
    "factors": {"root", "head", "data-root", "approval"},
}
BRIDGE = frozenset({"sync", *LOCAL_EVIDENCE})
TRANSFER_OPS = frozenset({"worker", "sync", "inspect"})
DEVICE_ENV = ("CUDA_VISIBLE_DEVICES", "CUDA_DEVICE_ORDER", "NVIDIA_VISIBLE_DEVICES")
OFFLINE = {
    "paper": ("paper_replay", {"drill", "compare"}),
    "coverage": ("coverage", {"drill", "check", "match"}),
}
# The packaged CLI uses argparse. Reject abbreviations and duplicate options
# before classifying the role, including the --option=value form.
TRANSPORT = {"root", "drive-config", "fixture", "grant"}
WORK = {"source", "policy", "health"}
WEEK = {"paper", "coverage", "start", "end", "cadence"}
OPTIONS = {
    **LOCAL_EVIDENCE,
    "demo": set(),
    "example": {"expires-at", "template"},
    "measure": {"root", "signals", "policy"},
    "qualify": {"root"},
    "weekly": {"root"} | WEEK,
    "worker": TRANSPORT | WORK | {"steps", "proof", "request", "phase"},
    "inspect": TRANSPORT | {"brief", "request"},
    "sync": TRANSPORT
    | WORK
    | WEEK
    | {"request", "registry", "observe-only", "verify", "verify-existing", "stops-only"},
    "drill": set(),
    "compare": {"plan", "feed", "triage", "grant", "details", "revisions"},
    "check": {"manifest", "approval", "objects", "seats", "weekly", "previous"},
    "match": {"template", "binding", "proof", "report", "details", "data"},
}
ENTRY = (
    "import runpy,sys;"
    "sys.path.insert(0,sys.argv.pop(1));"
    "runpy.run_module(sys.argv.pop(1),run_name='__main__',alter_sys=True)"
)
USAGE = """usage: python3 -I -B scripts/research.py [--release DIR] [--rclone FILE | --mirror DIR] OPERATION ...
research runtime: example | demo | measure | qualify | worker | inspect | weekly
approved local evidence: --release DIR macro-input | review-input | project | factors
offline evidence: paper drill | coverage drill | coverage check
approved replay: --release DIR --mirror DIR paper compare ...
synthetic comparison: benchmark [--details]
approved package: preview ROOT | register ROOT | list ROOT | control ROOT | sync | coverage match
Opt-in role service: python3 -I -B scripts/research_service.py --help
Documents and controls use standard input. Pass --help after a peer operation for its options.
"""


def flags(operation: str, tail: list[str]) -> set[str]:
    seen: set[str] = set()
    phase = None
    values = iter(tail)
    for word in values:
        if word in {"-h", "--help"} and len(tail) == 1:
            continue
        key, eq, value = word.partition("=")
        key = key.removeprefix("--")
        if not word.startswith("--") or key not in OPTIONS[operation]:
            raise ValueError
        if key in seen and key not in {"previous", "paper"}:
            raise ValueError
        seen.add(key)
        if key in {"brief", "verify", "observe-only", "verify-existing", "stops-only"}:
            if eq:
                raise ValueError
        else:
            if not eq:
                value = next(values, "")
            if not value or value.startswith("-"):
                raise ValueError
            if operation == "example" and key == "template" and value not in TEMPLATES:
                raise ValueError
            if operation in LOCAL_EVIDENCE:
                if key in {"tape-sha256", "checkpoint", "input-sha256", "head"}:
                    if not re.fullmatch(r"[0-9a-f]{64}", value):
                        raise ValueError
                elif not Path(value).is_absolute() or ".." in Path(value).parts:
                    raise ValueError
            # argparse's default conversion diagnostics include the raw value.
            # Reject malformed scalar inputs before handing over to the CLI.
            if key == "phase":
                if value not in {"candidate", "holdout"}:
                    raise ValueError
                phase = value
            if key == "request" and not re.fullmatch(r"[0-9a-f]{64}", value):
                raise ValueError
            if key in {"start", "end", "cadence", "steps", "expires-at"}:
                if not re.fullmatch(r"[0-9]{1,19}", value):
                    raise ValueError
    if phase and ("request" not in seen or (phase == "holdout") != ("source" in seen)):
        raise ValueError
    if "verify-existing" in seen and not {"verify", "request"} <= seen:
        raise ValueError
    if "stops-only" in seen and seen & {"verify", "observe-only", "verify-existing"}:
        raise ValueError
    return seen


def strategy_mirror(path: Path) -> str:
    # Only a separate, minimal strategy mirror is eligible. In particular,
    # never forward the service data root or a directory containing a ledger.
    cache = path / "private-strategies"
    for directory in (path, cache):
        if not directory.is_absolute() or directory.resolve(strict=True) != directory:
            raise ValueError
        info = directory.stat()
        if not directory.is_dir() or info.st_uid != os.getuid() or info.st_mode & 0o077:
            raise ValueError
    if any(item != cache for item in path.iterdir()):
        raise ValueError
    # Match Finance's history_paths check for a worktree file or repository HEAD.
    for parent in (cache, path, *path.parents):
        marker = parent / ".git"
        if marker.is_file() or (marker / "HEAD").is_file():
            raise ValueError
    return str(path)


def command(args: list[str]) -> tuple[list[str], dict[str, str]]:
    # A desktop with only the research dependencies needs neither an API
    # executable nor any deployment configuration. Resolve an explicitly
    # selected package once, so switching "current" cannot mix two releases.
    bundle = None
    if args[:1] == ["--release"]:
        if len(args) < 3 or not Path(args[1]).is_absolute():
            raise ValueError
        bundle = Path(args[1]).resolve(strict=True)
        args = args[2:]
    mirror = None
    if args[:1] == ["--mirror"]:
        if bundle is None or args[2:4] != ["paper", "compare"]:
            raise ValueError
        mirror = Path(args[1])
        args = args[2:]
    transport = None
    if args[:1] == ["--rclone"]:
        if len(args) < 3 or args[2] not in TRANSFER_OPS or not Path(args[1]).is_absolute():
            raise ValueError
        transport = Path(args[1])
        args = args[2:]
    if not args:
        raise ValueError
    op, *tail = args
    env = {
        "PATH": os.defpath,
        "LANG": "C.UTF-8",
        "OPENBLAS_NUM_THREADS": "1",
        "OMP_NUM_THREADS": "1",
        "MKL_NUM_THREADS": "1",
    }
    if op in PLANS:
        if bundle is None or len(tail) != 1 or not Path(tail[0]).is_absolute():
            raise ValueError
        return [str(bundle / "bin/finance-api"), "research", op, *tail], env
    source = (bundle or Path(__file__).resolve().parents[1]) / "finance/python"
    python = bundle / "runtime/venv/bin/python" if bundle else Path(sys.executable)
    module = "distributed"
    if op == "benchmark":
        # The shared entry point always uses the same bounded synthetic matrix.
        # Custom budgets and audit panels belong to the separate research tool.
        if tail not in ([], ["--details"]):
            raise ValueError
        module, operation = "benchmark", tail
    elif op in OFFLINE:
        module, allowed = OFFLINE[op]
        if not tail or tail[0] not in allowed:
            raise ValueError
        flags(tail[0], tail[1:])
        if tail[0] in {"match", "compare"}:
            if bundle is None:
                raise ValueError
            env["FINANCE_STRATEGY_BIN"] = str(bundle / "bin/finance-strategy")
            if tail[0] == "compare":
                if mirror is None:
                    raise ValueError
                env["FERTILE_DATA_ROOT"] = strategy_mirror(mirror)
        operation = tail
    else:
        if op not in PEER and not (op in BRIDGE and bundle):
            raise ValueError
        operation = args
        options = flags(op, tail)
        if op in LOCAL_EVIDENCE and tail not in (["--help"], ["-h"]):
            if op == "factors":
                if options not in ({"root"}, {"root", "head"}, {"root", "data-root", "approval"}):
                    raise ValueError
            elif options != LOCAL_EVIDENCE[op]:
                raise ValueError
        if op in {"worker", "qualify"} and "fixture" not in options:
            # Empty visibility masks must remain empty. Removing them can make
            # devices visible that were excluded by the local operator.
            env.update({key: os.environ[key] for key in DEVICE_ENV if key in os.environ})
        if op in TRANSFER_OPS:
            if "fixture" in options:
                if transport is not None:
                    raise ValueError
                # Fixtures never inherit a real transport, grant, input vault
                # or a report derived from a protected data source.
                if options & {"drive-config", "grant", "source", "proof", "paper", "coverage"}:
                    raise ValueError
            else:
                if transport is not None:
                    # Select only the explicitly trusted tool directory. Never
                    # forward the calling shell's PATH or fall back on removal.
                    binary = transport.resolve(strict=True)
                    if (
                        binary.name != "rclone"
                        or os.pathsep in str(binary.parent)
                        or not binary.is_file()
                        or not os.access(binary, os.X_OK)
                    ):
                        raise ValueError
                    env["PATH"] = str(binary.parent)
                if "drive-config" not in options:
                    if configured := os.environ.get("FINANCE_RESEARCH_DRIVE_CONFIG"):
                        env["FINANCE_RESEARCH_DRIVE_CONFIG"] = configured
    entry = "fertile_finance.runtime.research." + module
    if not (source / (entry.replace(".", "/") + ".py")).is_file():
        raise ValueError
    return [str(python), "-I", "-B", "-c", ENTRY, str(source), entry, *operation], env


def main() -> NoReturn:
    if sys.argv[1:] in ([], ["--help"]):
        print(USAGE, end="")
        raise SystemExit(0)
    os.umask(0o077)
    try:
        argv, env = command(sys.argv[1:])
        os.execve(argv[0], argv, env)
    except (OSError, ValueError, RuntimeError):
        print(
            "Research operation unavailable. Check the role, package and inputs.", file=sys.stderr
        )
        raise SystemExit(2) from None


if __name__ == "__main__":
    main()
