"""Build a pre-upgrade plan for offline migration and reconciliation tests."""

import json
from pathlib import Path
import tempfile

from host_config import check, decode, fields, read, write
from host_strategy import command, sha


def check_grant(strategy, folder):
    command(
        [
            strategy.env["FINANCE_PYTHON"],
            "-B",
            "-c",
            "from pathlib import Path; from fertile_finance.runtime.paper_feed import grant_label; "
            "import sys; grant_label(Path(sys.argv[1]))",
            folder / "grant.json",
        ],
        dict(strategy.env, PYTHONPATH=str(strategy.release / "finance/python")),
        "grant",
    )

def select(strategy, args):
    """Compile an offline fixture for validating historical policies during release checks."""
    strategy.ready()
    fields(args, "binding", "grant", "policy", "asset")
    check(args["asset"] in ("etf", "stock"), "plan")
    raw = args["binding"].encode()
    check(len(raw) <= 4096 and decode(raw).get("kind") == "PaperBinding", "plan")
    grant = args["grant"].encode()
    policy = args["policy"].encode()
    check(len(grant) <= 4096 and len(policy) <= 65536, "plan")
    decode(grant)
    # Recompile from the verified local library. Do not allow experimental bindings.
    with tempfile.TemporaryDirectory(dir=strategy.session) as temp:
        stage = Path(temp)
        write(stage / "grant.json", grant)
        check_grant(strategy, stage)
        write(stage / "binding", raw)
        command(
            [
                strategy.bin / "finance-strategies",
                "bind",
                "--input",
                stage / "binding",
                "--output",
                stage / "plan.json",
            ],
            strategy.env,
            "plan",
        )
        plan = sha(read(stage / "plan.json"))
        target = decode(read(stage / "plan.json"))["instruments"]["target"]
        if policy:
            strategy.check_policy(decode(policy), plan, target)
            write(stage / "policy.json", policy)
        contents = {
            "plan": plan,
            "grant": sha(grant),
            "policy": sha(policy) if policy else None,
            "asset": args["asset"],
            "generation": strategy.credential_generation(),
        }
        folder = strategy.session / sha(json.dumps(contents, sort_keys=True).encode())
        if not folder.exists():
            stage.rename(folder)
        strategy.auto.unlink(missing_ok=True)
        write(strategy.path, json.dumps(contents).encode())
        strategy.selection()
        strategy.failure = ""
