#!/usr/bin/python3 -IB
"""Process-local synthetic storage. Only copy this executable into a fresh temporary directory."""

import hashlib
import json
import os
from pathlib import Path
import shutil
import sys
from tempfile import NamedTemporaryFile
import time

root = Path(__file__).parent
args = sys.argv[1:]
assert (root / "synthetic-only").is_file()
assert (
    not {
        "FERTILE_DATA_ROOT",
        "FERTILE_PROFILE",
        "FERTILE_RESEARCH_ROOT",
        "FINANCE_RESEARCH_DRIVE_CONFIG",
        "IB_ACCOUNT_MODE",
        "OTHER_TOKEN",
        "RCLONE_CONFIG",
    }
    & os.environ.keys()
)
if args == ["--config", "/dev/null", "backend", "help", "drive"]:
    print("### copyid")
    raise SystemExit
assert "--drive-skip-shortcuts" in args and "--config" in args
role = Path(args[args.index("--config") + 1]).parent.name
if role == "worker-spare":
    (root / "spare-access").touch()
area = args[args.index("--drive-root-folder-id") + 1]
assert area in {"exampleInput", "exampleOutput"}
folder = root / area
remote = "research-in:" if area == "exampleInput" else "research-out:"


def identity(path):
    return hashlib.sha256(str(path.stat().st_ino).encode()).hexdigest()


if args[0] == "lsjson":
    assert args[1] == remote
    if "--stat" in args:
        print('{"IsDir":true}')
    else:
        pattern = args[args.index("--include") + 1].removeprefix("/")
        assert "/" not in pattern and pattern != ".."
        if role == "worker-expiry" and pattern.startswith("v2-release-"):
            (root / "slow-listing").touch()
            time.sleep(20)
        print(
            json.dumps(
                [
                    {
                        "ID": identity(p),
                        "Path": p.name,
                        "Size": p.stat().st_size,
                        "ModTime": str(p.stat().st_mtime_ns),
                        "IsDir": False,
                    }
                    for p in folder.glob(pattern)
                ]
            )
        )
elif args[:2] == ["backend", "copyid"]:
    assert args[2] == remote
    [item] = [p for p in folder.iterdir() if identity(p) == args[3]]
    Path(args[4]).write_bytes(item.read_bytes())
    (root / "read-by-id").touch()
else:
    assert args[0] == "copyto" and args[2].startswith(remote)
    assert "--immutable" in args and "--ignore-existing" in args
    name = args[2].removeprefix(remote)
    assert "/" not in name and name != ".."
    if role == "publisher":
        assert remote == "research-in:"
    elif role.startswith("worker"):
        assert remote == "research-out:" and not name.startswith("v2-open-")
    elif role == "evaluator-early":
        assert name.startswith("research-access-")
    elif role == "evaluator":
        if remote == "research-in:":
            assert name.startswith(("research-access-", "v2-summary-"))
    else:
        raise ValueError("unexpected writer")
    if name.startswith("v2-release-"):
        assert list(folder.glob("part-*")) and list(folder.glob("v2-input-*"))
    if role == "worker-crash" and name.startswith("v2-event-"):
        assert json.loads(Path(args[1]).read_bytes())["kind"] == "claimed"
        (root / "blocked-claim").touch()
        until = time.monotonic() + 40
        while not (root / "resume-claim").exists():
            if time.monotonic() >= until:
                raise SystemExit(1)
            time.sleep(0.05)
    target = folder / name
    if not target.exists():
        # Stage outside both listings. Even a killed writer must not leave a
        # partial object that later --ignore-existing transfers would skip.
        with NamedTemporaryFile(dir=root, prefix=".upload-") as staged:
            with Path(args[1]).open("rb") as source:
                shutil.copyfileobj(source, staged)
            staged.flush()
            try:
                os.link(staged.name, target)
            except FileExistsError:
                # Another writer won. Drive.put still verifies its bytes by ID.
                if not target.is_file():
                    raise
    if name.startswith("v2-release-"):
        try:
            (root / "interrupt-once").unlink()
        except FileNotFoundError:
            pass
        else:
            raise SystemExit(1)
