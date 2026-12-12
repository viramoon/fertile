"""Render a read-only release preview with the closing issues recorded by GitHub."""

import json
import re
import subprocess
import sys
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


def preview():
    if run("git", "rev-parse", "--is-shallow-repository") != "false":
        raise ValueError("fetch the full fertile history and release tags before preview")
    version = run("git", "show", "HEAD:VERSION")
    if not re.fullmatch(r"\d+\.\d+\.\d+", version):
        raise ValueError("invalid committed VERSION")
    tags = run("git", "tag", "--merged", "HEAD", "--sort=-version:refname").splitlines()
    baseline = next((tag for tag in tags if re.fullmatch(r"v\d+\.\d+\.\d+", tag)), None)
    lines = [
        f"## fertile {version}（预览）",
        "",
        f"总仓库提交 `{run('git', 'rev-parse', 'HEAD')}`",
        f"比较基线 {baseline or '首次版本，包含所锁定组件的完整历史'}",
        "",
    ]
    for component in ("finance", "web", "frontend"):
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
        references = closing_issues(component, [pr["number"] for pr in pulls])
        for pr in pulls:
            issues = references[pr["number"]]
            state = pr["state"].lower()
            lines.append(
                f"- {pr['url']} ({state}) · "
                + (", ".join(issues) if issues else "无关联关闭 issue")
            )
        if not pulls:
            lines.append(f"- {len(commits)} 个新增提交，GitHub 未返回关联 PR。")
        lines.append("")
    print("\n".join(lines))


if __name__ == "__main__":
    try:
        preview()
    except (ValueError, OSError, subprocess.SubprocessError) as exc:
        sys.exit(str(exc))
