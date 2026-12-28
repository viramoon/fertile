"""Publish exactly one approved set. A retry may fill holes but cannot replace bytes."""

from datetime import UTC, datetime, timedelta
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile

sys.path.insert(0, str(Path(__file__).resolve().parent))
import candidate_flow as flow
import candidate_publish as publish
from release_control import REPOSITORY, archive_name
from release_identity import digest, require

BUNDLE = "SHA256SUMS.sigstore.json"


def existing_bundle(item, folder, tag):
    require(0 < item["size"] < 1_000_000 and type(item["id"]) is int, "invalid signature asset")
    with tempfile.TemporaryDirectory() as tmp:
        bundle = Path(tmp) / BUNDLE
        with bundle.open("xb") as output:
            subprocess.run(
                [
                    "gh",
                    "api",
                    "-H",
                    "Accept: application/octet-stream",
                    f"repos/{REPOSITORY}/releases/assets/{item['id']}",
                ],
                stdout=output,
                check=True,
                timeout=60,
            )
        require("sha256:" + digest(bundle) == item["digest"], "corrupt signature asset")
        subprocess.run(
            [
                Path(os.environ["RUNNER_TEMP"]) / "cosign",
                "verify-blob",
                "--bundle",
                bundle,
                "--certificate-identity",
                f"https://github.com/{REPOSITORY}/.github/workflows/release.yml@refs/tags/{tag}",
                "--certificate-oidc-issuer",
                "https://token.actions.githubusercontent.com",
                folder / "SHA256SUMS",
            ],
            check=True,
            timeout=120,
        )
    return item["digest"]


def missing(items, expected):
    actual = {item["name"]: item["digest"] for item in items}
    require(
        len(actual) == len(items)
        and all(
            item["state"] == "uploaded"
            and item["name"] in expected
            and item["digest"] == expected[item["name"]]
            for item in items
        ),
        "duplicate, unexpected, incomplete or conflicting Release assets",
    )
    return sorted(expected.keys() - actual.keys())


def validate(release, properties):
    require(
        all(release[key] == value for key, value in properties.items())
        and type(release["id"]) is int
        and release["id"] > 0,
        "conflicting release",
    )


def promote(folder, record, comment):
    tag = record["publish"]
    files = {
        "SHA256SUMS",
        BUNDLE,
        archive_name(tag),
        "nautilus-source.tar.zst",
        "manifest.json",
        "RELEASE-NOTES.md",
        "install.sh",
    }
    require({path.name for path in folder.iterdir()} == files, "unexpected signed assets")
    expected = {file: "sha256:" + digest(folder / file) for file in files}
    require(expected["SHA256SUMS"] == "sha256:" + record["sha256sums"], "different approval")
    checked = datetime.fromisoformat(
        json.loads((folder / "manifest.json").read_bytes())["review"]["security"]["checked_at"]
    )

    def fresh():
        require(timedelta(0) <= datetime.now(UTC) - checked < timedelta(days=7), "stale audit")
        require(publish.recheck(comment) == record, "different decision")

    fresh()
    properties = {
        "tag_name": tag,
        "name": f"Fertile {tag}",
        "prerelease": False,
        "body": (folder / "RELEASE-NOTES.md").read_text().rstrip()
        + "\n\n<!-- "
        + publish.message(record, comment).replace("\n", " ")
        + " -->",
    }
    matches = []
    page = 1
    while True:
        batch = flow.api(f"releases?per_page=100&page={page}")
        matches.extend(item for item in batch if item["tag_name"] == tag)
        if len(batch) < 100:
            break
        page += 1
    require(len(matches) <= 1, "multiple release drafts for one tag")
    release = (
        matches[0]
        if matches
        else flow.api(
            "releases",
            properties
            | {
                "draft": True,
                "target_commitish": record["commit"],
            },
        )
    )
    validate(release, properties)
    endpoint = f"releases/{release['id']}"
    assets = endpoint + "/assets?per_page=100"
    items = flow.api(assets)
    for item in items:
        # Keyless signatures are not deterministic, verify any previously uploaded bundle.
        if item["name"] == BUNDLE and item["digest"] != expected[BUNDLE]:
            expected[BUNDLE] = existing_bundle(item, folder, tag)
    upload = missing(items, expected)
    require(release["draft"] or not upload, "published release is incomplete")
    if upload:
        subprocess.run(
            [
                "gh",
                "release",
                "upload",
                tag,
                *[folder / path for path in upload],
                "--repo",
                REPOSITORY,
            ],
            check=True,
            timeout=1300,
        )
    require(not missing(flow.api(assets), expected), "missing release assets")
    validate(flow.api(endpoint), properties | {"draft": release["draft"]})
    fresh()
    if release["draft"]:
        validate(
            flow.api(endpoint, {"draft": False}, method="PATCH"), properties | {"draft": False}
        )
    require(not missing(flow.api(assets), expected), "published assets changed")
    print(f"Verified https://github.com/{REPOSITORY}/releases/tag/{tag}")


if __name__ == "__main__":
    comment_id = os.environ["APPROVAL_COMMENT"]
    promote(Path(sys.argv[1]), publish.recheck(comment_id), comment_id)
