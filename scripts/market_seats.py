"""Prepare an offline radar candidate. Never write the active file or start a service."""

import argparse
from contextlib import contextmanager
from datetime import date
import hashlib
import json
import os
from pathlib import Path
import re
import secrets
import stat
import sys

import yaml
from yaml.nodes import MappingNode, ScalarNode, SequenceNode
from yaml.tokens import AliasToken, AnchorToken, DirectiveToken, TagToken


BASE = "market-radar.yaml"
CANDIDATE = "market-radar.candidate.yaml"
LIMIT = 1 << 20
RADAR_LIMIT = 65536  # The Paper feed reads at most 64 KiB for index receipts.
POOLS = ("core", "locked", "premarket", "expiring", "flow")
FIELDS = {*POOLS, "lines", "reserve", "hold_minutes", "replacement_margin"}


class Rejected(ValueError):
    """Only fixed reason codes, never include private fields or parser detail."""


def require(ok, reason):
    if not ok:
        raise Rejected(reason)


@contextmanager
def directory(path: Path):
    require(path.is_absolute() and ".." not in path.parts, "private_path")
    flags = os.O_DIRECTORY | os.O_RDONLY | os.O_NOFOLLOW
    fd = os.open("/", flags)
    try:
        for part in path.parts[1:]:
            new = os.open(part, flags, dir_fd=fd)
            os.close(fd)
            fd = new
        info = os.fstat(fd)
        require(
            info.st_uid == os.getuid() and stat.S_IMODE(info.st_mode) == 0o700, "private_directory"
        )
        yield fd
    finally:
        os.close(fd)


def read_private(folder, name):
    flags = os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK
    with os.fdopen(os.open(name, flags, dir_fd=folder), "rb") as stream:
        before = os.fstat(stream.fileno())
        require(
            stat.S_ISREG(before.st_mode)
            and before.st_uid == os.getuid()
            and stat.S_IMODE(before.st_mode) == 0o600
            and before.st_nlink == 1
            and 0 < before.st_size <= LIMIT,
            "private_file",
        )
        content = stream.read(LIMIT + 1)
        after = os.fstat(stream.fileno())
        require(
            len(content) == before.st_size
            and after.st_ctime_ns == before.st_ctime_ns
            and after.st_mtime_ns == before.st_mtime_ns,
            "source_changed",
        )
        return content


def unique(pairs):
    result = {}
    for key, value in pairs:
        require(key not in result, "duplicate_key")
        result[key] = value
    return result


def valid_root(symbol):
    return (
        isinstance(symbol, str)
        and re.fullmatch(r"[A-Z][A-Z0-9.-]{0,23}", symbol)
        and ".." not in symbol
        and not re.fullmatch(r"D?U[0-9]+", symbol)
    )


def policy(content, digest, lines, reserve):
    require(hashlib.sha256(content).hexdigest() == digest, "snapshot_digest")
    data = json.loads(content.decode("utf-8"), object_pairs_hook=unique)
    require(
        isinstance(data, dict)
        and set(data) == {"apiVersion", "kind", "as_of", "budget", "core"}
        and data["apiVersion"] == "fertile.finance/market-seats/v1"
        and data["kind"] == "MarketSeats"
        and isinstance(data["as_of"], str)
        and date.fromisoformat(data["as_of"]).isoformat() == data["as_of"],
        "snapshot_format",
    )
    budget = data["budget"]
    require(
        isinstance(budget, dict)
        and set(budget) in (FIELDS, FIELDS | {"scanner"})
        and all(type(value) is int and 0 <= value <= 2000 for value in budget.values())
        and 0 < reserve <= budget["reserve"] < budget["lines"] <= lines <= 2000
        and budget["hold_minutes"] <= 390
        and budget["replacement_margin"] <= 100
        and sum(budget[key] for key in POOLS) + budget.get("scanner", 0) + budget["reserve"]
        == budget["lines"],
        "line_budget",
    )
    core = data["core"]
    require(
        isinstance(core, list)
        and 0 < len(core) == budget["core"]
        and all(valid_root(symbol) for symbol in core)
        and len(set(core)) == len(core),
        "core_list",
    )
    return data


def mapping(node):
    require(isinstance(node, MappingNode), "radar_mapping")
    return unique((key.value, value) for key, value in node.value)


def shape(node):
    """Compare YAML scalars without coercing codes, dates or license text."""
    if isinstance(node, ScalarNode):
        return (node.style, node.value)
    if isinstance(node, SequenceNode):
        return [shape(item) for item in node.value]
    require(isinstance(node, MappingNode), "radar_mapping")
    for key, _ in node.value:
        require(isinstance(key, ScalarNode) and key.value != "<<", "radar_key")
    return unique((key.value, shape(value)) for key, value in node.value)


def decode(text):
    for token in yaml.scan(text, Loader=yaml.BaseLoader):
        require(
            not isinstance(token, (AliasToken, AnchorToken, DirectiveToken, TagToken)), "radar_yaml"
        )
    root = yaml.compose(text, Loader=yaml.BaseLoader)
    require(isinstance(root, MappingNode), "radar_mapping")
    tree = shape(root)
    if not isinstance(tree, dict):
        raise Rejected("radar_mapping")
    fields = mapping(root)
    require(
        "ib" in fields
        and set(fields)
        <= {"core", "budget", "locked", "watch", "sessions", "local", "theta", "ib"},
        "radar_fields",
    )
    return root, fields, {k: v for k, v in tree.items() if k not in ("core", "budget")}


def scanner_capacity(ib, budget):
    broker = mapping(ib)
    require("access" in broker and "client_id" in broker, "local_ib_required")
    scan = broker.get("scanner")
    if scan is None or (
        isinstance(scan, ScalarNode)
        and not scan.style
        and scan.value in ("null", "Null", "NULL", "~", "")
    ):
        require("scanner" not in budget, "scanner_disabled")
        return 0
    require(isinstance(scan, MappingNode), "scanner_format")
    if "scanner" in budget:
        return budget["scanner"]
    # Match finance-api Config::capacity. Never finance an implicit scanner
    # quota out of position protection, fixed seats or another client.
    slots = min(20, budget["lines"] - budget["reserve"])
    pre = min(15, slots, budget["premarket"])
    require(budget["flow"] >= slots - pre, "scanner_capacity")
    return slots


def prepare(original, snapshot):
    # Strip a leading BOM before inserting a new top-level key. The original
    # bytes are still used for the unchanged-file check at publication.
    text = original.decode("utf-8-sig")
    root, fields, preserved = decode(text)
    scanner = scanner_capacity(fields["ib"], snapshot["budget"])
    # Replace only the two managed YAML values. Re-encoding the other keys
    # through a YAML 1.1 loader can change symbol names and authorization.
    changes = []
    missing = []
    for name, kind in (("budget", MappingNode), ("core", SequenceNode)):
        value = json.dumps(snapshot[name], separators=(",", ":"))
        if name not in fields:
            missing.append(name + ": " + value)
            continue
        old = fields[name]
        require(isinstance(old, kind), "radar_fields")
        start, stop = old.start_mark, old.end_mark.index
        if not old.flow_style:
            # A block sequence may align its dashes with the parent key.
            # Its replacement is a flow value and must be indented instead.
            if isinstance(old, SequenceNode) and start.column == root.start_mark.column:
                value = "  " + value
            # A block's end mark can include comments introducing the next
            # local field. Stop at its last value, retaining line breaks.
            require(old.value, "radar_fields")
            last = old.value[-1] if isinstance(old, SequenceNode) else old.value[-1][1]
            stop = last.end_mark.index
            while stop > start.index and text[stop - 1].isspace():
                stop -= 1
        changes.append((start.index, stop, value))
    if missing:
        if root.flow_style:
            pos = root.start_mark.index + 1
            insertion = ", ".join(missing) + ", "
        else:
            # Appending a line break can change a final | or > scalar.
            # Insert after the optional document marker and before comments
            # attached to the first key. Directives are rejected by decode.
            pos = root.start_mark.index - root.start_mark.column
            for line in reversed(text[:pos].splitlines(keepends=True)):
                if line.startswith("---"):
                    break
                pos -= len(line)
            indent = " " * root.start_mark.column
            insertion = "".join(indent + item + "\n" for item in missing)
        changes.append((pos, pos, insertion))
    for start, end, replacement in sorted(changes, reverse=True):
        text = text[:start] + replacement + text[end:]
    _, output, check = decode(text)
    require(check == preserved, "radar_changed")
    for name in ("core", "budget"):
        node = output[name]
        require(
            json.loads(text[node.start_mark.index : node.end_mark.index]) == snapshot[name],
            "radar_changed",
        )
    result = text.encode("utf-8")
    require(len(result) <= RADAR_LIMIT, "candidate_size")
    return result, scanner


def stage(folder, original, content):
    temporary = ".seats-" + secrets.token_hex(16)
    fd = os.open(temporary, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600, dir_fd=folder)
    try:
        with os.fdopen(fd, "wb") as stream:
            os.fchmod(stream.fileno(), 0o600)
            stream.write(content)
            stream.flush()
            os.fsync(stream.fileno())
        require(read_private(folder, BASE) == original, "base_changed")
        os.link(temporary, CANDIDATE, src_dir_fd=folder, dst_dir_fd=folder, follow_symlinks=False)
    finally:
        os.unlink(temporary, dir_fd=folder)
    os.fsync(folder)


def main():
    parser = argparse.ArgumentParser(description=__doc__, allow_abbrev=False)
    parser.add_argument(
        "--secrets", type=Path, required=True, help="absolute private configuration directory"
    )
    parser.add_argument(
        "--snapshot", type=Path, required=True, help="absolute path to a private JSON copy"
    )
    parser.add_argument("--sha256", required=True, help="independently approved snapshot digest")
    parser.add_argument("--lines", type=int, required=True, help="confirmed account line limit")
    parser.add_argument(
        "--reserve", type=int, required=True, help="minimum held back for other consumers"
    )
    args = parser.parse_args()
    try:
        with directory(args.snapshot.parent) as source:
            raw = read_private(source, args.snapshot.name)
        snapshot = policy(raw, args.sha256, args.lines, args.reserve)
        with directory(args.secrets) as folder:
            base = read_private(folder, BASE)
            content, scanner = prepare(base, snapshot)
            stage(folder, base, content)
    except Rejected as error:
        print("market seats rejected:", error, file=sys.stderr)
        return 1
    except FileExistsError:
        print("market seats rejected: candidate_exists", file=sys.stderr)
        return 1
    except (
        ValueError,
        TypeError,
        KeyError,
        OverflowError,
        RecursionError,
        OSError,
        yaml.YAMLError,
    ):
        print("market seats rejected: invalid_input_or_io", file=sys.stderr)
        return 1
    budget = snapshot["budget"]
    print(
        json.dumps(
            dict(
                result="candidate_only",
                as_of=snapshot["as_of"],
                core=budget["core"],
                radar=budget["lines"] - budget["reserve"],
                reserve=budget["reserve"],
                scanner=scanner,
            )
        )
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
