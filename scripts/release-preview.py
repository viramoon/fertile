"""Preview or generate release notes using committed pins and GitHub's closing issues."""

import json
import re
import subprocess
import sys
import tempfile
from pathlib import Path


def run(*args):
    return subprocess.check_output(args, text=True).strip()


def gitlink(ref, component):
    row = run("git", "ls-tree", ref, "--", component)
    if not row:
        return None
    mode, kind, sha, name = row.split()
    if (mode, kind, name) != ("160000", "commit", component):
        raise ValueError(f"{ref}:{component} is not the expected gitlink")
    return sha


# Keep the GraphQL request well below the node limit. Only connections which
# have another page take part in the next round. Each has its own cursor.
BATCH_SIZE = 40
REQUEST_TIMEOUT = 45


def github(query, variables):
    result = subprocess.run(
        ["gh", "api", "graphql", "--input", "-"],
        input=json.dumps({"query": query, "variables": variables}),
        text=True,
        stdout=subprocess.PIPE,
        check=True,
        timeout=REQUEST_TIMEOUT,
    )
    reply = json.loads(result.stdout)
    if (
        not isinstance(reply, dict)
        or reply.get("errors")
        or not isinstance(reply.get("data"), dict)
    ):
        raise ValueError("GitHub returned an incomplete GraphQL response")
    repository = reply["data"].get("repository")
    if not isinstance(repository, dict):
        raise ValueError(f"missing GitHub repository: viramoon/{variables['repo']}")
    return repository


def fetch_pages(component, cursors, commits):
    """Ask for one page per alias, keeping IDs and opaque cursors out of the query."""
    entity = "Commit" if commits else "PullRequest"
    if commits:
        id_type, identity = "GitObjectID!", "oid"
        edge = "associatedPullRequests"
        fields = "number url state baseRefName baseRepository{nameWithOwner}"
    else:
        id_type, identity = "Int!", "number"
        edge, fields = "closingIssuesReferences", "url"

    variables = {"repo": component}
    parameters = ["$repo:String!"]
    selections = []
    for index, (key, after) in enumerate(cursors.items()):
        parameters.extend([f"$id{index}:{id_type}", f"$after{index}:String"])
        variables[f"id{index}"] = key
        variables[f"after{index}"] = after
        target = f"object(oid:$id{index})" if commits else f"pullRequest(number:$id{index})"
        selections.append(
            f"item{index}:{target}{{... on {entity}{{{identity} "
            f"{edge}(first:100,after:$after{index}){{"
            f"nodes{{{fields}}} pageInfo{{hasNextPage endCursor}}"
            "}}}"
        )
    query = (
        "query("
        + ",".join(parameters)
        + '){repository(owner:"viramoon",name:$repo){'
        + " ".join(selections)
        + "}}"
    )
    return github(query, variables), identity, edge


def parse_page(component, repository, index, key, identity, edge):
    item = repository.get(f"item{index}")
    if (
        not isinstance(item, dict)
        or type(item.get(identity)) is not type(key)
        or item[identity] != key
    ):
        raise ValueError(f"{component}: missing or mismatched {identity} {key}")
    page = item.get(edge)
    if not isinstance(page, dict) or not isinstance(page.get("pageInfo"), dict):
        raise ValueError(f"{component}: missing {edge} for {key}")
    info, nodes = page["pageInfo"], page.get("nodes")
    if (
        not isinstance(nodes, list)
        or not all(isinstance(node, dict) for node in nodes)
        or type(info.get("hasNextPage")) is not bool
    ):
        raise ValueError(f"{component}: incomplete {edge} page for {key}")
    return nodes, info


def connections(component, keys, *, commits):
    """Read each requested commit's PRs or each PR's closing issues in full."""
    rows = {key: [] for key in keys}
    unique = list(rows)
    for offset in range(0, len(unique), BATCH_SIZE):
        batch = unique[offset : offset + BATCH_SIZE]
        cursors = dict.fromkeys(batch)
        seen = {key: set() for key in batch}
        while cursors:
            repository, identity, edge = fetch_pages(component, cursors, commits)
            remaining = {}
            for index, key in enumerate(cursors):
                nodes, info = parse_page(component, repository, index, key, identity, edge)
                rows[key].extend(nodes)
                if info["hasNextPage"]:
                    cursor = info.get("endCursor")
                    if (
                        not nodes
                        or not isinstance(cursor, str)
                        or not cursor
                        or cursor in seen[key]
                    ):
                        raise ValueError(f"{component}: invalid {edge} cursor for {key}")
                    seen[key].add(cursor)
                    remaining[key] = cursor
            cursors = remaining
    return rows


def associated_pulls(component, commits):
    found = {}
    expected = f"viramoon/{component}"
    for pulls in connections(component, commits, commits=True).values():
        for pr in pulls:
            base = pr.get("baseRepository")
            if (
                not isinstance(base, dict)
                or not isinstance(base.get("nameWithOwner"), str)
                or not base.get("nameWithOwner")
                or not isinstance(pr.get("baseRefName"), str)
                or not pr.get("baseRefName")
            ):
                raise ValueError(f"{component}: missing PR base")
            if pr["baseRefName"] != "main" or base["nameWithOwner"] != expected:
                continue
            number = pr.get("number")
            if (
                type(number) is not int
                or number <= 0
                or pr.get("state") not in ("MERGED", "CLOSED", "OPEN")
                or pr.get("url") != f"https://github.com/{expected}/pull/{number}"
            ):
                raise ValueError(f"{component}: invalid associated PR")
            if number in found and found[number] != pr:
                raise ValueError(f"{component}: inconsistent metadata for PR {number}")
            found[number] = pr
    return [found[number] for number in sorted(found)]


def closing_issues(component, numbers):
    groups = connections(component, numbers, commits=False)
    issues = {}
    for number, nodes in groups.items():
        urls = {}
        for node in nodes:
            url = node.get("url")
            if not isinstance(url, str) or not re.fullmatch(
                r"https://github[.]com/[^/\s]+/[^/\s]+/issues/[1-9][0-9]*", url
            ):
                raise ValueError(f"{component}: missing issue URL for PR {number}")
            urls[url] = None
        issues[number] = list(urls)
    return issues


VERSION = r"(?:0|[1-9][0-9]*)(?:\.(?:0|[1-9][0-9]*)){2}"
HEADER = "# 发布记录\n\n由 `scripts/release.sh --write` 生成。版本标签只在总仓创建，组件由完整提交号锁定。\n\n"
COMPONENTS = ("finance", "web", "frontend")


def checked_version():
    version = run("git", "show", "HEAD:VERSION")
    if (
        not re.fullmatch(VERSION, version)
        or version == "0.0.0"
        or Path("VERSION").read_bytes() != f"{version}\n".encode()
    ):
        raise ValueError("expected one committed release version in VERSION")
    return version


def verify_entry(notes, version, ref):
    if not notes.startswith(f"{HEADER}## v{version}\n"):
        raise ValueError("missing release entry for VERSION")
    entry = notes[len(HEADER) :].split("\n## ", 1)[0]
    pins = {name: gitlink(ref, name) for name in COMPONENTS}
    if not all(pins.values()):
        raise ValueError("release entry has missing gitlinks")
    expected = [f"### {name} · `{sha}`" for name, sha in pins.items()]
    if re.findall(r"^### .*", entry, re.M) != expected:
        raise ValueError("release entry does not match committed gitlinks")


def check_record():
    """Check release PRs offline without giving the job cross-repository API credentials."""
    verify_entry(Path("RELEASES.md").read_text(encoding="utf-8"), checked_version(), "HEAD")


def confirm_preparation(commit, version):
    """Only accept a verified main merge. A missing local tag alone proves nothing."""
    repo = github(
        """
        query($repo: String!, $tag: String!, $oid: GitObjectID!) {
          repository(owner: "viramoon", name: $repo) {
            nameWithOwner
            tag: ref(qualifiedName: $tag) { name }
            object(oid: $oid) {
              ... on Commit {
                associatedPullRequests(first: 100) {
                  nodes { state baseRefName baseRepository { nameWithOwner } mergeCommit { oid } }
                }
              }
            }
          }
        }
        """,
        {"repo": "fertile", "tag": f"refs/tags/v{version}", "oid": commit},
    )
    if repo.get("nameWithOwner") != "viramoon/fertile" or repo.get("tag", {}) is not None:
        raise ValueError("fetch previous release tags before replacing RELEASES.md")
    try:
        prs = repo["object"]["associatedPullRequests"]["nodes"]
    except (KeyError, TypeError):
        raise ValueError("missing GitHub preparation evidence") from None
    if not isinstance(prs, list) or not any(
        isinstance(pr, dict)
        and pr.get("state") == "MERGED"
        and pr.get("baseRefName") == "main"
        and pr.get("baseRepository") == {"nameWithOwner": "viramoon/fertile"}
        and pr.get("mergeCommit") == {"oid": commit}
        for pr in prs
    ):
        raise ValueError("missing GitHub preparation merge into main")


def previous_notes(baseline, version):
    if baseline is None:
        return ""
    ref = f"refs/tags/{baseline}"
    previous = run("git", "show", f"{ref}:RELEASES.md")
    if not previous.startswith(f"{HEADER}## {baseline}\n"):
        raise ValueError("previous tag does not contain its generated release notes")

    # An earlier preparation may have been merged without ever being tagged.
    # Keep comparing the component range against the real tag. Preserve each
    # intervening record only when it prepended exactly one matching entry.
    commits = run(
        "git",
        "log",
        "--first-parent",
        "--reverse",
        "--format=%H",
        f"{ref}..HEAD",
        "--",
        "RELEASES.md",
    )
    last = tuple(map(int, baseline[1:].split(".")))
    limit = tuple(map(int, version.split(".")))
    for commit in commits.splitlines():
        prepared = run("git", "show", f"{commit}:VERSION")
        if prepared == version:
            continue
        if not re.fullmatch(VERSION, prepared):
            raise ValueError("invalid prepared version")
        number = tuple(map(int, prepared.split(".")))
        record = run("git", "show", f"{commit}:RELEASES.md")
        verify_entry(record, prepared, commit)
        _, separator, earlier = record.removeprefix(HEADER).partition("\n## ")
        if not last < number < limit or not separator or HEADER + "## " + earlier != previous:
            raise ValueError("prepared release history must preserve all previous entries")
        confirm_preparation(commit, prepared)
        previous, last = record, number
    return previous.removeprefix(HEADER) + "\n"


def render(*, record=False):
    if run("git", "rev-parse", "--is-shallow-repository") != "false":
        raise ValueError("fetch the full fertile history and release tags before preview")
    version = run("git", "show", "HEAD:VERSION")
    if not re.fullmatch(VERSION, version):
        raise ValueError("invalid committed VERSION")
    tags = run("git", "tag", "--merged", "HEAD", "--sort=-version:refname").splitlines()
    tag = f"v{version}"
    releases = [name for name in tags if re.fullmatch("v" + VERSION, name)]
    if record and tag not in releases and run("git", "tag", "--list", tag):
        raise ValueError("version tag belongs to a different history")
    if record and tag in releases:
        if run("git", "rev-parse", f"refs/tags/{tag}^{{commit}}") != run(
            "git", "rev-parse", "HEAD"
        ):
            raise ValueError("VERSION already belongs to another commit")
        # Checking out the finished release must reproduce the pre-merge document.
        releases.remove(tag)
    baseline = next(iter(releases), None)
    if record:
        if version == "0.0.0" or (
            baseline
            and tuple(map(int, version.split("."))) <= tuple(map(int, baseline[1:].split(".")))
        ):
            raise ValueError("release VERSION must advance beyond the previous tag")
        # A pre-merge commit hash would become stale after a squash merge.
        lines = [
            f"## {tag}",
            "",
            f"[总仓源码](https://github.com/viramoon/fertile/tree/{tag}) · "
            "[构建](deploy/build.md) · [兼容性与回退](docs/release.md)",
        ]
    else:
        lines = [
            f"## fertile {version}（预览）",
            "",
            f"总仓库提交 `{run('git', 'rev-parse', 'HEAD')}`",
        ]
    lines.extend([f"比较基线 {baseline or '首次版本，包含所锁定组件的完整历史'}", ""])
    for component in COMPONENTS:
        target = gitlink("HEAD", component)
        if not target:
            raise ValueError(f"missing gitlink: {component}")
        if (
            not Path(component, ".git").exists()
            or run("git", "-C", component, "rev-parse", "--is-shallow-repository") != "false"
        ):
            raise ValueError(f"fetch the full {component} history before preview")
        previous = gitlink(baseline, component) if baseline else None
        if previous:
            subprocess.run(
                ["git", "-C", component, "merge-base", "--is-ancestor", previous, target],
                check=True,
            )
        commits = run(
            "git", "-C", component, "rev-list", f"{previous}..{target}" if previous else target
        ).splitlines()
        lines.append(f"### {component} · `{target}`")
        lines.append("")
        pulls = associated_pulls(component, commits)
        if record:
            pulls = [pr for pr in pulls if pr["state"] == "MERGED"]
            if commits and not pulls:
                raise ValueError(f"{component}: no merged PR found for the release range")
        references = closing_issues(component, [pr["number"] for pr in pulls])
        for pr in pulls:
            issues = references[pr["number"]]
            state = pr["state"].lower()
            lines.append(
                f"- {pr['url']} ({state}) · "
                + (", ".join(issues) if issues else "无关联关闭 issue")
            )
        if not pulls:
            lines.append(
                "与上一版相同。"
                if record
                else f"- {len(commits)} 个新增提交，GitHub 未返回关联 PR。"
            )
        lines.append("")
    entry = "\n".join(lines)
    if not record:
        return entry
    history = previous_notes(baseline, version)
    return HEADER + entry + ("\n" + history if history else "")


def preview():
    print(render())


def release_notes(*, write):
    path = Path("RELEASES.md")
    head = run("git", "rev-parse", "HEAD")
    version = checked_version()
    if path.is_symlink() or not path.is_file():
        raise ValueError("expected a regular RELEASES.md")
    original = path.read_bytes()
    generated = render(record=True).encode()
    if (
        run("git", "rev-parse", "HEAD") != head
        or checked_version() != version
        or path.read_bytes() != original
    ):
        raise ValueError("release inputs changed while fetching GitHub metadata")
    if original == generated:
        return
    if not write:
        raise ValueError("RELEASES.md differs from the committed version, pins or PR history")
    subprocess.run(["git", "diff", "--quiet", "HEAD", "--", "VERSION", "RELEASES.md"], check=True)
    if run("git", "tag", "--list", f"v{version}"):
        raise ValueError("refusing to rewrite notes for an existing release tag")
    if not set(re.findall(rb"^## v[0-9.]+$", original, re.M)).issubset(
        re.findall(rb"^## v[0-9.]+$", generated, re.M)
    ):
        raise ValueError("fetch previous release tags before replacing RELEASES.md")
    with tempfile.NamedTemporaryFile(dir=path.parent, delete_on_close=False) as output:
        output.write(generated)
        output.close()
        temporary = Path(output.name)
        temporary.chmod(path.stat().st_mode & 0o777)
        temporary.replace(path)


if __name__ == "__main__":
    try:
        if sys.argv[1:] in ([], ["--dry-run"]):
            preview()
        elif sys.argv[1:] == ["--check-record"]:
            check_record()
        elif sys.argv[1:] in (["--write"], ["--check"]):
            release_notes(write=sys.argv[1] == "--write")
        else:
            raise ValueError("expected --dry-run, --write, --check or --check-record")
    except (ValueError, OSError, subprocess.SubprocessError) as exc:
        sys.exit(str(exc))
