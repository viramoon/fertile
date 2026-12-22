"""Use the packaged Drive adapter with Finance's in-memory synthetic file service."""

from dataclasses import asdict, replace
from hashlib import sha256
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import time
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]


def require(condition, reason):
    if not condition:
        raise AssertionError(reason)


def exercise(release, work):
    sys.path[:0] = [str(release / "finance/python"), str(ROOT / "finance/tests")]
    from fertile_finance.core.research_plan import encode
    from fertile_finance.core.study_request import example
    from fertile_finance.runtime.research import distributed, storage
    from fertile_finance.runtime.research.resources import (
        fixture_policy,
        fixture_sample,
    )
    from test_distributed_recovery import SyntheticRemote

    inbox = work / "inbox"
    inbox.mkdir()
    request = example(int(time.time()) + 3600)
    registry = [release / "bin/finance-api", "research"]

    def catalog(op, body=b""):
        result = subprocess.run(
            [*registry, op, inbox],
            input=body,
            cwd=work,
            env={"LANG": "C.UTF-8", "PATH": os.defpath},
            timeout=30,
            capture_output=True,
        )
        require(result.returncode == 0, "temporary registry failed")
        return json.loads(result.stdout)

    catalog("register", encode({"content": encode(asdict(request)).decode()}))
    remote = SyntheticRemote()
    publications = []

    class LostReply(TimeoutError):
        pass

    def run(role, operation, *options, **observations):
        root = work / role
        root.mkdir(exist_ok=True)
        # Distinct local configurations. There is no real remote or access token.
        config = root / "transport"
        config.write_text(
            "[research-in]\ntype=drive\nroot_folder_id=syntheticInput\n"
            "[research-out]\ntype=drive\nroot_folder_id=syntheticOutput\n"
        )
        args = [operation, "--root", str(root), *options]
        if operation == "sync":
            args.extend(["--registry", str(inbox)])
        if operation == "worker" or "--verify" in options:
            sample = replace(fixture_sample(int(time.time())), **observations)
            for name, value in (("policy", fixture_policy()), ("health", sample)):
                path = root / name
                path.write_bytes(encode(asdict(value)))
                args.extend(["--" + name, str(path)])

        def transfer(argv, timeout, **kwargs):
            require(
                argv[argv.index("--config") + 1] == str(config),
                "wrong role configuration",
            )
            if argv[1] == "copyto":
                allowed = {"sync": "research-in:", "worker": "research-out:"}
                require(
                    operation in allowed and argv[3].startswith(allowed[operation]),
                    "role wrote outside its exchange area",
                )
            result = remote(argv, timeout, **kwargs)
            if argv[1] == "copyto" and argv[3].startswith("research-in:v2-release-"):
                inputs = [
                    name for area, name in remote.objects if area == "research-in:"
                ]
                require(
                    all(
                        any(name.startswith(prefix) for name in inputs)
                        for prefix in ("part-", "v2-input-")
                    ),
                    "manifest arrived before its dependencies",
                )
                publications.append(argv[3])
                if len(publications) == 1:
                    raise LostReply
            return result

        env = {"FINANCE_RESEARCH_DRIVE_CONFIG": str(config), "PATH": os.defpath}
        with (
            patch.dict(os.environ, env, clear=True),
            patch.object(storage, "command", new=transfer),
        ):
            return distributed.launch(distributed.parser().parse_args(args))

    try:
        run("publisher", "sync")
    except LostReply:
        pass
    else:
        raise AssertionError("missing acknowledgement did not interrupt publication")
    run("publisher", "sync")
    require(len(publications) == 1, "recovery republished the committed manifest")
    require("backend" in remote.calls, "Drive readback by file ID was not exercised")
    protected = run("protected", "worker", protected=True)
    require(
        protected["outcomes"] == {"idle": 1}
        and protected["waiting"] == {"protection": 1},
        "protected worker claimed a batch",
    )
    first = run("first", "worker")
    require(
        first["outcomes"] == {"accepted": 1}, "cold peer did not discover the request"
    )
    second = run("second", "worker", "--steps", "8")
    require(second["outcomes"] == {"accepted": 3, "idle": 1}, "peer did not resume")
    ready = run("publisher", "sync", "--verify")
    require(ready["studies"] == {request.key: "complete"}, "independent replay failed")
    entry = catalog("list")["items"][0]["progress"]
    brief = run("observer", "inspect", "--brief")["items"][0]
    key = entry["report"]
    require(
        entry["verdict"] == "simulation"
        and entry["attempts"] == 4
        and brief["digest"] == request.key
        and brief["summary"]["report"] == key
        and sha256((work / "publisher" / f"report-{key}.json").read_bytes()).hexdigest()
        == key,
        "role-specific readback does not match the synthetic report",
    )


if __name__ == "__main__":
    os.umask(0o077)
    with tempfile.TemporaryDirectory(prefix="study-drive.") as directory:
        exercise(Path(sys.argv[1]).resolve(strict=True), Path(directory))
    print("PASS synthetic Drive transport, lost receipt, protected and cold peers")
