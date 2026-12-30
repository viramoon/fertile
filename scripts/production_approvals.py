"""Closed holder imports. No file path, URL, broker route or shell commands from the UI."""

import os
import re
import time

from host_config import check, decode, fields, read, Refused, sync, write
from host_drive import profile, folder_id
import production_policy as policy

FILES = {
    "directory": "universe-policy.json",
    "publication": "universe-rclone.conf",
    "archive": "contract-archive.json",
}
FEEDS = {
    "reference": "reference-evidence.json",
    "options": "option-definitions.json",
    "definitions": "universe-definitions.json",
    "notices": "universe-notices.json",
}
DATASETS = {
    "futures_1m",
    "indexes_1m",
    "options_prints",
    "options_paired_quotes",
    "options_1m",
    "options_chain",
    "options_oi",
}
RIGHTS = {
    "record_local",
    "derive_non_display",
    "retain",
    "primary",
    "secondary",
    "cross_device",
    "research",
}
INVALID = "market_permission"


def unique_target(config, cfg, target):
    check(policy.folder(target) == target, "drive_folder")
    check(
        target
        not in {
            cfg[k]
            for k in (
                *policy.DATA_FOLDERS,
                *policy.RESEARCH_FOLDERS,
                "primary",
                "backup",
                "research_dev",
                "research_holdout",
            )
        },
        "drive_folder",
    )
    scope = f"root_folder_id = {target}".encode()
    check(scope not in policy._other_configured_folders(config), "drive_folder")
    setup = config.directory / "setup-rclone.conf"
    check(not os.path.lexists(setup) or folder_id(read(setup)) != scope, "drive_folder")


def token(value):
    return type(value) is str and re.fullmatch(r"[a-zA-Z0-9][a-zA-Z0-9_.@-]{0,159}", value)


def fresh(until, now):
    return type(until) is int and now < until < 2**63


def validate(config, cfg, key, raw, now):
    if key == "publication":
        content = profile(raw, "setup")
        unique_target(config, cfg, folder_id(content).decode().split(" = ")[1])
        return content
    values = decode(raw)
    if key == "directory":
        allowed = {
            "schema",
            "license",
            "official_pair",
            "definitions",
            "extend_scope",
            "evidence",
            "expires_ns",
            "cloud",
            "cross_device",
            "private",
            "destination",
            "folder",
            "candidate_search",
        }
        check(
            values.keys() <= allowed
            and values["schema"] == "listing-grant.v1"
            and values["license"] == cfg["databento_license"]
            and token(values["evidence"])
            and fresh(values["expires_ns"], now)
            and all(values[k] is True for k in ("official_pair", "extend_scope", "definitions"))
            and all(
                type(values.get(k, False)) is bool
                for k in ("candidate_search", "cloud", "private", "cross_device")
            ),
            INVALID,
        )
        if values.get("cloud"):
            check(
                values["destination"] == "universe"
                and values.get("private") is True
                and values.get("cross_device") is True,
                INVALID,
            )
            unique_target(config, cfg, values["folder"])
        else:
            check(
                not any(k in values for k in ("destination", "folder"))
                and not values.get("cross_device"),
                INVALID,
            )
    else:
        fields(values, "schema", "datasets")
        entries = values["datasets"]
        check(
            values["schema"] == "contract-archive.v1"
            and type(entries) is dict
            and entries
            and entries.keys() <= DATASETS,
            INVALID,
        )
        for dataset, entry in entries.items():
            if not isinstance(dataset, str) or not isinstance(entry, dict):
                raise Refused(INVALID)
            ib = not dataset.startswith("options_")
            source = "ib" if ib else "theta"
            names = {"license_id", "approval", "starts", "expires", "dev", "holdout", "rights"}
            if ib:
                names.add("references_only")
            check(
                type(entry) is dict
                and set(entry) == names
                and (not ib or entry["references_only"] is True)
                and entry["license_id"] == cfg[source + "_license"]
                and token(entry["approval"])
                and type(entry["starts"]) is int
                and 0 < entry["starts"] <= now
                and fresh(entry["expires"], now)
                and all(
                    isinstance(dest := entry[k], str) and re.fullmatch("[a-f0-9]{64}", dest)
                    for k in ("dev", "holdout")
                )
                and entry["dev"] != entry["holdout"],
                INVALID,
            )
            rights = entry["rights"]
            check(
                type(rights) is list
                and all(type(r) is str for r in rights)
                and len(rights) == len(set(rights))
                and RIGHTS <= set(rights) <= RIGHTS.union({"hosted", "display"}),
                INVALID,
            )
    return policy.encode(values)


def apply(config, args):
    fields(args, "purpose", "operation", "value")
    key, operation, raw = args["purpose"], args["operation"], args["value"]
    check(type(key) is str and key in FILES and type(raw) is str, INVALID)
    target = config.directory / FILES[key]
    if operation == "revoke":
        check(not raw, INVALID)
        if os.path.lexists(target):
            read(target)
            target.unlink()
            sync(target.parent)
        return
    check(operation == "import" and 0 < len(raw.encode()) <= 49152, INVALID)
    try:
        content = validate(config, policy.current(config), key, raw, time.time_ns())
    except (ValueError, TypeError, KeyError, AttributeError, OverflowError, RecursionError):
        raise Refused(INVALID) from None
    write(target, content)


def status(config, cfg):
    result = {}
    for key, name in FILES.items():
        path = config.directory / name
        if not os.path.lexists(path):
            result[key] = "missing"
            continue
        try:
            validate(config, cfg, key, read(path).decode(), time.time_ns())
            result[key] = "stored"
        except (
            OSError,
            ValueError,
            TypeError,
            KeyError,
            AttributeError,
            OverflowError,
            RecursionError,
        ):
            result[key] = "invalid"
    # Machine evidence is never uploaded from a browser. File presence is
    # not evidence of scope, integrity, permission or freshness.
    for key, name in FEEDS.items():
        path = config.directory / name
        result[key] = "present" if path.is_file() and not path.is_symlink() else "missing"
    return result
