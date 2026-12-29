"""Private paired directory sync. No browser-controlled URLs, paths or symbol inputs."""

from hashlib import sha256
from importlib import import_module
import json
from pathlib import Path
import re
import subprocess
import sys
import time

if __name__ == "__main__":
    sys.path.insert(0, str(Path(__file__).resolve().parent))
from host_config import Config, Refused, check, decode, exclusive, private_dir, read, write
from production_policy import current, encode

LIMIT = 64 * 1024 * 1024


def permission(config, cfg):
    raw = read(config.directory / "universe-policy.json")
    grant = decode(raw)
    check(
        grant["schema"] == "listing-grant.v1"
        and grant["license"] == cfg["databento_license"]
        and cfg["databento"]
        and cfg["eq_official"]
        and grant["official_pair"] is True
        and grant["definitions"] is True
        and grant["extend_scope"] is True
        and grant["evidence"]
        and grant["expires_ns"] > time.time_ns(),
        "market_grant",
    )
    return grant, sha256(raw).hexdigest()


def published(root, cfg):
    config = Config(root)
    grant, stamp = permission(config, cfg)
    directory = root / "data/universe"
    head = decode(read(directory / "head.json"))
    check(
        head["binding"] == stamp
        and re.fullmatch("[0-9a-f]{64}", head["generation"])
        and head["license"] == grant["license"],
        "market_grant",
    )
    target = directory / "listings" / head["generation"] / "definitions.csv"
    body = read(target, LIMIT)
    check(sha256(body).hexdigest() == head["sha256"], "market_range")
    return target, body.decode(), head


def _candidate(release, config, public):
    try:
        result = subprocess.run(
            [release / "bin/web", "listing-candidate", config.directory / "web-listing.env"],
            input=encode(public),
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
            env=dict(PATH="/usr/bin:/bin", LANG="C.UTF-8"),
            timeout=60,
            check=True,
        )
        check(len(result.stdout) <= 4096, "candidate_size")
        return decode(result.stdout)
    except (OSError, subprocess.SubprocessError):
        raise Refused("candidate_unavailable") from None


def _read_feed(config, name, license_id):
    doc = decode(read(config.directory / name, LIMIT))
    check(
        doc["license"] == license_id
        and doc["expires_ns"] > time.time_ns()
        and doc["schema"] == "listing-facts.v1",
        "market_grant",
    )
    return doc


def refresh(config, release, *, fetch_file=None):
    directory = import_module("fertile_finance.data_layer.listing_directory")
    transport = import_module("fertile_finance.data_layer.research_drive_snapshot")
    immutable = import_module("fertile_finance.data_layer.verified_objects")

    cfg = current(config)
    grant, binding = permission(config, cfg)
    root = private_dir(config.root / "data/universe")

    def check_local():
        check(permission(config, current(config))[1] == binding, "changed")

    def check_cloud():
        from production_approvals import unique_target

        check_local()
        unique_target(config, current(config), grant["folder"])
        check(read(config.directory / "universe-rclone.conf") == connection, "changed")
        check(
            grant.get("cloud") is True
            and grant.get("cross_device") is True
            and grant.get("destination") == "universe"
            and grant.get("private") is True,
            "market_grant",
        )

    with exclusive(root / "owner.lock", create=True):
        feed = _read_feed(config, "universe-definitions.json", grant["license"])
        pair = directory.fetch() if fetch_file is None else directory.fetch(fetch_file)
        ledger = directory.ListingBook(root / "revisions.sqlite")
        facts = [directory.Fact(**r) for r in feed["events"]]
        reviewed = 0
        pending = 0
        known = {f.symbol for f in facts if f.action != "delist"}
        for challenge in feed.get("exceptions", []):
            symbol = challenge["symbol"]
            if symbol in known or symbol not in pair.securities:
                continue

            # Independent, restricted official feed. A model URL is never fetched.
            def confirm(public):
                feed = _read_feed(config, "universe-notices.json", grant["license"])
                item = feed["notices"][public["symbol"]]
                return item["url"], directory.Fact(**item["fact"])

            if grant.get("candidate_search") is not True:
                pending += 1
                continue
            try:
                fact = ledger.review(
                    pair,
                    symbol,
                    challenge["reason"],
                    challenge["version"],
                    candidate=lambda public: _candidate(release, config, public),
                    verify=confirm,
                    now=time.time_ns(),
                )
            except (OSError, ValueError, TypeError, KeyError):
                fact = None
            if fact:
                reviewed += 1
                facts.append(fact)
            else:
                pending += 1
        check_local()
        delta = ledger.commit(pair, facts)
        known, failures = delta["known"], delta["failures"]
        if type(known) is not int or not isinstance(failures, (list, dict)):
            raise Refused("market_range")
        rows, index = ledger.export(known)
        check(rows.count(b"\n") > 1, "market_range")
        objects = {"definitions.csv": rows, "identities.json": index, "changes.json": encode(delta)}
        metadata = dict(
            kind="official-listings.v1",
            day=pair.day,
            known=delta["known"],
            source=pair.version,
            authorization=grant["evidence"],
        )
        store = transport.LocalDirectoryTransport(root)
        receipt = immutable.publish(store, "listings", objects, metadata, check_local)
        check(
            immutable.read_verified(store, receipt, check_local) == (metadata, objects),
            "market_range",
        )
        head = dict(
            binding=binding,
            license=grant["license"],
            generation=receipt["manifest_sha256"],
            sha256=sha256(rows).hexdigest(),
            day=pair.day,
            known=delta["known"],
            pending=pending,
            verified=reviewed,
            unresolved=delta["unresolved"],
            conflicts=len(failures),
            missing=delta["missing"],
            cloud="not_authorized",
        )
        check_local()
        write(root / "head.json", encode(head))
        if grant.get("cloud") is True:
            connection = read(config.directory / "universe-rclone.conf")
            check_cloud()
            # Dedicated private folder only. Never reuse the setup or strategy remote.
            from host_drive import folder_id, profile

            target = grant["folder"]
            plain = profile(connection.decode(), "setup")
            check(folder_id(plain) == f"root_folder_id = {target}".encode(), "drive_folder")
            from tempfile import TemporaryDirectory

            with TemporaryDirectory(dir=config.directory) as tmp:
                path = Path(tmp) / "universe.conf"
                write(path, plain.replace(b"[setup]", b"[universe]", 1))
                remote = transport.RcloneScopedDriveTransport(
                    "universe", target, rclone_config=path
                )
                proof = immutable.publish(remote, "listings", objects, metadata, check_cloud)
                check(
                    immutable.read_verified(remote, proof, check_cloud) == (metadata, objects),
                    "market_range",
                )
            write(root / "cloud.json", encode(proof))
            head["cloud"] = "verified"
            write(root / "head.json", encode(head))
        return head


if __name__ == "__main__":
    release = Path(__file__).resolve().parents[2]
    sys.path.insert(0, str(release / "finance/python"))
    try:
        refresh(Config(Path(sys.argv[1])), release)
    except Exception:
        raise SystemExit("official_directory_pending") from None
