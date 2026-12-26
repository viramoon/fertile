"""Disposable v2 reading catalog and v3 study, using only installed commands."""

from hashlib import sha256
import json
import os
import stat
import subprocess
from urllib.error import HTTPError
from urllib.request import Request

from e2e_smoke import require
from historical_studies import HistoricalStudies
from published_queue_readback import ephemeral_port
from t3b_integration import child, gateway, local_env, postgres

LIBRARY = "/api/v1/research/library"
PLANS = "/api/v1/research/plans"
TEMPLATES = (
    "prediction-audit-v1",
    "drawdown-audit-v1",
    "expiry-pricing-v1",
    "intraday-direction-v1",
    "event-surprise-v1",
    "news-window-v1",
    "decision-window-v1",
)


def encode(value):
    return json.dumps(value, sort_keys=True, separators=(",", ":")).encode()


def create(path, value):
    data = encode(value)
    with path.open("xb") as stream:
        os.fchmod(stream.fileno(), 0o600)
        stream.write(data)
    return sha256(data).hexdigest()


def fixture(work):
    """The first rows are explanatory. The explicit range owns its header."""
    source = work / "export"
    policy = work / "access/permit.json"
    destination = work / "published/library.json"
    for path in (source, policy.parent, destination.parent):
        path.mkdir(mode=0o700)
    doc = {"parent_id": "synthetic", "file_id": "article", "tab": "t.0"}
    grid = {"parent_id": "synthetic", "file_id": "table", "gid": 17}
    create(
        policy,
        {
            "schema": "library-access.v1",
            "valid_until": "2099-03-01T00:00:00Z",
            "sources": [
                {**item, "display": True, "derive": False} for item in (doc, grid)
            ],
        },
    )

    def paragraph(text, style="NORMAL_TEXT"):
        return {
            "paragraph": {
                "paragraphStyle": {"namedStyleType": style},
                "elements": [{"textRun": {"content": text + "\n"}}],
            }
        }

    article = source / "观点.json"
    article_hash = create(
        article,
        {
            **doc,
            "observed_revision": "r1",
            "title": "区间核对",
            "body": {
                "content": [
                    paragraph("原帖与独立核对", "HEADING_1"),
                    paragraph("合成观点仅用于验收。未结算的预测暂不计分。"),
                    {
                        "table": {
                            "tableRows": [
                                {
                                    "tableCells": [
                                        {"content": [paragraph("合成反例")]}
                                    ],
                                }
                            ]
                        }
                    },
                ]
            },
        },
    )
    sheet = source / "原表.json"
    sheet_hash = create(
        sheet,
        {
            **grid,
            "observed_revision": "r2",
            "title": "区间核对",
            "values": [
                [],
                ["口径说明"],
                [],
                [],
                ["日期", "比例", "编号", "文字"],
                ["2023-12-28", "7.500%", "9007199254740993", "=1+1"],
                ["2023-12-29", "N/A", "009", "待结算"],
            ],
        },
    )

    def column(label, kind, unit):
        return {
            "name": label,
            "label": label,
            "kind": kind,
            "unit": unit,
            "zone": "America/New_York",
            "missing": ["", "N/A"],
        }

    def identity(item, path, revision, digest):
        return {
            **item,
            "revision": revision,
            "input": path.name,
            "sha256": digest,
            "kind": "kol",
            "cutoff_ns": "1704067199999999999",
        }

    manifest = source / "manifest.json"
    create(
        manifest,
        {
            "schema": "library-sources.v2",
            "target_version": 2,
            "as_of": "2024-01-01",
            "sources": [
                {
                    **identity(doc, article, "r1", article_hash),
                    "views": [
                        {"role": "body", "id": "opinion", "title": "合成观点"},
                    ],
                },
                {
                    **identity(grid, sheet, "r2", sheet_hash),
                    "views": [
                        {
                            "role": "data",
                            "id": "history",
                            "title": "合成核对表",
                            "description": "独立核对，不计未结算行。",
                            "first_column": 1,
                            "first_row": 6,
                            "last_row": 7,
                            "header_row": 5,
                            "date_column": "日期",
                            "columns": [
                                column("日期", "date", "day"),
                                column("比例", "percent", "%"),
                                column("编号", "identifier", "text"),
                                column("文字", "text", "text"),
                            ],
                        }
                    ],
                },
            ],
            "cards": [
                {
                    "research_id": "synthetic-audit",
                    "version": 3,
                    "template": TEMPLATES[0],
                    "as_of_ns": "1704067200000000000",
                    "documents": ["opinion"],
                    "tables": ["history"],
                    "hypothesis": "区间命中率是否高于等宽基线",
                    "formula": "hits / settled",
                    "baseline": "equal-width-v1",
                    "cost_bps": "5",
                    "calendar": "XNYS",
                    "counterexamples": ["发布时间晚于观测时点"],
                    "data_gaps": ["真实行情"],
                    "cutoffs": "按决策日划分开发和留出集",
                    "freeze_rule": "揭示前冻结候选",
                    "status": "awaiting_data",
                }
            ],
        },
    )
    return manifest, sheet, policy, destination


class Installed:
    def __init__(self, release, work):
        self.release = release
        self.work = work
        self.python = [release / "runtime/venv/bin/python", "-I", "-B"]
        self.research = [
            *self.python,
            release / "fertile/scripts/research.py",
            "--release",
            release,
        ]
        self.library = [*self.python, release / "web/scripts/research_library.py"]
        self.registry = work / "registry"

    def run(self, command, *, document=None, failure=None, expected=0):
        result = subprocess.run(
            command,
            cwd=self.work,
            env=local_env(self.work),
            timeout=120,
            input=b"" if document is None else encode(document),
            capture_output=True,
        )
        if failure:
            require(
                result.returncode == 1
                and not result.stdout
                and json.loads(result.stderr)
                == {"state": "blocked", "reason": failure},
                "unexpected research catalog failure",
            )
            return None
        prefix = (
            self.library
            if command[: len(self.library)] == self.library
            else self.research
        )
        operation = command[len(prefix)]
        if operation == "--rclone":
            operation = command[len(prefix) + 2]
        require(
            result.returncode == expected,
            f"installed {operation} failed ({result.returncode})",
        )
        return json.loads(result.stdout)

    def study(self, *args, document=None, expected=0):
        return self.run([*self.research, *args], document=document, expected=expected)


class Reading:
    def __init__(self, tools):
        self.tools = tools
        self.manifest, self.sheet, self.policy, self.dest = fixture(tools.work)
        self.permit = self.dest.with_suffix(".json.readable")
        self.versions = self.dest.with_suffix(".json.versions")

    def manage(self, action, failure=None):
        options = [*self.tools.library, action]
        if action in ("--publish", "--dry-run"):
            options.append(self.manifest)
        options.append(self.dest)
        if action != "--revoke":
            options.extend(["--policy", self.policy])
        return self.tools.run(options, failure=failure)

    def publish(self, *, tables=1, rows=2):
        require(
            self.manage("--dry-run")
            == {
                "state": "checked",
                "documents": 1,
                "tables": tables,
                "rows": rows,
                "cards": 1,
                "added": 1 + tables,
                "changed": 0,
                "removed": 0,
                "known_version": False,
            }
            and not list(self.dest.parent.iterdir()),
            "dry run changed the catalog or miscounted source regions",
        )
        require(
            self.manage("--publish")["state"] == "published",
            "catalog was not published",
        )
        reading = self.dest.read_bytes()
        require(
            self.permit.is_file()
            and (self.versions / "index.json").is_file()
            and self.manage("--verify")["state"] == "verified"
            and self.manage("--publish")["state"] == "unchanged"
            and self.dest.read_bytes() == reading,
            "incomplete or non-idempotent publication",
        )
        for directory in (self.manifest.parent, self.policy.parent, self.dest.parent):
            for path in (directory, *directory.rglob("*")):
                info = path.lstat()
                require(
                    not path.is_symlink()
                    and info.st_uid == os.getuid()
                    and stat.S_IMODE(info.st_mode)
                    == (0o700 if path.is_dir() else 0o600),
                    "unexpected catalog permissions",
                )
        data = json.loads(reading)
        require(
            data["version"] == 2
            and data["tables"][0]["rows"][0][1:]
            == [
                "7.500%",
                "9007199254740993",
                "=1+1",
            ]
            and data["tables"][0]["rows"][1][2] == "009",
            "display precision or formula text was lost",
        )
        return data

    def check_stale(self, expected, read=None, *, inspect_stale=None):
        valid = self.sheet.read_bytes()
        self.sheet.write_bytes(valid + b" ")
        try:
            self.manage("--publish", failure="source_changed")
            require(
                self.manage("--verify")["state"] == "source_changed"
                and json.loads(self.dest.read_bytes()) == expected,
                "invalid export replaced or silently refreshed an approved reading",
            )
            if read:
                require(
                    read() == {**expected, "stale_reason": "source_changed"},
                    "Web did not retain and mark the last valid publication",
                )
            if inspect_stale:
                inspect_stale()
        finally:
            self.sheet.write_bytes(valid)
        require(
            self.manage("--publish")["state"] == "unchanged"
            and self.manage("--verify")["state"] == "verified",
            "repaired source could not be reconfirmed",
        )

    def check_partial_restore(self, denied):
        # Simulate loss of one part at a time, under this private test root.
        for path in (self.permit, self.versions / "index.json", self.dest):
            saved = self.tools.work / "held"
            path.rename(saved)
            try:
                denied()
            finally:
                saved.rename(path)
        original = self.dest.read_bytes()
        try:
            self.dest.write_bytes(b"{")
            denied()
        finally:
            self.dest.write_bytes(original)
        require(
            self.manage("--verify")["state"] == "verified", "restore was incomplete"
        )

    def revoke(self):
        require(
            self.manage("--revoke")["state"] == "revoked"
            and not self.dest.exists()
            and not self.permit.exists(),
            "withdrawal left reading access enabled",
        )


def inspect_card(tools, card):
    examples = {}
    for template in TEMPLATES:
        doc = tools.study(
            "example", "--template", template, "--expires-at", "4102444800"
        )
        plan = HistoricalStudies.inspect(tools.release, tools.registry, doc)
        require(
            doc["content"] == plan["canonical"]
            and sha256(doc["content"].encode()).hexdigest() == plan["digest"],
            f"Python and Rust disagree on the {template} example",
        )
        examples[template] = json.loads(doc["content"])
    spec = examples[card["template"]]
    for name in (
        "research_id",
        "version",
        "card_digest",
        "as_of_ns",
        "cost_bps",
        "baseline",
    ):
        spec[name] = card[name]
    require(
        spec["schema"] == "research.v3" and spec["snapshot"] == "synthetic",
        "example crossed the synthetic input boundary",
    )
    doc = {"content": encode(spec).decode()}
    plan = HistoricalStudies.inspect(tools.release, tools.registry, doc)
    require(
        plan["canonical"] == doc["content"]
        and plan["digest"] == sha256(doc["content"].encode()).hexdigest()
        and tools.study("list", tools.registry) == {"items": []},
        "binding the card changed the document or silently registered it",
    )
    return doc, plan


def evaluate(tools, plan, *, readback=None):
    """Use separate role roots. Synthetic runs cannot select an input vault."""
    digest = plan["digest"]
    share = ["--request", digest, "--fixture", tools.work / "exchange"]
    reader = tools.work / "review"
    compute = tools.work / "candidates"

    def sync(root, *options):
        return tools.study(
            "sync",
            *share,
            "--registry",
            tools.registry,
            "--root",
            root,
            *options,
        )

    def progress():
        value = tools.study("list", tools.registry)
        if readback:
            require(readback() == value, "Web and local CLI show different progress")
        (item,) = value["items"]
        require(item["plan"] == plan, "published plan changed")
        return item["progress"]

    require(
        sync(tools.work / "publisher")["studies"] == {digest: "queued"},
        "publish failed",
    )
    candidates = tools.study(
        "worker",
        *share,
        "--root",
        compute,
        "--phase",
        "candidate",
        "--steps",
        "5",
    )
    require(
        candidates["outcomes"] == {"accepted": 3, "idle": 1},
        "candidate process crossed the holdout boundary",
    )
    verify = ("--verify", "--verify-existing")
    early = sync(reader, *verify)
    pending = progress()
    require(
        early["studies"] == {digest: "running"}
        and pending["status"] == "running"
        and pending["attempts"] == 3
        and pending["verdict"] == "unknown"
        and not pending["report"]
        and not pending.get("event_finding")
        and not list(reader.glob("report-*.json")),
        "verification completed without a holdout receipt",
    )
    # The only remaining work is the synthetic holdout. The fixture cannot
    # accept a protected --source. A separate production-role drill verifies
    # explicit holdout authorization, vault isolation and the durable ledger.
    final = tools.study("worker", *share, "--root", reader, "--steps", "1")
    require(final["outcomes"] == {"accepted": 1}, "independent holdout failed")
    require(
        sync(reader, *verify)["studies"] == {digest: "complete"}, "unverified holdout"
    )
    result = progress()
    require(
        result["status"] == "complete"
        and result["verdict"] == "simulation"
        and result["permission"] == "generated"
        and result["attempts"] == 4
        and result["event_finding"]["evaluated"] > 0
        and not result.get("finding")
        and not list(compute.glob("report-*.json")),
        "unexpected v3 progress or verdict",
    )
    raw = (reader / f"report-{result['report']}.json").read_bytes()
    report = json.loads(raw)
    brief = tools.study(
        "inspect",
        *share,
        "--root",
        tools.work / "observer",
        "--brief",
    )["items"]
    require(
        sha256(raw).hexdigest() == result["report"]
        and report["schema"] == "event-evidence.v1"
        and report["spec"] == json.loads(plan["canonical"])
        and report["request"] == digest
        and len(brief) == 1
        and brief[0]["digest"] == digest
        and all(brief[0]["summary"][k] == report[k] for k in ("selection", "receipt"))
        and brief[0]["summary"]["report"] == result["report"],
        "independent reader lost the card, selection or final receipt",
    )
    require(
        sync(reader, "--stops-only") == {"stops": "synchronized"}
        and progress() == result,
        "stop propagation rewrote a verified summary",
    )
    return result


def private_read(http, path, *, status, token=None, method="GET", origin=None):
    # Use the loopback-only opener with redirects and proxies disabled.
    request = Request(http.origin + path, method=method)
    if token:
        request.add_header("Authorization", "Bearer " + token)
    if origin:
        request.add_header("Origin", origin)
    try:
        response = http.opener.open(request, timeout=10)
    except HTTPError as error:
        response = error
    with response:
        require(
            response.status == status,
            f"{method} {path} returned HTTP {response.status}",
        )
        require(
            response.headers.get("Cache-Control") == "no-store",
            "private read is cacheable",
        )
        body = response.read(1024**2)
        if method == "HEAD":
            require(not body, "private HEAD included a response body")
            return None
        return json.loads(body)


def reject_writes(http, token, document):
    headers = {"Authorization": "Bearer " + token, "Content-Type": "application/json"}
    for suffix in ("/preview", "/control"):
        result = http.read(PLANS + suffix, data=encode(document), headers=headers, expected=404)
        require(result["error"]["code"] == "not_found", "unexpected legacy write response")
    _, body = http.read(PLANS, data=encode(document), headers=headers, expected=405, json_body=False)
    require(not body, "unexpected study write body")


def check_default_quota(tools, library, database, origin):
    """Use a non-mutating strategy validation on the same default write budget."""
    with gateway(tools.release, tools.work, database, origin, library=library) as (
        http,
        token,
    ):
        headers = {
            "Authorization": "Bearer " + token,
            "Content-Type": "application/json",
        }
        for i in range(11):
            rejected = http.read(
                "/api/v1/strategies/validate",
                data=encode({}),
                headers=headers,
                expected=422 if i < 10 else 429,
            )
            require(
                rejected["error"]["code"]
                == ("invalid_request" if i < 10 else "rate_limited"),
                "stable gateway no longer enforces the default write quota",
            )
        require(
            private_read(http, PLANS, status=200, token=token) == {"items": []},
            "default limit test registered a request",
        )
    print("PASS unmodified stable Web profile rejects the eleventh strategy validation")


def exercise_library(release, work, catalog, *, browser_step=None, projected=False, native=False):
    tools = Installed(release, work)
    data = work / "data"
    for directory in (tools.registry, data):
        directory.mkdir(mode=0o700)
    reading = Reading(tools)
    if projected:
        from research_projection import exercise_projection, mapped_reading

        expected = mapped_reading(reading)
    else:
        expected = reading.publish()
    port = ephemeral_port()
    address = f"127.0.0.1:{port}"
    api = [
        release / "bin/finance-api",
        "serve-isolated",
        data,
        tools.registry,
        str(port),
    ]
    with (
        catalog(tools.registry),
        postgres(work) as database,
        child(
            api,
            work,
            local_env(work),
            "evidence-api",
            lambda log: address.encode() in log.splitlines(),
        ),
        gateway(
            release,
            work,
            database,
            "http://" + address,
            library=reading.dest,
            study_matrix=projected,
        ) as (
            http,
            token,
        ),
    ):
        for path in (LIBRARY, PLANS):
            for method in ("GET", "HEAD"):
                private_read(http, path, status=401, method=method)
        private_read(
            http, LIBRARY, status=403, token=token, origin="https://other.example.test"
        )

        def read():
            return private_read(http, LIBRARY, status=200, token=token)

        def plans():
            return private_read(http, PLANS, status=200, token=token)

        def unavailable():
            denied = private_read(http, LIBRARY, status=503, token=token)
            require(
                denied["error"]["code"] == "library_unavailable"
                and expected["cards"][0]["card_digest"] not in json.dumps(denied),
                "incomplete or withdrawn catalog remained readable",
            )

        if projected:
            check_default_quota(tools, reading.dest, database, "http://" + address)
            exercise_projection(
                reading, expected, http, token, read, plans, unavailable, browser_step, native=native
            )
            return
        require(read() == expected, "Web lost the approved reading copy")
        reading.check_partial_restore(unavailable)
        reading.check_stale(expected, read)
        catalog_copy = read()
        require(catalog_copy == expected, "Web lost the repaired catalog")
        (card,) = catalog_copy["cards"]
        doc, plan = inspect_card(tools, card)
        reject_writes(http, token, doc)
        require(plans() == {"items": []}, "disabled study routes changed the inbox")
        if browser_step:
            browser_step(work, http, token, card=card, digest=plan["digest"])
        history = HistoricalStudies(release, tools.registry)
        history.verify_closed(doc, plan["digest"])
        require(history.seed(doc)["plan"] == plan, "historical card changed")
        registered_index = plans()
        require(
            registered_index == tools.study("list", tools.registry)
            and len(registered_index["items"]) == 1
            and registered_index["items"][0]["plan"] == plan,
            "historical plan not visible to the same-version CLI",
        )
        result = evaluate(tools, plan, readback=plans)
        if browser_step:
            browser_step(
                work,
                http,
                token,
                card=card,
                report=result["report"],
                finding=result["event_finding"],
                digest=plan["digest"],
            )
        require(read() == expected, "simulation modified historical evidence")
        reading.revoke()
        unavailable()
        print(
            "PASS managed reading, v3 history, independent holdout, verified Web report and revocation"
        )
