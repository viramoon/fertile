"""Read only dual-verified ledger partitions into the already authorized snapshot targets."""

from contextlib import closing
from hashlib import sha256
from importlib import import_module
import json
from pathlib import Path
import re
import sqlite3
import time

from host_config import check, decode, read
from production_policy import current


def project(config, dev, holdout, cutoff, state, *, clock=time.time_ns):
    # Loaded only in a release that provides the optional catalog and projector.
    ContractCatalog = import_module("fertile_finance.data_layer.contract_catalog").ContractCatalog
    contracts = import_module("fertile_finance.data_layer.contract_history")
    projection = import_module("fertile_finance.data_layer.contract_projection")
    History = import_module("fertile_finance.data_layer.history_archive").History

    path = config.directory / "contract-archive.json"
    private = config.directory / "production"
    raw = read(path)
    manifest = decode(raw)
    check(
        manifest["schema"] == "contract-archive.v1"
        and type(manifest["datasets"]) is dict
        and set(manifest["datasets"]) <= set(projection.SOURCES),
        "license",
    )
    database = config.root / "data/market-radar/contracts.sqlite"
    check(database.is_file() and database.resolve() == database, "intent_evidence")
    catalog = ContractCatalog(database)
    selected = read(private / "history.json")
    sources = read(private / "research-snapshot.json")
    history = History(private / "history.json")
    bound = binding(config)
    result = {}
    for dataset, entry in manifest["datasets"].items():

        def permission(dataset=dataset, entry=entry):
            cfg = current(config)
            is_ib = projection.SOURCES[dataset][0] == "minutes"
            key = "ib" if is_ib else "theta"
            check(
                binding(config) == bound
                and read(path) == raw
                and read(private / "history.json") == selected
                and read(private / "research-snapshot.json") == sources
                and decode(read(private / "research-cutoff.json")) == {"dev_cutoff_ns": cutoff}
                and cfg["research_snapshot"]
                and cfg["archive_" + key]
                and cfg[key + "_cross_device"]
                and (cfg["ib"] if is_ib else cfg["theta"] != "off")
                and entry["license_id"] == cfg[key + "_license"]
                and ("hosted" not in entry["rights"] or cfg[key + "_hosted_colab"])
                and (
                    not is_ib
                    or (cfg["references_only"] is True and entry["references_only"] is True)
                )
                and type(entry["rights"]) is list
                and all(type(r) is str for r in entry["rights"]),
                "license",
            )
            # No access to IB equity history from the reference projection.
            return contracts.Scope(
                dataset,
                entry["license_id"],
                entry["approval"],
                entry["starts"],
                entry["expires"],
                entry["dev"],
                entry["holdout"],
                tuple(entry["rights"]),
            )

        try:
            archive = contracts.Archive(
                dev=dev, holdout=holdout, cutoff=cutoff, policy=permission, now=clock
            )
            for name in ("dev", "holdout"):
                archive.authorize(name)
            worker = projection.Projector(history, archive, catalog, Path(state) / journal(bound))
            summary = worker.tick(limit=4)
            result[dataset] = dict(
                checked=summary["checked"],
                committed=summary["committed"],
                blocked=len(summary["blocked"]),
                reason=next(iter(summary["blocked"]), "ok"),
            )
        except (OSError, ValueError, TypeError, KeyError, RuntimeError, sqlite3.Error):
            result[dataset] = dict(checked=0, committed=0, blocked=1, reason="archive_permission")
    return {"at": clock(), "binding": bound, "datasets": result}


def binding(config):
    """Receipts are scoped to the exact dataset grants, targets and locked boundary."""
    private = config.directory / "production"
    fingerprint = sha256()
    for path in (
        config.directory / "contract-archive.json",
        private / "history.json",
        private / "research-snapshot.json",
        private / "research-cutoff.json",
    ):
        fingerprint.update(sha256(read(path)).digest())
    return fingerprint.hexdigest()


def journal(stamp):
    check(re.fullmatch("[a-f0-9]{64}", stamp))
    return "contract-receipts-" + stamp + ".sqlite"


def receipt(owner, cfg, dataset, symbol, start, end, *, clock=time.time_ns):
    """Inspect prior development receipts only. No new download or holdout lookup."""
    from production_status import _connect_readonly
    from production_policy import cache_directory

    try:
        current_time = clock()
        config = owner.config
        status = decode(read(owner.run / "contract-status.json"))
        grant = decode(read(config.directory / "contract-archive.json"))["datasets"].get(dataset)
        key = "theta" if dataset.startswith("options_") else "ib"
        if not (
            grant
            and grant["starts"] <= current_time < grant["expires"]
            and grant["license_id"] == cfg[key + "_license"]
            and cfg["research_snapshot"]
            and cfg[key + "_cross_device"]
            and cfg["archive_" + key]
            and (cfg["theta"] != "off" if key == "theta" else cfg["ib"] and cfg["references_only"])
        ):
            return "not_entitled", None
        stamp = binding(config)
        if not (
            stamp == status.get("binding")
            and 0 <= current_time - status["at"] < 3600 * 10**9
            and status["datasets"].get(dataset, {}).get("reason") == "ok"
        ):
            return "unknown", None
        db_path = cache_directory(config, cfg) / "research-snapshot" / journal(stamp)
        source = "thetadata" if key == "theta" else "ibkr"
        with closing(_connect_readonly(db_path)) as db:
            results = db.execute(
                """SELECT day, body FROM receipts WHERE dataset=? AND symbol=? AND status='committed'
                   AND day BETWEEN ? AND ? ORDER BY day DESC LIMIT 512""",
                (dataset, symbol, start, end),
            )
            for day, rows in results:
                for item in json.loads(rows):
                    if item["destination"] != grant["dev"]:
                        continue
                    digest = item["manifest_sha256"]
                    if (
                        re.fullmatch("[a-f0-9]{64}", digest)
                        and re.fullmatch(
                            f"{source}/{dataset}/b32-[a-z2-7]+/{day}/dev/{digest}", item["prefix"]
                        )
                        and stamp == binding(config)
                    ):
                        return "archived", day
        return "unpublished", None
    except (OSError, ValueError, KeyError, RuntimeError, TypeError, sqlite3.Error):
        return "unknown", None
