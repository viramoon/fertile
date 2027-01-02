"""Single-folder, read-only root import. Binding, preview and pointer share one database."""

from contextlib import closing
from hashlib import md5, sha256
from importlib import import_module
import json
import os
from pathlib import Path
import re
import sqlite3
import stat
import sys
import time
from typing import TypedDict

if __name__ == "__main__":
    sys.path.insert(0, str(Path(__file__).resolve().parent))
from host_config import Config, Refused, check, decode, exclusive, private_dir, read, write
from host_drive import Drive, folder_id
from production_policy import INTENT_FILES as FILES

LEGACY_DATA_DIRS = frozenset({"macro", "fundamentals"})
ROOT = re.compile(r"[A-Z0-9][A-Z0-9.-]{0,15}")
LIMIT = 32768
DIGEST = re.compile("[0-9a-f]{64}")
INVALID = (OSError, ValueError, TypeError, KeyError, AttributeError, sqlite3.Error)


def encode(data):
    return json.dumps(data, separators=(",", ":"), sort_keys=True, allow_nan=False).encode()


def digest(data):
    return sha256(encode(data)).hexdigest()


def release_policy(release):
    base = release / "finance/python/fertile_finance"
    resource = base / "core/market_policy.json"
    if not resource.is_file() or not (base / "runtime/reference_owner.py").is_file():
        return None
    raw = resource.read_bytes()
    data = decode(raw)
    check(data["version"] == "market-policy.v1", "ib_version")
    return data, sha256(raw).hexdigest()


class ObjectVersion(TypedDict):
    id: str
    size: int
    checksum: str
    revision: list


class Manifest(TypedDict):
    folder: str
    files: dict[str, ObjectVersion]


EQUITY_FILE = "equity-symbols.csv"
SOURCE_LABELS = {
    "equities": "config/equity-symbols.csv",
    "futures": "config/futures-roots.csv",
    "indexes": "config/index-roots.csv",
    "focus": "config/option-focus-underlyings.csv",
}


def _validate_manifest_files(rows: list, directory: str) -> Manifest:
    result: dict[str, ObjectVersion] = {}
    for key, name in FILES.items():
        matches = [v for v in rows if isinstance(v, dict) and v.get("Name") == name]
        check(len(matches) == 1, "intent_duplicate" if matches else "intent_missing")
        item = matches[0]
        mime = str(item.get("MimeType", "")).split(";", 1)[0].strip()
        check(
            item.get("Path") == name
            and item.get("IsDir") is False
            and mime == "text/csv"
            and type(item.get("Size")) is int
            and 0 < item["Size"] <= LIMIT
            and re.fullmatch(r"[a-zA-Z0-9_-]{8,200}", item.get("ID", "")),
            "intent_type",
        )
        checksum = item.get("Hashes", {}).get("md5", "").lower()
        check(re.fullmatch(r"[0-9a-f]{32}", checksum) and item.get("ModTime"), "intent_revision")
        revision = item.get("Version") or (item.get("Metadata") or {}).get("version")
        result[key] = ObjectVersion(
            id=item["ID"],
            size=item["Size"],
            checksum=checksum,
            revision=[revision, item["ModTime"], checksum],
        )
    check(len(set(v["id"] for v in result.values())) == len(FILES), "intent_duplicate")
    return Manifest(folder=directory, files=result)


def _resolve_listing_full(drive) -> tuple[str, str, str | None, Manifest, list, bool]:
    """Resolve fertile/ standard root (setup:config/) or legacy single config/ folder (#316 compatible)."""
    root_id = folder_id(read(drive.path)).decode().split(" = ")[1]
    raw = drive.run(
        "lsjson", "setup:", "--max-depth", "1", "--hash", "--metadata", "--drive-skip-shortcuts"
    )
    check(len(raw) <= 1024 * 1024, "intent_size")
    rows = json.loads(raw)
    check(type(rows) is list, "intent_missing")
    config_entries = [v for v in rows if isinstance(v, dict) and v.get("Name") == "config"]
    root_csvs = [v for v in rows if isinstance(v, dict) and v.get("Name") in FILES.values()]
    data_dirs = [
        v
        for v in rows
        if isinstance(v, dict) and v.get("IsDir") is True and v.get("Name") == "data"
    ]
    legacy_data_dirs = [
        v
        for v in rows
        if isinstance(v, dict) and v.get("IsDir") is True and v.get("Name") in LEGACY_DATA_DIRS
    ]
    if config_entries:
        check(not root_csvs and len(config_entries) == 1, "intent_duplicate")
        cfg_dir = config_entries[0]
        cfg_id = cfg_dir.get("ID", "")
        check(
            cfg_dir.get("Path") == "config"
            and cfg_dir.get("IsDir") is True
            and isinstance(cfg_id, str)
            and re.fullmatch(r"[a-zA-Z0-9_-]{8,200}", cfg_id),
            "intent_type",
        )
        sub_raw = drive.run(
            "lsjson",
            "setup:config",
            "--max-depth",
            "1",
            "--hash",
            "--metadata",
            "--drive-skip-shortcuts",
        )
        check(len(sub_raw) <= 1024 * 1024, "intent_size")
        sub_rows = json.loads(sub_raw)
        check(type(sub_rows) is list, "intent_missing")
        return (
            "setup:config/",
            "standard",
            None,
            _validate_manifest_files(sub_rows, cfg_id),
            sub_rows,
            bool(data_dirs),
        )
    if root_csvs:
        check(not data_dirs and not legacy_data_dirs, "setup_root_ambiguous")
        return (
            "setup:",
            "legacy_config",
            "setup_root_config_only",
            _validate_manifest_files(rows, root_id),
            rows,
            False,
        )
    if legacy_data_dirs and not data_dirs:
        raise Refused("setup_root_data_only")
    raise Refused("intent_missing")


def _resolve_listing(drive) -> tuple[str, str, str | None, Manifest]:
    prefix, layout, notice, manifest, _, _ = _resolve_listing_full(drive)
    return prefix, layout, notice, manifest


def listing(drive) -> Manifest:
    return _resolve_listing(drive)[3]


def _quarantine_reason(name: str, key: str, policy: dict) -> str:
    if key == "futures":
        if name in policy.get("futures", {}):
            return "已退出常驻策略（depth=0）"
        return "不在受支持的期货品种策略内"
    if key == "indexes":
        if name in policy.get("legacy_indexes", {}):
            return "市场宽度分量已退出 IBKR 常驻订阅"
        return "不在受支持的参考指数清单内"
    if name in policy.get("futures", {}):
        return "期货根代码请放入 futures-roots.csv"
    if name in policy.get("aliases", {}):
        return "期权衍生系列别名请填写对应底层根代码"
    if name in policy.get("legacy_indexes", {}):
        return "市场宽度分量不作为期权底层"
    return "不符合受支持的期权底层规则"


def _parse_equity_candidates(
    raw: bytes, policy: dict
) -> tuple[list[str], list[str], list[dict[str, str]]]:
    """Parse remote equity-symbols.csv (single-column symbol/root) or definitions.csv."""
    from production_references import cash_candidate

    text = raw.decode("utf-8", errors="strict").replace("\r\n", "\n").strip()
    if not text:
        return [], [], []
    lines = [line.strip() for line in text.split("\n") if line.strip()]
    if not lines:
        return [], [], []
    header = lines[0].lower()
    good: list[str] = []
    bad: list[str] = []
    bad_details: list[dict[str, str]] = []
    seen: set[str] = set()
    is_defs = header.startswith("symbol,venue,asset,")
    for line in lines[1:] if header in ("symbol", "root") or is_defs else lines:
        cols = [c.strip() for c in line.split(",")]
        sym = cols[0].upper()
        if is_defs and len(cols) >= 5 and cols[4]:
            # Skip already-delisted rows from definitions.csv active candidate list.
            continue
        if not sym or sym in seen:
            continue
        seen.add(sym)
        if sym in policy.get("futures", {}):
            bad.append(sym)
            bad_details.append({"symbol": sym, "reason": "期货根代码请放入 futures-roots.csv"})
        elif sym in policy.get("indexes", {}) or sym in policy.get("legacy_indexes", {}):
            bad.append(sym)
            bad_details.append({"symbol": sym, "reason": "指数根代码请放入 index-roots.csv"})
        elif not ROOT.fullmatch(sym) or not cash_candidate(sym):
            bad.append(sym)
            bad_details.append({"symbol": sym, "reason": "不符合美股/ETF 股票代码规范"})
        else:
            good.append(sym)
    return good, bad, bad_details


def parse(raw, key, policy):
    check(len(raw) <= LIMIT and b"\r" not in raw.replace(b"\r\n", b""), "intent_format")
    rows = raw.decode("utf-8").replace("\r\n", "\n").removesuffix("\n").split("\n")
    check(2 <= len(rows) <= 513 and rows[0] == "root", "intent_empty")
    # Corrupt fields and duplicate rows invalidate the transfer. A well-formed
    # but unsupported family is local to that entry.
    entries = rows[1:]
    check(
        all(
            ROOT.fullmatch(x)
            and not x.endswith(("-", "."))
            and not re.search(r"[-.]{2}", x)
            and not x.isdigit()
            and not re.fullmatch(r"D?U[0-9]+", x)
            and not re.search("-[0-9]{6,8}$", x)
            for x in entries
        ),
        "intent_format",
    )
    check(len(set(entries)) == len(entries), "intent_duplicate")

    def supported(name):
        if key == "futures":
            return policy["futures"].get(name, {}).get("depth", 0) > 0
        if key == "indexes":
            return name in policy["indexes"]
        return (
            name[0].isalpha()
            and name not in policy["futures"]
            and name not in policy["legacy_indexes"]
            and name not in policy["aliases"]
        )

    accepted = [name for name in entries if supported(name)]
    rejected = [name for name in entries if not supported(name)]
    check(accepted, "intent_category")
    return accepted, rejected


def focus(policy, roots):
    result = list(
        dict.fromkeys(
            series for name in roots for series in policy["focus_series"].get(name, [name])
        )
    )
    check(0 < len(result) <= 500, "intent_size")
    return result


class Intent:
    def __init__(self, config, release, drive=None):
        self.config = config
        self.release = release
        self.drive = drive or Drive(config)
        self.ledger = private_dir(config.root / "data/market-radar")
        self.path = self.ledger / "intent-v1.sqlite"
        self.lock = self.ledger / "intent.lock"
        self._opened = False
        self._load()

    def _load(self, *, create=False):
        # Older readers treat the file itself as a migration marker. A
        # status request must not create it. Look again on each read since
        # the sync worker and the holder run in different processes.
        try:
            info = self.path.lstat()
        except FileNotFoundError:
            check(not self._opened, "intent_digest")
            if not create:
                return False
            try:
                self.path.touch(mode=0o600, exist_ok=False)
            except FileExistsError:
                pass
            info = self.path.lstat()
        check(
            stat.S_ISREG(info.st_mode)
            and info.st_uid == os.getuid()
            and info.st_nlink == 1
            and info.st_mode & 0o077 == 0,
            "unsafe",
        )
        if self._opened:
            return True
        with closing(self.connect()) as db:
            db.executescript("""
                CREATE TABLE IF NOT EXISTS generations(id TEXT PRIMARY KEY,body BLOB,created INTEGER);
                CREATE TABLE IF NOT EXISTS state(id INTEGER PRIMARY KEY CHECK(id=1),
                   active TEXT,prior TEXT,preview TEXT,approved TEXT,mode TEXT,
                   reason TEXT,checked INTEGER,applied INTEGER,binding TEXT);
                INSERT OR IGNORE INTO state VALUES(1,NULL,NULL,NULL,NULL,'shadow','intent_pending',0,0,NULL);
                CREATE TABLE IF NOT EXISTS changes(sequence INTEGER PRIMARY KEY,version TEXT,kind TEXT,at INTEGER);
                CREATE TABLE IF NOT EXISTS layout(id INTEGER PRIMARY KEY CHECK(id=1),kind TEXT,notice TEXT);
                INSERT OR IGNORE INTO layout VALUES(1,NULL,NULL);
            """)
        self._opened = True
        return True

    def connect(self):
        db = sqlite3.connect(
            self.path.as_uri() + "?mode=rw", uri=True, timeout=1, isolation_level="IMMEDIATE"
        )
        db.row_factory = sqlite3.Row
        return db

    @staticmethod
    def state(db):
        return dict(db.execute("SELECT * FROM state WHERE id=1").fetchone())

    @staticmethod
    def layout(db) -> tuple[str | None, str | None]:
        row = db.execute("SELECT kind,notice FROM layout WHERE id=1").fetchone()
        return (row[0], row[1]) if row else (None, None)

    @staticmethod
    def fetch(db, version):
        if not version:
            return None
        row = db.execute("SELECT body FROM generations WHERE id=?", (version,)).fetchone()
        check(row and sha256(row[0]).hexdigest() == version, "intent_digest")
        return decode(row[0])

    def _stage_with_layout(self):
        value = release_policy(self.release)
        if value is None:
            raise Refused("ib_version")
        policy, policy_id = value
        prefix, layout_kind, notice, first, cfg_rows, has_data_dir = _resolve_listing_full(
            self.drive
        )
        rows, bad, bad_reasons, checksums = {}, {}, {}, {}
        for key, name in FILES.items():
            # The only permitted remote object names are constants. Re-list
            # before commit to detect a rename, duplicate or concurrent edit.
            raw = self.drive.run(
                "cat",
                prefix + name,
                "--count",
                str(LIMIT + 1),
                "--drive-skip-shortcuts",
                "--drive-skip-gdocs",
            )
            info = first["files"][key]
            check(
                len(raw) == info["size"]
                and md5(raw, usedforsecurity=False).hexdigest() == info["checksum"],
                "intent_changed",
            )
            rows[key], bad[key] = parse(raw, key, policy)
            bad_reasons[key] = [
                {"symbol": sym, "reason": _quarantine_reason(sym, key, policy)} for sym in bad[key]
            ]
            checksums[key] = sha256(raw).hexdigest()
        eq_candidates: list[str] | None = None
        eq_bad: list[str] = []
        eq_bad_details: list[dict[str, str]] = []
        eq_source = ""
        eq_entry = next(
            (
                v
                for v in cfg_rows
                if isinstance(v, dict) and v.get("Name") == EQUITY_FILE and v.get("IsDir") is False
            ),
            None,
        )
        if eq_entry is not None:
            raw_eq = self.drive.run(
                "cat",
                prefix + EQUITY_FILE,
                "--count",
                str(LIMIT + 1),
                "--drive-skip-shortcuts",
                "--drive-skip-gdocs",
            )
            eq_candidates, eq_bad, eq_bad_details = _parse_equity_candidates(raw_eq, policy)
            eq_source = SOURCE_LABELS["equities"] if layout_kind == "standard" else EQUITY_FILE
        elif layout_kind == "standard" and has_data_dir:
            try:
                raw_defs = self.drive.run(
                    "cat",
                    "setup:data/universe/definitions.csv",
                    "--count",
                    str(4 * 1024 * 1024),
                    "--drive-skip-shortcuts",
                    "--drive-skip-gdocs",
                )
                if raw_defs:
                    eq_candidates, eq_bad, eq_bad_details = _parse_equity_candidates(
                        raw_defs, policy
                    )
                    eq_source = "data/universe/definitions.csv"
            except Exception:
                eq_candidates = None
        second_prefix, second_kind, second_notice, second, _, _ = _resolve_listing_full(self.drive)
        check(
            (second_prefix, second_kind, second_notice, second)
            == (prefix, layout_kind, notice, first),
            "intent_changed",
        )
        check(len(rows["futures"]) + len(rows["indexes"]) <= 128, "intent_size")
        staged: dict = dict(
            metadata=first,
            roots=rows,
            quarantine=bad,
            quarantine_details=bad_reasons,
            sha256=checksums,
            policy=policy_id,
            focus=focus(policy, rows["focus"]),
        )
        if eq_candidates is not None:
            staged["equities_has_remote"] = True
            staged["equities"] = eq_candidates
            staged["equities_source"] = eq_source
            staged["equities_quarantine"] = eq_bad
            staged["equities_quarantine_details"] = eq_bad_details
        return staged, (layout_kind, notice)

    def stage(self):
        return self._stage_with_layout()[0]

    def synchronize(self):
        with exclusive(self.lock, create=True):
            self._load(create=True)
            # Never hold a DB transaction over the network. The holder can
            # stop, roll back or approve even while a remote read is blocked.
            with closing(self.connect()) as db:
                expected = self.state(db)
            for attempt in range(2):
                try:
                    staged, layout_info = self._stage_with_layout()
                    return self.commit(staged, expected, layout_info=layout_info)
                except (OSError, ValueError, KeyError, TypeError, AttributeError) as error:
                    code = str(error) if isinstance(error, Refused) else "intent_format"
                    if code == "intent_changed" and attempt == 0:
                        continue
                    with closing(self.connect()) as db, db:
                        db.execute("BEGIN IMMEDIATE")
                        current = self.state(db)
                        if current != expected:
                            return current["reason"]
                        db.execute(
                            "UPDATE state SET reason=?,checked=?,approved=NULL,preview=NULL WHERE id=1",
                            (code, time.time_ns()),
                        )
                        if code == "setup_root_data_only":
                            db.execute(
                                "UPDATE layout SET kind='legacy_data',notice='setup_root_data_only' WHERE id=1"
                            )
                        elif code == "setup_root_ambiguous":
                            db.execute(
                                "UPDATE layout SET kind='ambiguous',notice='setup_root_ambiguous' WHERE id=1"
                            )
                        elif code != "drive":
                            db.execute("UPDATE layout SET kind=NULL,notice=NULL WHERE id=1")
                    return code
        return "intent_changed"

    def commit(self, staged, expected, *, layout_info: tuple[str, str | None] = ("standard", None)):
        now = time.time_ns()
        version = digest(staged)
        meta = staged["metadata"]
        binding = digest([meta["folder"], {k: v["id"] for k, v in meta["files"].items()}])
        with closing(self.connect()) as db, db:
            db.execute("BEGIN IMMEDIATE")
            old = self.state(db)
            if old != expected:
                # The new command wins. In particular a confirmed preview
                # needs its own read started after the confirmation.
                return old["reason"]
            check(old["binding"] in (None, binding), "intent_binding")
            db.execute(
                "INSERT OR IGNORE INTO generations VALUES(?,?,?)", (version, encode(staged), now)
            )
            current = self.fetch(db, old["active"])
            removed = bool(
                current and any(set(current["roots"][k]) - set(staged["roots"][k]) for k in FILES)
            )
            reason = "intent_removed" if removed else "intent_preview"
            approved = old["approved"] == version
            automatic = (
                old["mode"] == "active"
                and not removed
                and current
                and current["policy"] == staged["policy"]
            )
            db.execute(
                "UPDATE state SET preview=?,checked=?,approved=NULL WHERE id=1", (version, now)
            )
            if approved or automatic:
                reason = "intent_quarantine" if any(staged["quarantine"].values()) else "ok"
                if version != old["active"] or old["mode"] != "active":
                    db.execute(
                        """UPDATE state SET binding=?,applied=?,mode='active',
                        prior=CASE WHEN active=? THEN prior ELSE active END,active=? WHERE id=1""",
                        (binding, now, version, version),
                    )
                    db.execute(
                        "INSERT INTO changes(version,kind,at) VALUES(?,?,?)",
                        (version, "apply" if approved else "sync", now),
                    )
            elif old["mode"] in ("paused", "disabled"):
                reason = "intent_" + old["mode"]
            db.execute("UPDATE state SET reason=? WHERE id=1", (reason,))
            db.execute(
                "UPDATE layout SET kind=?,notice=? WHERE id=1",
                (layout_info[0], layout_info[1]),
            )
            return reason

    def command(self, operation, version):
        check(
            operation in ("preview", "cancel_preview", "activate", "rollback", "disable"),
            "intent_action",
        )
        check(self._load(create=operation == "preview"), "intent_changed")
        with closing(self.connect()) as db, db:
            db.execute("BEGIN IMMEDIATE")
            old = self.state(db)
            now = time.time_ns()
            if operation == "preview":
                db.execute("UPDATE state SET checked=0,reason='intent_pending',approved=NULL")
                return
            if operation == "cancel_preview":
                next_reason = (
                    "ok"
                    if old["mode"] == "active"
                    else (
                        "intent_" + old["mode"]
                        if old["mode"] in ("paused", "disabled")
                        else "intent_pending"
                    )
                )
                db.execute(
                    "UPDATE state SET preview=NULL,approved=NULL,reason=? WHERE id=1",
                    (next_reason,),
                )
                return
            check(isinstance(version, str) and DIGEST.fullmatch(version), "intent_changed")
            if operation == "activate":
                check(
                    old["preview"] == version and old["checked"] > now - 600 * 10**9,
                    "intent_changed",
                )
                db.execute(
                    "UPDATE state SET approved=?,checked=0,reason='intent_pending'", (version,)
                )
                return
            check(old["active"] == version, "intent_changed")
            if old["mode"] == "disabled":
                check(operation == "disable", "intent_disabled")
                if old["approved"] is None and old["preview"] is None:
                    return
            if operation == "rollback":
                prior = self.fetch(db, old["prior"])
                current = release_policy(self.release)
                check(prior and current and prior["policy"] == current[1], "intent_rollback")
                db.execute(
                    """UPDATE state SET active=prior,prior=active,applied=?,approved=NULL,
                             mode='paused',reason='intent_paused',preview=NULL""",
                    (now,),
                )
            else:
                db.execute(
                    """UPDATE state SET approved=NULL,preview=NULL,
                             mode='disabled',reason='intent_disabled'"""
                )
            db.execute(
                "INSERT INTO changes(version,kind,at) VALUES(?,?,?)", (version, operation, now)
            )

    def status(self):
        if not self._load():
            return dict(
                mode="shadow",
                reason="intent_pending",
                active=None,
                preview=None,
                checked=0,
                applied=0,
                can_rollback=False,
                roots={},
            )
        with closing(self.connect()) as db:
            db.execute("BEGIN")
            state = self.state(db)
            layout_kind, notice = self.layout(db)
            current = self.fetch(db, state["active"])
            preview = self.fetch(db, state["preview"])
        result: dict = {
            k: state[k] for k in ("mode", "reason", "active", "preview", "checked", "applied")
        }
        result["can_rollback"] = state["mode"] != "disabled" and bool(state["prior"])
        result["roots"] = current["roots"] if current else {}
        if notice:
            result["root_notice"] = notice
        if current:
            result["active_focus"] = current.get("focus", [])
            if not notice and current.get("root_notice"):
                result["root_notice"] = current["root_notice"]
        if preview:
            now = time.time_ns()
            checked_ns = int(state["checked"] or 0)
            expired = bool(checked_ns and (now - checked_ns) >= 600 * 10**9)
            result["quarantine"] = preview["quarantine"]
            result["focus"] = preview["focus"]
            result["preview_roots"] = preview["roots"]
            result["preview_expired"] = expired
            result["preview_expires_at"] = checked_ns + 600 * 10**9 if checked_ns else 0
            result["is_first_apply"] = current is None
            if preview.get("root_notice"):
                result["root_notice"] = preview["root_notice"]
            result["diff"] = {}
            groups = {}
            any_diff = False
            local_equities: list[str] = []
            cat_db = self.config.root / "data/universe/catalog-v1.sqlite"
            if cat_db.is_file():
                try:
                    from production_catalog import UnifiedEquityCatalog

                    local_equities = list(
                        UnifiedEquityCatalog(self.config.root).summary()["active_symbols"]
                    )
                except Exception:
                    local_equities = []
            has_remote_eq = bool(preview.get("equities_has_remote"))
            cand_equities = list(preview.get("equities", [])) if has_remote_eq else local_equities
            old_eq_set = set(local_equities)
            new_eq_set = set(cand_equities)
            eq_added = sorted(new_eq_set - old_eq_set)
            eq_removed = sorted(old_eq_set - new_eq_set)
            eq_unchanged = [sym for sym in cand_equities if sym in old_eq_set]
            eq_quarantined = list(preview.get("equities_quarantine_details") or [])
            if has_remote_eq and (eq_added or eq_removed):
                any_diff = True
            if has_remote_eq:
                result["diff"]["equities"] = {"add": eq_added, "remove": eq_removed}
            groups["equities"] = {
                "source_file": preview.get("equities_source") or "data/universe/catalog-v1.sqlite",
                "remote_staged": has_remote_eq,
                "current_count": len(local_equities),
                "current": local_equities,
                "candidate_count": len(cand_equities),
                "candidate": cand_equities,
                "added": eq_added,
                "removed": eq_removed,
                "unchanged": eq_unchanged,
                "quarantined": eq_quarantined,
            }
            for k in FILES:
                old_list = list(result["roots"].get(k, []))
                new_list = list(preview["roots"][k])
                old_set = set(old_list)
                new_set = set(new_list)
                added = sorted(new_set - old_set)
                removed = sorted(old_set - new_set)
                unchanged_items = [sym for sym in new_list if sym in old_set]
                if added or removed:
                    any_diff = True
                result["diff"][k] = {"add": added, "remove": removed}
                q_details = (preview.get("quarantine_details") or {}).get(k) or [
                    {"symbol": sym, "reason": "不在受支持策略范围内"}
                    for sym in preview["quarantine"].get(k, [])
                ]
                groups[k] = {
                    "source_file": SOURCE_LABELS[k]
                    if (layout_kind or "standard") == "standard"
                    else FILES[k],
                    "current_count": len(old_list),
                    "current": old_list,
                    "candidate_count": len(new_list),
                    "candidate": new_list,
                    "added": added,
                    "removed": removed,
                    "unchanged": unchanged_items,
                    "quarantined": q_details,
                }
            result["preview_groups"] = groups
            result["unchanged"] = bool(
                current
                and state["mode"] == "active"
                and not any_diff
                and state["preview"] == state["active"]
            )
            result["requires_confirmation"] = bool(
                not expired
                and (
                    current is None
                    or any(result["diff"][k]["remove"] for k in FILES)
                    or (has_remote_eq and bool(eq_removed))
                    or state["mode"] in ("paused", "disabled")
                    or (current is not None and current["policy"] != preview["policy"])
                )
            )
        return result

    def effective(self):
        if not self._load():
            return None
        with closing(self.connect()) as db:
            state = self.state(db)
            current = self.fetch(db, state["active"])
        if not current:
            return None
        policy = release_policy(self.release)
        check(policy and policy[1] == current["policy"], "ib_version")
        return {**current, "generation": state["active"], "disabled": state["mode"] == "disabled"}


def fresh_lines(plan, snapshot, now):
    """The owner heartbeat might still be valid after the feed disconnected."""
    if not plan["counts"]["realtime"]:
        return True
    if not snapshot:
        return False
    observed, session, payload = snapshot
    if session != plan["session"] or not 0 <= now - observed <= 15 * 10**9:
        return False
    lines = {line["identity"]: line for line in plan["lines"]}
    confirmed = set()
    for row in json.loads(payload):
        line = lines.get(row["identity"])
        if (
            line
            and row["session"] == session
            and row["state"] == "realtime"
            and row["version"] == line["version"]
            and row["con_id"] == str(line["con_id"])
            and line["requested_ns"] <= row["at"] <= observed
            and now - row["at"] <= 30 * 10**9
            and now < line["ends_ns"]
        ):
            confirmed.add(row["identity"])
    futures = sum(bool(lines[uid]["month"]) for uid in confirmed)
    return (
        futures >= plan["counts"]["realtime_futures"]
        and len(confirmed) - futures >= plan["counts"]["realtime_indexes"]
        and len(confirmed) >= plan["counts"]["realtime"]
    )


def report(path):
    if path.is_symlink() or not path.is_file():
        return None
    with closing(sqlite3.connect(path.as_uri() + "?mode=ro", uri=True, timeout=0.2)) as db:
        db.execute("BEGIN")
        row = db.execute(
            """SELECT generation, market_outbox.body, owner_report.body FROM market_head
               JOIN market_outbox USING(generation) JOIN owner_report USING(generation)"""
        ).fetchone()
        snapshot = db.execute(
            "SELECT observed_ns,session,body FROM ib_line_snapshot WHERE id=1"
        ).fetchone()
    if not row:
        return None
    stamp, raw, summary = row
    check(sha256(raw).hexdigest() == stamp, "intent_digest")
    plan, value = decode(raw), decode(summary)
    check(
        plan["schema"] == "reference-owner.v1"
        and value["generation"] == plan["intent"]
        and all(value[k] == plan[k] for k in ("counts", "policy", "asof", "expires")),
        "intent_digest",
    )
    now = time.time_ns()
    value["stale"] = not (
        value["asof"] <= now < value["expires"] and fresh_lines(plan, snapshot, now)
    )
    return value


def current_report(owner, cfg):
    """Never carry live counts through a stop, policy change or generation switch."""
    if (
        not owner.intent
        or not owner.managed_references
        or not cfg["ib"]
        or not cfg["references_only"]
        or owner.source_states.get("ib") != "running"
    ):
        return None
    active = owner.intent.effective()
    if not active or active["disabled"]:
        return None
    value = report(owner.ledger / "contracts.sqlite")
    if (
        value
        and not value["stale"]
        and value["generation"] == active["generation"]
        and value["policy"] == active["policy"]
    ):
        return value
    return None


def schedule(owner, cfg, connection, private):
    """Run downloads off the control thread. Market plan changes never restart the radar."""
    instance = owner.intent
    status = instance.status()
    if owner.app.drive.path.exists() and (
        status["mode"] == "active"
        or (not status["checked"] and status["reason"] == "intent_pending")
        or "market-intent" in owner.jobs
        and owner.jobs["market-intent"].process is not None
    ):
        task = owner.jobs.get("market-intent")
        if not status["checked"] and task and task.process is None:
            task.next = 0
        owner.job(
            "market-intent",
            [
                owner.env["FINANCE_PYTHON"],
                "-I",
                "-B",
                owner.scripts / "production_intent.py",
                owner.root,
            ],
            300,
        )
    current = instance.effective()
    if cfg["theta"] != "off" and current:
        target = private / "options.json"
        if target.exists():
            options = decode(read(target))
            priority = [] if current["disabled"] else current["focus"]
            ohlc_on = options.get("ohlc", "all") != "off"
            new = {
                **options,
                "focus": priority,
                "intraday_ohlc": priority if ohlc_on else [],
                "contract_catalog": str(owner.ledger / "contracts.sqlite"),
            }
            if new != options:
                write(target, encode(new))
                owner.stop("options")
        if (owner.root / "secrets/option-definitions.json").is_file() and not current["disabled"]:
            owner.job(
                "option-terms",
                [
                    owner.env["FINANCE_PYTHON"],
                    "-I",
                    "-B",
                    owner.scripts / "production_intent.py",
                    owner.root,
                    "terms",
                ],
                120,
            )
    if not current:
        return None
    check(not cfg["ib"] or cfg["references_only"], "ib_migrate")
    if connection and connection.allowed_account and cfg["ib"] and cfg["references_only"]:
        from production_policy import effective_ib_classes

        indi_on, futures_on = effective_ib_classes(cfg)
        indi_live = bool(indi_on and cfg.get("ib_indi_live", True))
        indi_hist = bool(indi_on and cfg.get("ib_indi_history", False))
        fut_live = bool(futures_on and cfg.get("ib_futures_live", True))
        fut_hist = bool(futures_on and cfg.get("ib_futures_history", False))
        roots = current["roots"]
        live_roots = (roots["futures"] if fut_live else []) + (
            roots["indexes"] if indi_live else []
        )
        history_roots = (roots["futures"] if fut_hist else []) + (
            roots["indexes"] if indi_hist else []
        )
        selected_roots = (roots["futures"] if (fut_live or fut_hist) else []) + (
            roots["indexes"] if (indi_live or indi_hist) else []
        )
        classes_cfg = {
            "index": {
                "enabled": indi_on,
                "live": indi_live,
                "history": indi_hist,
                "history_start": cfg.get("ib_indi_history_start") or None,
                "history_end": cfg.get("ib_indi_history_end") or None,
                "roots": list(roots["indexes"]) if (indi_live or indi_hist) else [],
            },
            "futures": {
                "enabled": futures_on,
                "live": fut_live,
                "history": fut_hist,
                "history_start": cfg.get("ib_futures_history_start") or None,
                "history_end": cfg.get("ib_futures_history_end") or None,
                "roots": list(roots["futures"]) if (fut_live or fut_hist) else [],
            },
        }
        payload = encode(
            dict(
                schema="market-intent.v1",
                policy=current["policy"],
                generation=current["generation"],
                disabled=current["disabled"] or not selected_roots,
                roots=selected_roots,
                live_roots=live_roots,
                history_roots=history_roots,
                classes=classes_cfg,
                license=cfg["ib_license"],
                account=digest([connection.mode, connection.allowed_account]),
                api="tws",
                lines=cfg["ib_lines"],
                reserve=cfg["ib_reserve"],
            )
        )
        intent = private / "intent.json"
        if not intent.exists() or read(intent) != payload:
            write(intent, payload)
            if task := owner.jobs.get("reference-owner"):
                task.next = 0
        # This program only consumes scoped evidence. The existing Rust owner
        # remains the only process with the read-only IB session.
        owner.job(
            "reference-owner",
            [
                owner.env["FINANCE_PYTHON"],
                "-I",
                "-B",
                owner.scripts / "production_intent.py",
                owner.root,
                "owner",
            ],
            10,
        )
    return current


def terms(config, base):
    sys.path.insert(0, str(base / "finance/python"))
    ContractCatalog = import_module("fertile_finance.data_layer.contract_catalog").ContractCatalog
    import_definitions = import_module("fertile_finance.data_layer.option_terms").import_definitions

    grant = decode(read(config.directory / "production/options.json"))
    feed = decode(read(config.directory / "option-definitions.json", 64 * 1024**2))
    now = time.time_ns()
    check(
        all(grant.get(k) is True for k in ("record_local", "derive_non_display", "display_live"))
        and feed["schema"] == "option-definitions.v1"
        and feed["license"] == grant["license"]
        and feed["record_local"] is True
        and feed["derive_non_display"] is True
        and feed["available_ns"] <= now < feed["expires_ns"]
        and 0 < len(feed["records"]) <= 100000,
        "license",
    )
    catalog = ContractCatalog(config.root / "data/market-radar/contracts.sqlite")
    return import_definitions(catalog, feed["records"], grant=grant["license"], cutoff=now)


if __name__ == "__main__":
    base = Path(__file__).resolve().parents[2]
    c = Config(Path(sys.argv[1]))
    if len(sys.argv) == 3 and sys.argv[2] == "terms":
        terms(c, base)
    elif len(sys.argv) == 3 and sys.argv[2] == "owner":
        sys.path.insert(0, str(base / "finance/python"))
        main = import_module("fertile_finance.runtime.reference_owner").main

        sys.argv = [
            sys.argv[0],
            "--catalog",
            str(c.root / "data/market-radar/contracts.sqlite"),
            "--intent",
            str(c.directory / "production/intent.json"),
            "--evidence",
            str(c.directory / "reference-evidence.json"),
        ]
        main()
    else:
        Intent(c, base).synchronize()
