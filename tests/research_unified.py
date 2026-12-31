"""Run the installed release's research and Web entry points on disposable synthetic inputs."""

import argparse
from decimal import Decimal
from hashlib import sha256
from inspect import signature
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


def verify_restricted(shown, original):
    """Only the read copy loses the benchmark. All strategy points and references survive."""

    def without_benchmark(value):
        if isinstance(value, list):
            return [without_benchmark(item) for item in value]
        if isinstance(value, dict):
            return {k: without_benchmark(v) for k, v in value.items() if k != "benchmark_return"}
        return value

    expected = without_benchmark(original)
    assert expected != original
    text = json.dumps(
        expected, ensure_ascii=False, allow_nan=False, sort_keys=True, separators=(",", ":")
    )
    assert shown == {**expected, "projection_digest": sha256((text + "\n").encode()).hexdigest()}


def exercise_open(work, invoke, *, restricted=False):
    """Verify the optional open research SDK through the same isolated release launcher."""
    from fertile_finance.runtime.unified import (
        Evaluation, Workspace, exhibit, expression, indicator, strategy,
    )
    from fertile_finance.runtime.unified.cleaning import publish_cleaning
    from unified_fixture import catalog, idea, seed

    supports_display = "display_allowed" in signature(seed).parameters
    research, host = work / "custom", work / "reader"
    for path in research, host:
        path.mkdir(mode=0o700)
        catalog(path)
    ws, reader = Workspace(research), Workspace(host)
    data = {}
    for label in ("asset", "peer"):
        domain, symbol = "synthetic/" + label, label.upper()
        options = {}
        if supports_display and not restricted and label == "asset":
            options["display_allowed"] = True
        manifest = seed(research, domain=domain, instrument=symbol, n=1532, **options).dev_manifest
        if supports_display:
            assert manifest.envelope.license.display_allowed is bool(options)
        publish_cleaning(
            ws.transport, manifest, input_rows=sum(p.row_count for p in manifest.partitions),
            excluded={}, checks=["synthetic daily grid"], input_sha256="a" * 64,
        )
        data[label] = ws.source(domain, symbol)
    sources = list(data.values())
    estimate = reader.estimate_mirror(ws.transport, sources)
    assert estimate["transfer_bytes"] > 0
    reader.mirror(ws.transport, sources, max_bytes=estimate["transfer_bytes"], require_cleaning=True)
    assert reader.estimate_mirror(ws.transport, sources)["transfer_bytes"] == 0

    def reports(metrics, series):
        return [
            exhibit(
                title=f"table {n}", description="Private appendix", kind="table",
                columns=[("rank", "decimal")], rows=[[Decimal(i)] for i in range(n)],
            )
            for n in (21, 121)
        ]

    holds = (2, 4, 5, 6, 8, 9)
    declaration = idea(
        id="custom", data=data, plan_digests=("a" * 64,), transfer_requests=("b" * 64,),
        steps=[
            indicator("asset_return", "return", "asset.close", period=7),
            indicator("peer_return", "return", "peer.close", period=13),
            expression("gap", ("sub", "asset_return", "peer_return")),
        ],
        evaluate=Evaluation(
            "gap", horizons=(7, 37), holding_bars=3, reports=(reports,), focus="hold-2",
            strategies=tuple(
                strategy(f"hold-{bars}", {"gap": "1"}, threshold="-1", holding_bars=bars)
                for bars in holds
            ),
        ),
    )
    ws.test(declaration)
    result = Workspace(research).study(declaration.id).result()
    assert result.appendix(1, offset=120, limit=1)["rows"] == [["120"]]
    assert result.metrics["presentation"]["failures"] == []
    result.review(**REVIEW)
    out = invoke(research, "export-round", declaration.id, "1")
    inbox = host / "study-inbox"
    inbox.mkdir(mode=0o700)
    copyfile(research / "study-outbox" / out["name"], inbox / (out["sha256"] + ".json"))
    for _ in range(2):
        assert invoke(host, "receive-round", "--approved-sha256", out["sha256"]) == result.round["digest"]
    summary = invoke(host, "studies", web=True)
    assert summary == invoke(research, "studies")
    study, = summary["studies"]
    assert study["object_ref"]["kind"] == "study_run"
    item, = study["rounds"]
    original = json.loads((inbox / (out["sha256"] + ".json")).read_bytes())["round"]
    if restricted:
        verify_restricted(item, original)
    else:
        assert item == original
    assert item["plan_digests"] == ["a" * 64] and item["transfer_requests"] == ["b" * 64]
    assert [len(x["rows"]) for x in item["exhibits"][:2]] == [21, 120]
    assert len(item["trials"]) == 3 + len(holds)
    enhancement = None
    for i, trial in enumerate(item["trials"]):
        full = result.series["equity_curves"][i]
        assert len(full) > 1500
        curve = trial["curve"]
        assert trial["result"].get("equity_curve", curve) == curve
        if "curve_digest" in trial:
            approved = ws.export_curve(study["id"], item["number"], i)
            copyfile(
                research / "study-outbox" / approved["name"], inbox / (approved["sha256"] + ".json")
            )
            assert reader.receive_curve(approved["sha256"]) == trial["curve_digest"]
            request = dict(
                study=study["id"], number=item["number"], digest=item["digest"], trial=i,
            )
            detail = invoke(host, "study-curve", web=True, body=request)
            enhancement = request, detail
            payload = json.loads((inbox / (approved["sha256"] + ".json")).read_bytes())
            if restricted:
                verify_restricted(detail, payload)
            else:
                assert detail == payload
            assert detail["schema"] == "strategy-curve.v1"
            assert detail["curve_digest"] == trial["curve_digest"]
            assert detail["original_points"] == len(full)
            curve = detail["curve"]
        assert len(curve) == 1500
        if restricted:
            assert all("benchmark_return" not in point for point in curve)
        else:
            assert curve[0] == full[0] and curve[-1] == full[-1]
            assert curve[0]["benchmark_return"] == "0"
            assert all("benchmark_return" in point for point in curve)
        assert trial["result"]["validation_start"] in {p["date"] for p in curve}
        if i >= 2:
            hold = (3, *holds)[i - 2]
            assert trial["horizon_days"] == 7 and trial["holding_bars"] == hold
            assert trial["funnel"]["funded"] == trial["funnel"]["periods"] // hold
    assert not (host / "binding.json").exists()
    if supports_display and not restricted:
        from fertile_finance.runtime.unified.data import INDEX

        # Withdraw only the synthetic reader's local index. Both approved inputs stay intact.
        assert enhancement is not None
        request, detail = enhancement
        feedback = invoke(host, "feedback", web=True)
        index = host / "dev" / INDEX
        removed = index.rename(work / "withdrawn-index")
        try:
            archived = invoke(host, "studies", web=True)["studies"][0]
            assert archived["object_ref"] == study["object_ref"]
            verify_restricted(archived["rounds"][0], original)
            assert invoke(host, "feedback", web=True) == feedback
            try:
                invoke(host, "study-curve", web=True, body=request)
            except subprocess.CalledProcessError as error:
                assert error.returncode == 2
                assert json.loads(error.output) == {"error": "invalid_request"}
            else:
                raise AssertionError("enhanced curve survived loss of its verified source")
        finally:
            removed.rename(index)
        assert invoke(host, "studies", web=True) == summary
        assert invoke(host, "study-curve", web=True, body=request) == detail
        print("Installed release preserved archived reviews and blocked curves after loss of inputs")
    print(
        "Installed release passed two-source study, private appendices and 1500-point readback",
        "without benchmark" if restricted else "with benchmark",
    )


def exercise(release, fixtures, work):
    source = release / "finance/python"
    sys.path[:0] = [str(source), str(fixtures)]
    from fertile_finance.runtime.unified import Evaluation, Workspace, indicator
    from fertile_finance.runtime.unified.cleaning import publish_cleaning
    from unified_fixture import catalog, idea, seed

    wrapper = release / "fertile/scripts/strategy-lab-python"

    def invoke(root, *args, web=False, body=None):
        command = [wrapper, "-I", "-B", "-m"]
        if web:
            command += ["fertile_finance.runtime.strategy_lab", *args]
        else:
            command += ["fertile_finance.runtime.unified", "--root", root, *args]
        return json.loads(subprocess.check_output(
            command, cwd=work, input=json.dumps(body or {}).encode(),
            env={"PATH": "/usr/bin:/bin", "LANG": "C.UTF-8", "FERTILE_LAB_ROOT": str(root)},
            timeout=60,
        ))

    research, host = work / "research", work / "host"
    for path in research, host:
        path.mkdir(mode=0o700)
    catalog(research)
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
    # Receiving a review on a clean host must not require an editable catalog.
    archive = invoke(host, "studies", web=True)
    assert archive == invoke(research, "studies")
    assert archive["scope"] is None and not (host / "catalog.json").exists()
    assert not (host / "binding.json").exists()
    assert not (host / "execution.json").exists()
    catalog(host)
    assert invoke(host, "studies", web=True) == invoke(research, "studies")
    assert not (host / "binding.json").exists()
    request = receiver.stage_binding(src, strategies=["anchor"])
    receipt = invoke(host, "bind", "--approved-sha256", request["sha256"])
    assert receipt["local_signals"] is False
    assert not (host / "panels").exists()
    assert not invoke(host, "catalog", web=True)["can_activate"]
    assert not invoke(host, "recoverable")
    print("Installed release passed private development import, study, delivery, and Web readback")
    if hasattr(Evaluation, "holding_bars"):
        exercise_open(work, invoke)
        if "display_allowed" in signature(seed).parameters:
            private = work / "no-display"
            private.mkdir(mode=0o700)
            exercise_open(private, invoke, restricted=True)


if __name__ == "__main__":
    os.umask(0o077)
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--release", type=Path, required=True)
    parser.add_argument("--fixtures", type=Path, default=ROOT / "finance/tests")
    args = parser.parse_args()
    with TemporaryDirectory() as d:
        exercise(args.release.resolve(strict=True), args.fixtures.resolve(strict=True), Path(d).resolve())
