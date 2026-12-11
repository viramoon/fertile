"""Enforce the script checks while keeping the measured legacy diagnostics visible."""

from collections import Counter
from hashlib import sha256
import json
from pathlib import Path
import subprocess
import sys


SCRIPTS = Path(__file__).resolve().parent
BASELINE = SCRIPTS / "python-static-baseline.json"


def digest(content):
    return sha256(content).hexdigest()


def diagnostic_key(diagnostic):
    path = Path(diagnostic["file"])
    start = diagnostic["range"]["start"]
    source = path.read_text(encoding="utf-8").splitlines()[start["line"]].strip()
    relative = path.relative_to(SCRIPTS).as_posix()
    rule = diagnostic.get("rule", diagnostic["severity"])
    fingerprint = digest(f"{source}\n{diagnostic['message']}".encode())
    return f"{relative} {rule} {fingerprint}"


def check_format(baseline):
    command = ["ruff", "format", "--no-cache", "--check"]
    full = subprocess.run([*command, "."], cwd=SCRIPTS, check=False)
    if full.returncode != 1:
        return full.returncode

    changed = [
        path.relative_to(SCRIPTS).as_posix()
        for path in SCRIPTS.rglob("*")
        if path.is_file()
        and path.suffix in {".py", ".pyi"}
        and baseline.get(path.relative_to(SCRIPTS).as_posix()) != digest(path.read_bytes())
    ]
    if changed:
        result = subprocess.run([*command, *sorted(changed)], cwd=SCRIPTS, check=False)
        if result.returncode:
            return result.returncode
    print("Ruff format: only the recorded unchanged files need formatting.", flush=True)
    return 0


def check_types(baseline):
    command = ["pyright", "--pythonpath", sys.executable, "--warnings", "--outputjson"]
    result = subprocess.run(command, cwd=SCRIPTS, stdout=subprocess.PIPE, text=True, check=False)
    if result.returncode not in {0, 1}:
        print(result.stdout, end="", file=sys.stderr)
        return result.returncode

    report = json.loads(result.stdout)
    if result.returncode and not any(
        item["severity"] in {"error", "warning"} for item in report["generalDiagnostics"]
    ):
        print(result.stdout, end="", file=sys.stderr)
        return result.returncode
    known = Counter(baseline)
    existing = unexpected = 0
    for item in report["generalDiagnostics"]:
        if item["severity"] not in {"error", "warning"}:
            continue
        key = diagnostic_key(item)
        if known[key] > 0:
            known[key] -= 1
            existing += 1
        else:
            line = item["range"]["start"]["line"] + 1
            print(f"{item['file']}:{line}: {item['message']}", file=sys.stderr)
            unexpected += 1
    print(f"Pyright: {existing} recorded diagnostics, {unexpected} new diagnostics.", flush=True)
    return int(unexpected != 0)


def main():
    baseline = json.loads(BASELINE.read_text(encoding="utf-8"))
    lint = subprocess.run(["ruff", "check", "--no-cache", "."], cwd=SCRIPTS, check=False)
    formatting = check_format(baseline["ruff_format"])
    types = check_types(baseline["pyright"])
    return int(bool(lint.returncode or formatting or types))


if __name__ == "__main__":
    raise SystemExit(main())
