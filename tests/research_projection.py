"""Bind one authorized synthetic table to a non-simulation v3 projection, entirely offline."""

from datetime import date, timedelta
from hashlib import sha256
import json
import os
from pathlib import Path
import shutil
import subprocess

from e2e_smoke import require
from research_evidence import PLANS, create, encode
from t3b_integration import local_env

SCOPE = {
    "category": "prediction",
    "verification": "verified",
    "visibility": "recorded",
    "source_id": "synthetic-audit",
    "instrument": "SYN",
    "window_ns": "1800000000000",
    "latency_ns": "1",
    "timezone": "UTC",
    "baseline": "equal-width-v1",
    "train": 12,
    "validation": 10,
}
CARD_FIELDS = (
    "research_id",
    "version",
    "template",
    "card_digest",
    "as_of_ns",
    "cost_bps",
)
ROOT = Path(__file__).resolve().parent


def read(path):
    return json.loads(path.read_bytes())


def mapped_reading(reading):
    """Keep the old display table and add 30 explicitly numbered observations."""
    sheet = read(reading.sheet)
    names = ("日期", "决策纳秒", "下界", "上界", "基准中点", "结算")
    rows = sheet["values"]
    rows.append(names)
    first = date(2023, 1, 3)
    day = first
    for number in range(30):
        while day.weekday() >= 5 or day == date(2023, 1, 16):
            day += timedelta(days=1)
        at = ((day - date(1970, 1, 1)).days * 86400 + 15 * 3600) * 10**9 + 1
        inside = number % 3 != 0
        close = "101" if inside != (number % 5 == 0) else "99"
        bounds = ("100.500", "101.500") if inside else ("98.500", "99.500")
        rows.append([day.isoformat(), str(at), *bounds, "101", close])
        day += timedelta(days=1)
    reading.sheet.write_bytes(encode(sheet))
    manifest = read(reading.manifest)
    grid = manifest["sources"][1]
    grid["sha256"] = sha256(reading.sheet.read_bytes()).hexdigest()
    grid["views"].append(
        {
            "role": "data",
            "id": "predictions",
            "title": "合成区间逐期核对",
            "description": "决策和结算均来自离线合成带。",
            "first_column": 1,
            "first_row": 9,
            "last_row": 38,
            "header_row": 8,
            "date_column": names[0],
            "columns": [
                {
                    "name": name,
                    "label": name,
                    "kind": ("date", "identifier")[i] if i < 2 else "decimal",
                    "unit": ("day", "ns")[i] if i < 2 else "points",
                    "zone": "UTC",
                    "missing": ["", "N/A"],
                }
                for i, name in enumerate(names)
            ],
        }
    )
    card = manifest["cards"][0]
    card.update(
        research_id="mapped-audit",
        status="historical",
        data_gaps=[],
        study_scope=SCOPE,
        as_of_ns="1704067200000000001",
        cost_bps="5.0000000000000001",
        tables=["history", "predictions"],
    )
    reading.manifest.write_bytes(encode(manifest))
    expected = reading.publish(tables=2, rows=32)
    (card,) = expected["cards"]
    require(
        card["study_scope"] == SCOPE and "study_ready" not in card,
        "mapping lost or mutable permission stored on disk",
    )
    return expected


def permission(reading, allow):
    original = reading.dest.read_bytes()
    policy = read(reading.policy)
    policy["sources"][1]["derive"] = allow
    reading.policy.write_bytes(encode(policy))
    require(
        reading.manage("--publish")["state"] == "unchanged"
        and reading.manage("--verify")["state"] == "verified"
        and reading.dest.read_bytes() == original,
        "changing derivative permission replaced the reading",
    )


def project(reading, catalog):
    tools = reading.tools
    folder = tools.work / "compiler"
    folder.mkdir(mode=0o700)
    raw = folder / "table.json"
    export = [
        *tools.library,
        "--typed",
        reading.manifest,
        raw,
        "--policy",
        reading.policy,
    ]
    tools.run(export, failure="derivation_denied")
    require(not raw.exists(), "read-only table escaped into a projection")
    permission(reading, True)
    require(
        tools.run(export) == {"state": "exported", "tables": 2}, "typed export failed"
    )
    values = read(raw)
    (source,) = [row for row in catalog["sources"] if row["entry_id"] == "predictions"]
    (table,) = [item for item in values["tables"] if item["source"] == source]
    require(
        values["schema"] == "library-values.v1"
        and values["library"] == read(reading.versions / "index.json")["current"]
        and values["valid_until"] == catalog["valid_until"]
        and source["locator"] == "A9:F38@8"
        and len(table["rows"]) == 30
        and table["rows"][0][1:]
        == ["1672758000000000001", "98.500", "99.500", "101", "101"],
        "typed table lost its source, version or exact precision",
    )
    (card,) = catalog["cards"]
    declaration = tools.study(
        "example", "--template", card["template"], "--expires-at", "4070908800"
    )
    spec = json.loads(declaration["content"])
    spec.update(card["study_scope"])
    spec.update({key: card[key] for key in CARD_FIELDS})
    # Offline compiler placeholder only, never a valid Web plan.
    spec["snapshot"] = "0" * 64
    create(folder / "spec", spec)
    records = folder / "records"
    with records.open("xb") as stream:
        os.fchmod(stream.fileno(), 0o600)
        for n, (_, instant, low, high, center, close) in enumerate(table["rows"], 9):
            at = int(instant)
            through = str(at + int(spec["window_ns"]))
            row = {
                "ref": sha256(encode([source, n])).hexdigest(),
                "instrument": spec["instrument"],
                "source_id": spec["source_id"],
                "decision_ns": instant,
                "available_ns": str(at - 1),
                "recorded_ns": instant,
                "through_ns": through,
                "settled_ns": through,
                "benchmark": 1,
                "observation": {
                    "origin": "original",
                    "posted_ns": str(at - 9),
                    "revised_ns": str(at - 1),
                    "center_ns": instant,
                    "low": low,
                    "high": high,
                    "center": center,
                    "close": close,
                },
            }
            stream.write(encode(row) + b"\n")
    inputs = ("--spec", folder / "spec", "--records", records)
    key = sha256(records.read_bytes()).hexdigest()
    review = tools.study("review-input", *inputs, "--input-sha256", key)
    require(
        review["input_sha256"] == key
        and review["observations"] == len(table["rows"])
        and review["expires_at"] == spec["expires_at"],
        "reviewed data changed",
    )
    approval = folder / "approval"
    create(
        approval,
        {
            "schema": "projection-grant.v1",
            "input_sha256": key,
            "design": review["design"],
            "expires_at": review["expires_at"],
            "license_digest": sha256(b"test-only").hexdigest(),
            "record_local": True,
            "derive_non_display": True,
            "cross_device": True,
            "retain_outputs": True,
            "redistribute": False,
        },
    )
    development, hidden = tools.work / "development", tools.work / "holdout"
    for path in (development, hidden):
        path.mkdir(mode=0o700)
    options = (
        *inputs,
        "--approval",
        approval,
        "--source",
        development,
        "--holdout-source",
        hidden,
    )
    bound = tools.study("project", *options)
    require(
        tools.study("project", *options) == bound,
        "projection replay changed the frozen request",
    )
    snapshot = bound["snapshot"]
    plan = read(development / f"plan-{snapshot}.json")
    require(
        snapshot != spec["snapshot"]
        and plan["source_sha256"] == key
        and plan["source"] == "projection"
        and json.loads(bound["content"]) == {**spec, "snapshot": snapshot}
        and (development / ("part-" + plan["study"] + ".bin")).is_file()
        and (hidden / ("part-" + plan["holdout"] + ".bin")).is_file()
        and {p.name for p in development.iterdir()}.isdisjoint(
            p.name for p in hidden.iterdir()
        ),
        "compiler mixed the candidate and holdout partitions",
    )
    document = {"content": bound["content"]}
    preview = tools.study("preview", tools.registry, document=document)
    require(
        preview["canonical"] == bound["content"]
        and preview["digest"] == bound["request"]
        and tools.study("list", tools.registry) == {"items": []},
        "offline projection changed or registered the plan",
    )
    return document, preview


def exercise_inputs(tools, work):
    """Use the real package's policy and sample codecs, never ambient loads or cloud settings."""
    output = subprocess.check_output(
        [
            *tools.python,
            "-c",
            """
from dataclasses import asdict, replace
import json, sys, time
sys.path.insert(0, sys.argv[1])
from fertile_finance.runtime.research.resources import fixture_policy, fixture_sample
print(json.dumps([asdict(replace(fixture_policy(), max_sample_age=900)),
                  asdict(fixture_sample(int(time.time())))]))
""",
            tools.release / "finance/python",
        ],
        cwd=work,
        timeout=15,
        env=local_env(work),
    )
    for name, content in zip(("policy", "health"), json.loads(output), strict=True):
        create(work / name, content)


def evaluate_projection(tools, plan, *, readback=None):
    request = plan["digest"]
    spec = json.loads(plan["canonical"])
    exchange = tools.work / "synthetic"
    input_area = exchange / "exampleInput"
    output = exchange / "exampleOutput"
    for path in (exchange, input_area, output):
        path.mkdir(mode=0o700)
    (exchange / "synthetic-only").touch(mode=0o600)
    rclone = exchange / "rclone"
    shutil.copyfile(ROOT / "research_test_remote.py", rclone)
    rclone.chmod(0o700)
    hidden = tools.work / "holdout"
    development = tools.work / "development"
    parties = {
        "publisher": ["publish", "report"],
        "worker": ["research"],
        "evaluator": ["publish", "research", "report", "holdout"],
    }
    for role, purposes in parties.items():
        root = tools.work / role
        root.mkdir(mode=0o700)
        # The executable above accepts just these local directories. No OAuth material.
        with (root / "exchange.conf").open("x") as file:
            os.fchmod(file.fileno(), 0o600)
            file.write(
                "[research-in]\ntype=drive\nroot_folder_id=exampleInput\n"
                "[research-out]\ntype=drive\nroot_folder_id=exampleOutput\n"
            )
        create(
            root / "grant",
            {
                "schema": "study-grant.v2",
                "request": request,
                "snapshot": spec["snapshot"],
                "input": input_area.name,
                "output": output.name,
                "purposes": purposes,
                "expires_at": spec["expires_at"],
                "cross_device": True,
                "derive_non_display": True,
                "retain_outputs": True,
                "redistribute": False,
                "cohort": "1" * 64,
                "sole_evaluator": role == "evaluator",
            },
        )
        if role != "publisher":
            exercise_inputs(tools, root)

    def run(role, op, *options, permitted=True):
        root = tools.work / role
        flags = [
            "--root",
            root,
            "--drive-config",
            root / "exchange.conf",
            "--request",
            request,
        ]
        if permitted:
            flags.extend(["--grant", root / "grant"])
        if op == "sync":
            flags.extend(["--registry", tools.registry])
        if role == "publisher":
            flags.extend(["--source", development])
        else:
            flags.extend(["--policy", root / "policy", "--health", root / "health"])
        if role == "evaluator":
            flags.extend(["--source", hidden])
        return tools.study(
            "--rclone", rclone, op, *flags, *options, expected=0 if permitted else 1
        )

    def progress():
        value = tools.study("list", tools.registry)
        if readback:
            require(
                readback() == value, "Web and CLI disagree on protected study progress"
            )
        (item,) = value["items"]
        require(
            item["plan"] == plan and item["progress"]["revision"] == item["revision"],
            "another plan or control revision supplied the evidence",
        )
        return item["progress"]

    require(
        run("publisher", "sync", permitted=False)["studies"] == {request: "permission"}
        and not list(input_area.iterdir())
        and not list(output.iterdir()),
        "reading permission alone allowed research publication",
    )
    require(
        run("publisher", "sync")["studies"] == {request: "queued"},
        "approved projection was not published",
    )
    require(
        run("worker", "worker", "--phase", "candidate", "--steps", "5")["outcomes"]
        == {"accepted": 3, "idle": 1},
        "candidate phase crossed the protected boundary",
    )
    verify = ("--verify", "--verify-existing")
    require(
        run("evaluator", "sync", *verify)["studies"] == {request: "running"}
        and not list(output.glob("v2-open-*")),
        "early verification revealed the holdout",
    )
    pending = progress()
    require(
        pending["status"] == "running"
        and pending["attempts"] == 3
        and not pending["report"]
        and not pending.get("event_finding"),
        "protected study completed before the final receipt",
    )
    require(
        run("evaluator", "worker", "--phase", "holdout", "--steps", "1")["outcomes"]
        == {"accepted": 1},
        "independent projection holdout failed",
    )
    require(
        run("evaluator", "sync", *verify)["studies"] == {request: "complete"}
        and len(list(output.glob("v2-open-*"))) == 1,
        "no single final receipt",
    )
    result = progress()
    require(
        result["status"] == "complete"
        and result["verdict"] == "inconclusive"
        and result["permission"] == "report_approved"
        and result["attempts"] == 4
        and result["event_finding"]["evaluated"] == 8
        and not result.get("finding"),
        "unexpected report type or scoring window",
    )
    raw = (
        tools.work / "evaluator" / ("report-" + result["report"] + ".json")
    ).read_bytes()
    data = json.loads(raw)
    frozen = read(development / f"plan-{spec['snapshot']}.json")
    finding = result["event_finding"]
    require(
        sha256(raw).hexdigest() == result["report"]
        and data["request"] == request
        and data["spec"] == spec
        and data["plan"] == frozen
        and finding["source_sha256"] == frozen["source_sha256"]
        and finding["development_sha256"] == frozen["study"]
        and finding["holdout_sha256"] == frozen["holdout"]
        and finding["code_sha256"] == frozen["runner"]
        and data["schema"] == "event-evidence.v1",
        "projection report did not point back to the exact approved card",
    )
    (receipt,) = output.glob("v2-open-*")
    witness = receipt.read_bytes()
    repeated = run("evaluator", "sync", *verify)["studies"]
    require(repeated == {request: "complete"}, "repeat verification was not complete")
    require(
        list(output.glob("v2-open-*")) == [receipt] and receipt.read_bytes() == witness,
        "verifying an existing receipt reopened the holdout",
    )
    reread = progress()
    require(
        reread["synced_at"] >= result["synced_at"]
        and reread == {**result, "synced_at": reread["synced_at"]},
        "repeat verification moved the clock backwards or changed the evidence",
    )
    hidden_names = {
        f.name for f in hidden.iterdir() if f.name.startswith(("part-", "slice-"))
    }
    for root in (input_area, output, tools.work / "worker", tools.work / "publisher"):
        require(
            hidden_names
            and hidden_names.isdisjoint(p.name for p in root.rglob("*"))
            and not list(root.rglob("report-*.json")),
            "private evidence crossed a role boundary",
        )
    return reread


def exercise_projection(
    reading, expected, http, token, catalog, plans, unavailable, browser_step, *, native=False
):
    """Web permission is dynamic. The card, source revision and approved plan remain fixed."""
    tools = reading.tools
    headers = {"Authorization": "Bearer " + token, "Content-Type": "application/json"}
    (card,) = expected["cards"]

    def post(path, body, status=200):
        return http.read(path, data=encode(body), headers=headers, expected=status)

    def check_allowed(allowed, *, stale=False):
        mapped = {**card, "study_ready": allowed}
        wanted = {**expected, "cards": [mapped]}
        if stale:
            wanted["stale_reason"] = "source_changed"
        require(
            catalog() == wanted,
            "Web mapping or current derivative permission is incorrect",
        )
        return mapped

    def denied(body):
        for endpoint in (PLANS + "/preview", PLANS):
            rejected = post(endpoint, body, 403)
            require(
                rejected["error"]["code"] == "study_not_permitted",
                "Web failed to enforce the current mapping",
            )
        require(
            plans() == tools.study("list", tools.registry) == {"items": []},
            "a rejected request reached the registry",
        )

    check_allowed(False)
    reading.check_partial_restore(unavailable)
    document, plan = project(reading, expected)
    ready = check_allowed(True)
    spec = json.loads(document["content"])
    # Each variant is a valid-shaped request for a different or unauthorized input.
    for field, value in (
        ("snapshot", "0" * 64),
        ("expires_at", 4102444800),  # Beyond the fixed 2099-03-01 library permission.
        ("version", spec["version"] + 1),
        ("card_digest", "f" * 64),
        ("latency_ns", "2"),
        ("as_of_ns", str(int(spec["as_of_ns"]) - 1)),
        ("cost_bps", "5"),
    ):
        denied({"content": encode({**spec, field: value}).decode()})

    def stale():
        check_allowed(False, stale=True)
        denied(document)

    reading.check_stale(expected, inspect_stale=stale)
    check_allowed(True)
    require(
        post(PLANS + "/preview", document) == plan and plans() == {"items": []},
        "approved preview changed or registered the projection",
    )
    permission(reading, False)
    check_allowed(False)
    denied(document)
    permission(reading, True)
    check_allowed(True)
    require(
        post(PLANS + "/preview", document) == plan and plans() == {"items": []},
        "renewal changed the approved request",
    )
    if browser_step:
        def change_permission(allow):
            require(plans() == {"items": []}, "preview or revoked plan registered")
            permission(reading, allow)
            check_allowed(allow)
            if not allow:
                denied(document)

        browser_step(
            tools.work,
            http,
            token,
            card=ready,
            document=document,
            digest=plan["digest"],
            change_permission=change_permission if native else None,
        )
    else:
        require(
            post(PLANS, document)["plan"] == plan, "wrong approved request registered"
        )
    index = plans()
    (entry,) = index["items"]
    require(
        index == tools.study("list", tools.registry) and entry["plan"] == plan,
        "projection registration differs from CLI",
    )
    result = evaluate_projection(tools, plan, readback=plans)
    check_allowed(True)
    if browser_step:
        browser_step(
            tools.work,
            http,
            token,
            card=ready,
            digest=plan["digest"],
            report=result["report"],
            finding=result["event_finding"],
        )
    reading.revoke()
    unavailable()
    before = plans()
    post(PLANS, document, 503)
    require(
        before == plans() == tools.study("list", tools.registry),
        "withdrawn catalog rewrote a registered request",
    )
    control = {
        "digest": plan["digest"],
        "expected_revision": entry["revision"],
        "value": 0,
    }
    path = PLANS + "/control"
    paused = post(path, {**control, "action": "pause"})
    require(paused["state"] == "paused", "withdrawal prevented pause")
    control["expected_revision"] = paused["revision"]
    post(path, {**control, "action": "resume"}, 503)
    post(path, {**control, "action": "priority", "value": 2}, 503)
    require(
        post(path, {**control, "action": "cancel"})["state"] == "cancelled"
        and plans() == tools.study("list", tools.registry),
        "withdrawn input prevented cancellation or admitted another control",
    )
    print(
        "PASS mapped synthetic source, typed projection, permissions, isolated report and stop"
    )
