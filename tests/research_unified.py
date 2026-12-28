"""Run the installed release's research and Web entry points on disposable synthetic inputs."""

import argparse
import json
import os
from pathlib import Path
from shutil import copyfile
import subprocess
import sys
from tempfile import TemporaryDirectory

ROOT = Path(__file__).resolve().parents[1]
REVIEW = dict(
    verdict="inconclusive",
    finding="Synthetic release check",
    next_step="Do not promote",
    counterexample="No independent market sample",
    framework="Reopened the same approved inputs",
    data="Synthetic calendar and receipt checked",
)


def exercise(release, fixtures, work):
    source = release / "finance/python"
    sys.path[:0] = [str(source), str(fixtures)]
    from fertile_finance.runtime.unified import Evaluation, Workspace, indicator
    from fertile_finance.runtime.unified.cleaning import publish_cleaning
    from unified_fixture import catalog, idea, seed

    wrapper = release / "fertile/scripts/strategy-lab-python"

    def invoke(root, *args, web=False):
        command = [wrapper, "-I", "-B", "-m"]
        if web:
            command += ["fertile_finance.runtime.strategy_lab", *args]
        else:
            command += ["fertile_finance.runtime.unified", "--root", root, *args]
        return json.loads(subprocess.check_output(
            command, cwd=work, input=b"{}",
            env={"PATH": "/usr/bin:/bin", "LANG": "C.UTF-8", "FERTILE_LAB_ROOT": str(root)},
            timeout=60,
        ))

    research, host = work / "research", work / "host"
    for path in research, host:
        path.mkdir(mode=0o700)
        catalog(path)
    manifest = seed(research).dev_manifest
    ws, receiver = Workspace(research), Workspace(host)
    count = sum(p.row_count for p in manifest.partitions)
    publish_cleaning(
        ws.transport, manifest, input_rows=count, excluded={}, checks=["synthetic calendar"],
        input_sha256="a" * 64,
    )
    listing = invoke(research, "datasets")
    assert len(listing) == 1
    d = listing[0]
    src = ws.source(d["domain"], d["instruments"][0])
    assert ws.audit(src, require_cleaning=True)["verified_slice"]["rows"] == count
    receiver.mirror(ws.transport, [src])
    declaration = idea(
        data={"asset": src},
        steps=[indicator("trend", "return", "asset.close", period=5)],
        evaluate=Evaluation("trend", horizons=(1, 5), folds=3),
    )
    trial = ws.test(declaration)
    trial.review(**REVIEW)
    assert trial.metrics == ws.study(declaration.id).result().metrics
    assert len(trial.round["trials"][0]["result"]["factors"][0]["quintiles"]) == 5
    out = invoke(research, "export-round", declaration.id, "1")
    inbox = host / "study-inbox"
    inbox.mkdir(mode=0o700)
    copyfile(research / "study-outbox" / out["name"], inbox / (out["sha256"] + ".json"))
    for _ in range(2):
        assert invoke(host, "receive-round", "--approved-sha256", out["sha256"]) == trial.round["digest"]
    assert invoke(host, "studies", web=True) == invoke(research, "studies")
    assert not (host / "binding.json").exists()
    request = receiver.stage_binding(src, strategies=["anchor"])
    receipt = invoke(host, "bind", "--approved-sha256", request["sha256"])
    assert receipt["local_signals"] is False
    assert not (host / "panels").exists()
    assert not invoke(host, "catalog", web=True)["can_activate"]
    assert not invoke(host, "recoverable")
    print("Installed release passed private development import, study, delivery, and Web readback")


if __name__ == "__main__":
    os.umask(0o077)
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--release", type=Path, required=True)
    parser.add_argument("--fixtures", type=Path, default=ROOT / "finance/tests")
    args = parser.parse_args()
    with TemporaryDirectory() as d:
        exercise(args.release.resolve(strict=True), args.fixtures.resolve(strict=True), Path(d).resolve())
