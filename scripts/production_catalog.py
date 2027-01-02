"""Unified fertile/ Drive layout discovery, equity lifecycle catalog, plaintext history migration, and strategy-derived tradable targets."""

from contextlib import closing
from datetime import date, datetime, timezone
from hashlib import sha256
import io
import json
import os
from pathlib import Path
import re
import sqlite3
import stat
import time
from typing import Any

from host_config import (
    Refused,
    check,
    decode,
    drive_write_blocked,
    exclusive,
    private_dir,
    read,
    write,
)
from host_drive import folder_id
from production_references import cash_candidate

SYMBOL_RE = re.compile(r"(?=.{1,24}\Z)[A-Z][A-Z0-9-]*(?:\.[A-Z0-9][A-Z0-9-]*)*")
VENUE_RE = re.compile(r"[A-Z][A-Z0-9]{0,15}")
VERSION_RE = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.@-]{0,159}")
DIGEST_RE = re.compile(r"[0-9a-f]{64}")
FOLDER_ID_RE = re.compile(r"[A-Za-z0-9_-]{8,200}")

STANDARD_LAYOUT = {
    "config": "config",
    "history": "data/history",
    "macro": "data/macro",
    "fundamentals": "data/fundamentals",
    "universe": "data/universe",
    "backups": "backups",
    "research": "research",
}
INTENT_CSV_FILES = ("futures-roots.csv", "index-roots.csv", "option-focus-underlyings.csv")
LEGACY_DATA_DIRS = frozenset({"macro", "fundamentals"})

EXTERNAL_SOURCE_CATEGORIES: dict[str, str] = {
    "fed": "macro",
    "bls": "macro",
    "bea": "macro",
    "fred": "macro",
    "treasury": "macro",
    "economic_calendar": "calendar",
    "calendar": "calendar",
    "earnings_archive_analyst_counts": "fundamentals",
    "earnings_archive_surprise_pct": "fundamentals",
    "earnings_github": "fundamentals",
    "earnings_nasdaq": "fundamentals",
    "earnings_nasdaq_unpaired_actuals": "fundamentals",
    "eps_archive": "fundamentals",
    "nasdaq": "fundamentals",
    "nasdaq_fields": "fundamentals",
    "sec_eps": "fundamentals",
    "sec_facts": "fundamentals",
    "sec_filings": "fundamentals",
    "sec_issuers": "fundamentals",
    "news": "news",
    "benzinga_news": "news",
    "press_releases": "news",
}


def _encode(value: Any) -> bytes:
    return json.dumps(value, separators=(",", ":"), sort_keys=True, allow_nan=False).encode("utf-8")


def _utc_iso(ts_ns: int) -> str:
    if ts_ns <= 0:
        return ""
    return datetime.fromtimestamp(ts_ns / 1_000_000_000, tz=timezone.utc).strftime(
        "%Y-%m-%dT%H:%M:%SZ"
    )


def _valid_day(value: str) -> date:
    check(isinstance(value, str), "market_range")
    try:
        parsed = date.fromisoformat(value)
    except ValueError:
        raise Refused("market_range") from None
    check(parsed.isoformat() == value, "market_range")
    return parsed


def _classify_drive_error(exc: Exception) -> str:
    msg = str(exc).lower()
    if msg in ("writer_conflict", "migration_unlock_required"):
        return msg
    if any(
        token in msg
        for token in (
            "permission_denied",
            "permission denied",
            "403",
            "401",
            "unauthorized",
            "forbidden",
            "insufficient",
            "exit status 7",
            "returncode=7",
        )
    ):
        return "permission_denied"
    if any(
        token in msg
        for token in (
            "directory not found",
            "object not found",
            "not found",
            "directory_missing",
            "exit status 3",
            "returncode=3",
        )
    ):
        return "missing"
    return "read_failed"


def _lsjson_safe(drive: Any, remote_path: str) -> tuple[str, list[dict[str, Any]]]:
    """List one Drive folder safely, classifying missing / permission_denied / read_failed."""
    try:
        raw = drive.run(
            "lsjson",
            remote_path,
            "--max-depth",
            "1",
            "--drive-skip-shortcuts",
        )
    except Exception as exc:
        return _classify_drive_error(exc), []
    try:
        rows = json.loads(raw)
    except (ValueError, TypeError):
        return "incompatible", []
    if not isinstance(rows, list):
        return "incompatible", []
    valid = [r for r in rows if isinstance(r, dict)]
    return ("present" if valid else "empty"), valid


def discover_drive_layout(
    drive: Any,
    *,
    paused_sources: tuple[str, ...] | list[str] | set[str] = (),
    import_progress: dict[str, dict[str, Any]] | None = None,
) -> dict[str, Any]:
    """Auto-discover fertile/ standard directories and external Drive sources via single rclone."""
    paused = {str(s).strip() for s in paused_sources if isinstance(s, str) and s.strip()}
    progress_map = import_progress or {}
    root_status, root_rows = _lsjson_safe(drive, "setup:")
    directories: dict[str, dict[str, Any]] = {
        key: {"path": rel, "status": "missing", "entries": 0}
        for key, rel in STANDARD_LAYOUT.items()
    }
    if root_status in ("permission_denied", "read_failed", "incompatible"):
        return {
            "schema": "drive-layout.v1",
            "layout_mode": root_status,
            "root_notice": root_status,
            "needs_root_selection": False,
            "directories": directories,
            "external_sources": [],
            "anomalies": [],
            "checked_at": _utc_iso(time.time_ns()),
        }

    root_dirs = {
        r["Name"]: r for r in root_rows if r.get("IsDir") is True and isinstance(r.get("Name"), str)
    }
    root_files = {
        r["Name"]: r
        for r in root_rows
        if r.get("IsDir") is False and isinstance(r.get("Name"), str)
    }
    has_config_dir = "config" in root_dirs
    has_data_dir = "data" in root_dirs
    has_root_csvs = any(name in root_files for name in INTENT_CSV_FILES)
    has_legacy_data = any(name in root_dirs for name in LEGACY_DATA_DIRS)

    layout_mode = "standard"
    root_notice: str | None = None
    needs_root_selection = False
    if has_config_dir or has_data_dir:
        if has_root_csvs:
            layout_mode = "ambiguous"
            root_notice = "setup_root_ambiguous"
            needs_root_selection = True
        else:
            layout_mode = "standard"
    elif has_root_csvs:
        if has_legacy_data:
            layout_mode = "ambiguous"
            root_notice = "setup_root_ambiguous"
            needs_root_selection = True
        else:
            layout_mode = "legacy_config"
            root_notice = "setup_root_config_only"
    elif has_legacy_data:
        layout_mode = "legacy_data"
        root_notice = "setup_root_data_only"
    elif not root_rows:
        layout_mode = "empty"
        root_notice = "remote_empty"
    else:
        layout_mode = "ambiguous"
        root_notice = "setup_root_ambiguous"
        needs_root_selection = True

    if layout_mode == "standard":
        for key in ("config", "backups", "research"):
            if key in root_dirs:
                st, sub = _lsjson_safe(drive, f"setup:{key}")
                fid = str(root_dirs[key].get("ID", ""))
                directories[key] = {
                    "path": key,
                    "status": st,
                    "entries": len(sub),
                    **({"folder_id": fid} if FOLDER_ID_RE.fullmatch(fid) else {}),
                }
        if "strategies" in root_dirs:
            st, sub = _lsjson_safe(drive, "setup:strategies")
            sfid = str(root_dirs["strategies"].get("ID", ""))
            directories["strategies"] = {
                "path": "strategies",
                "status": st,
                "entries": len(sub),
                **({"folder_id": sfid} if FOLDER_ID_RE.fullmatch(sfid) else {}),
            }
        if has_data_dir:
            data_st, data_rows = _lsjson_safe(drive, "setup:data")
            if data_st in ("permission_denied", "read_failed", "incompatible"):
                for key in ("history", "macro", "fundamentals", "universe"):
                    directories[key] = {
                        "path": STANDARD_LAYOUT[key],
                        "status": data_st,
                        "entries": 0,
                    }
            else:
                data_dirs = {
                    r["Name"]: r
                    for r in data_rows
                    if r.get("IsDir") is True and isinstance(r.get("Name"), str)
                }
                for key in ("history", "macro", "fundamentals", "universe"):
                    if key in data_dirs:
                        sub_st, sub_rows = _lsjson_safe(drive, f"setup:data/{key}")
                        fid = str(data_dirs[key].get("ID", ""))
                        directories[key] = {
                            "path": f"data/{key}",
                            "status": sub_st,
                            "entries": len(sub_rows),
                            **({"folder_id": fid} if FOLDER_ID_RE.fullmatch(fid) else {}),
                        }
    elif layout_mode == "legacy_config":
        directories["config"] = {
            "path": ".",
            "status": "present",
            "entries": len(root_files),
        }
    elif layout_mode == "legacy_data":
        for key in ("macro", "fundamentals"):
            if key in root_dirs:
                sub_st, sub_rows = _lsjson_safe(drive, f"setup:{key}")
                fid = str(root_dirs[key].get("ID", ""))
                directories[key] = {
                    "path": key,
                    "status": sub_st,
                    "entries": len(sub_rows),
                    **({"folder_id": fid} if FOLDER_ID_RE.fullmatch(fid) else {}),
                }

    external_sources, anomalies = discover_external_sources(
        drive,
        layout_mode=layout_mode,
        directories=directories,
        paused=paused,
        import_progress=progress_map,
    )
    return {
        "schema": "drive-layout.v1",
        "layout_mode": layout_mode,
        "root_notice": root_notice,
        "needs_root_selection": needs_root_selection,
        "directories": directories,
        "external_sources": external_sources,
        "anomalies": anomalies,
        "checked_at": _utc_iso(time.time_ns()),
    }


def discover_external_sources(
    drive: Any,
    *,
    layout_mode: str,
    directories: dict[str, dict[str, Any]],
    paused: set[str],
    import_progress: dict[str, dict[str, Any]],
) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    """Discover macro/calendar/fundamentals/news sources under authorized Drive layout."""
    discovered: list[dict[str, Any]] = []
    anomalies: list[dict[str, Any]] = []
    seen_sources: set[str] = set()
    scan_roots: list[tuple[str, str]] = []
    if layout_mode == "standard":
        scan_roots = [("fundamentals", "setup:data/fundamentals"), ("macro", "setup:data/macro")]
    elif layout_mode == "legacy_data":
        scan_roots = [("fundamentals", "setup:fundamentals"), ("macro", "setup:macro")]

    for bucket, remote_root in scan_roots:
        dir_state = directories.get(bucket, {}).get("status", "missing")
        if dir_state in ("missing", "empty"):
            continue
        if dir_state in ("permission_denied", "read_failed", "incompatible"):
            anomalies.append(
                {
                    "bucket": bucket,
                    "source": "",
                    "reason": dir_state,
                    "detail": f"{directories[bucket]['path']} 无法读取（{dir_state}）",
                }
            )
            continue
        st, entries = _lsjson_safe(drive, remote_root)
        if st in ("permission_denied", "read_failed", "incompatible"):
            anomalies.append(
                {
                    "bucket": bucket,
                    "source": "",
                    "reason": st,
                    "detail": f"{remote_root} 无法列出（{st}）",
                }
            )
            continue
        for item in sorted(entries, key=lambda r: str(r.get("Name", ""))):
            name = str(item.get("Name", ""))
            if not item.get("IsDir"):
                anomalies.append(
                    {
                        "bucket": bucket,
                        "source": name,
                        "reason": "unexpected_file",
                        "detail": f"{bucket} 根目录出现非目录项 {name}",
                    }
                )
                continue
            category = EXTERNAL_SOURCE_CATEGORIES.get(name)
            if category is None:
                anomalies.append(
                    {
                        "bucket": bucket,
                        "source": name,
                        "reason": "unknown_source",
                        "detail": f"未知外部来源目录 {name}，已隔离跳过",
                    }
                )
                continue
            if name in seen_sources:
                anomalies.append(
                    {
                        "bucket": bucket,
                        "source": name,
                        "reason": "duplicate_source",
                        "detail": f"来源 {name} 在多个目录重复出现，已跳过重复项",
                    }
                )
                continue
            seen_sources.add(name)
            src_st, pkg_rows = _lsjson_safe(drive, f"{remote_root}/{name}")
            valid_pkgs: list[str] = []
            bad_files: list[str] = []
            if src_st == "present":
                for row in pkg_rows:
                    fname = str(row.get("Name", ""))
                    if row.get("IsDir"):
                        bad_files.append(fname)
                    elif re.fullmatch(r"[0-9a-f]{64}\.zip", fname):
                        valid_pkgs.append(fname)
                    else:
                        bad_files.append(fname)
            if bad_files:
                anomalies.append(
                    {
                        "bucket": bucket,
                        "source": name,
                        "reason": "incompatible_package",
                        "detail": f"来源 {name} 包含非法文件名或格式不兼容项：{', '.join(sorted(bad_files)[:5])}",
                    }
                )
            prog = import_progress.get(name, {})
            imported_count = int(prog.get("imported_count", 0) or 0)
            last_imported_at = str(prog.get("last_imported_at", "") or "")
            is_paused = name in paused
            if is_paused:
                eff_status = "paused"
            elif src_st in ("permission_denied", "read_failed", "incompatible"):
                eff_status = src_st
            elif bad_files and not valid_pkgs:
                eff_status = "incompatible"
            elif not valid_pkgs:
                eff_status = "empty"
            else:
                eff_status = "ok"
            discovered.append(
                {
                    "source": name,
                    "category": category,
                    "bucket": bucket,
                    "directory": f"{directories[bucket]['path']}/{name}",
                    "storage": "Google Drive",
                    "status": eff_status,
                    "paused": is_paused,
                    "package_count": len(valid_pkgs),
                    "imported_count": imported_count,
                    "last_imported_at": last_imported_at,
                    "anomalies": sorted(bad_files),
                    "supports_news_text": category == "news",
                }
            )
    return discovered, anomalies


def make_security_id(symbol: str, venue: str, effective_date: str) -> str:
    return f"eq:{venue}:{symbol}:{effective_date}"


class UnifiedEquityCatalog:
    """Point-in-time Equity/ETF catalog with Drive auto-restore, incremental sync, and delist lifecycle."""

    def __init__(self, root: Path):
        self.root = root
        data_dir = root / "data"
        check(not data_dir.is_symlink(), "unsafe")
        data_dir.mkdir(exist_ok=True)
        self.directory = private_dir(root / "data/universe")
        self.path = self.directory / "catalog-v1.sqlite"
        self.lock = self.directory / "catalog.lock"
        self._init_db()

    def _connect(self) -> sqlite3.Connection:
        if not self.path.exists():
            self.path.touch(mode=0o600, exist_ok=True)
        info = self.path.lstat()
        check(
            stat.S_ISREG(info.st_mode)
            and info.st_uid == os.getuid()
            and info.st_nlink == 1
            and (info.st_mode & 0o077) == 0,
            "unsafe",
        )
        db = sqlite3.connect(
            self.path.as_uri() + "?mode=rw",
            uri=True,
            timeout=2,
            isolation_level="IMMEDIATE",
        )
        db.row_factory = sqlite3.Row
        return db

    def _init_db(self) -> None:
        with closing(self._connect()) as db, db:
            db.executescript(
                """
                CREATE TABLE IF NOT EXISTS securities (
                    security_id TEXT PRIMARY KEY,
                    symbol TEXT NOT NULL,
                    venue TEXT NOT NULL,
                    asset TEXT NOT NULL,
                    effective_date TEXT NOT NULL,
                    delist_date TEXT NOT NULL,
                    first_known_ns INTEGER NOT NULL,
                    source TEXT NOT NULL,
                    status TEXT NOT NULL,
                    sync_state TEXT NOT NULL,
                    version TEXT NOT NULL,
                    updated_ns INTEGER NOT NULL,
                    UNIQUE(symbol, venue, effective_date)
                );
                CREATE TABLE IF NOT EXISTS lifecycle_events (
                    seq INTEGER PRIMARY KEY AUTOINCREMENT,
                    security_id TEXT NOT NULL,
                    symbol TEXT NOT NULL,
                    event_type TEXT NOT NULL,
                    effective_date TEXT NOT NULL,
                    delist_date TEXT NOT NULL,
                    observed_ns INTEGER NOT NULL,
                    source TEXT NOT NULL,
                    reason TEXT NOT NULL,
                    sync_state TEXT NOT NULL
                );
                CREATE TABLE IF NOT EXISTS sync_meta (
                    id INTEGER PRIMARY KEY CHECK(id=1),
                    remote_revision TEXT NOT NULL,
                    last_sync_ns INTEGER NOT NULL,
                    last_restore_state TEXT NOT NULL,
                    last_error TEXT NOT NULL
                );
                INSERT OR IGNORE INTO sync_meta VALUES(1, '', 0, 'uninitialized', '');
                """
            )

    def _validate_listing_fields(
        self, symbol: str, venue: str, asset: str, effective_date: str, first_known_ns: int
    ) -> None:
        check(
            isinstance(symbol, str)
            and bool(SYMBOL_RE.fullmatch(symbol))
            and cash_candidate(symbol)
            and isinstance(venue, str)
            and bool(VENUE_RE.fullmatch(venue))
            and asset in ("stock", "etf")
            and isinstance(first_known_ns, int)
            and first_known_ns > 0,
            "market_range",
        )
        _valid_day(effective_date)

    def record_new_listing(
        self,
        symbol: str,
        venue: str,
        asset: str,
        effective_date: str,
        *,
        first_known_ns: int,
        source: str,
        version: str = "v1",
        security_id: str | None = None,
    ) -> dict[str, Any]:
        """Record a verified newly listed equity/ETF. Idempotent & guards ticker reuse."""
        self._validate_listing_fields(symbol, venue, asset, effective_date, first_known_ns)
        check(isinstance(source, str) and 0 < len(source) <= 64, "market_range")
        check(isinstance(version, str) and bool(VERSION_RE.fullmatch(version)), "market_range")
        sid = security_id or make_security_id(symbol, venue, effective_date)
        now = time.time_ns()
        with exclusive(self.lock, create=True), closing(self._connect()) as db, db:
            existing = db.execute(
                "SELECT * FROM securities WHERE symbol=? AND venue=? AND effective_date=?",
                (symbol, venue, effective_date),
            ).fetchone()
            if existing is not None:
                return {
                    "created": False,
                    "duplicate": True,
                    "security_id": existing["security_id"],
                    "status": existing["status"],
                    "sync_state": existing["sync_state"],
                }
            # Guard ticker reuse: never splice or overlap an active security with same ticker.
            prior_rows = db.execute(
                "SELECT * FROM securities WHERE symbol=? AND venue=? ORDER BY effective_date ASC",
                (symbol, venue),
            ).fetchall()
            for prior in prior_rows:
                if prior["status"] != "delisted" or not prior["delist_date"]:
                    raise Refused(
                        "ticker_overlap",
                        details=[
                            dict(
                                field="symbol",
                                label=symbol,
                                reason="同代码仍在生效中，未确认退市前不得新建复用条目。",
                            )
                        ],
                    )
                if effective_date <= prior["delist_date"]:
                    raise Refused(
                        "ticker_overlap",
                        details=[
                            dict(
                                field="symbol",
                                label=symbol,
                                reason="新上市生效日早于或等于旧代码最后有效日，禁止串接历史。",
                            )
                        ],
                    )
            db.execute(
                """INSERT INTO securities(
                    security_id, symbol, venue, asset, effective_date, delist_date,
                    first_known_ns, source, status, sync_state, version, updated_ns
                ) VALUES (?, ?, ?, ?, ?, '', ?, ?, 'active', 'pending_sync', ?, ?)""",
                (sid, symbol, venue, asset, effective_date, first_known_ns, source, version, now),
            )
            db.execute(
                """INSERT INTO lifecycle_events(
                    security_id, symbol, event_type, effective_date, delist_date,
                    observed_ns, source, reason, sync_state
                ) VALUES (?, ?, 'listed', ?, '', ?, ?, 'verified_new_listing', 'pending_sync')""",
                (sid, symbol, effective_date, first_known_ns, source),
            )
            return {
                "created": True,
                "duplicate": False,
                "security_id": sid,
                "status": "active",
                "sync_state": "pending_sync",
            }

    def observe_anomaly(
        self,
        symbol: str,
        *,
        kind: str,
        observed_ns: int | None = None,
        source: str = "collector",
        detail: str = "",
    ) -> dict[str, Any]:
        """Single missing row, halt, or provider outage NEVER marks a security as delisted."""
        check(
            kind in ("missing_row", "halt", "source_error", "temporary_gap"),
            "market_range",
        )
        ts = observed_ns if observed_ns is not None else time.time_ns()
        with exclusive(self.lock, create=True), closing(self._connect()) as db, db:
            row = db.execute(
                "SELECT * FROM securities WHERE symbol=? AND status='active' ORDER BY effective_date DESC LIMIT 1",
                (symbol,),
            ).fetchone()
            if row is None:
                return {"delisted": False, "status": "unknown", "reason": "not_found"}
            db.execute(
                """INSERT INTO lifecycle_events(
                    security_id, symbol, event_type, effective_date, delist_date,
                    observed_ns, source, reason, sync_state
                ) VALUES (?, ?, 'anomaly_observed', ?, '', ?, ?, ?, 'synced')""",
                (
                    row["security_id"],
                    symbol,
                    row["effective_date"],
                    ts,
                    source,
                    f"{kind}:{detail}" if detail else kind,
                ),
            )
            return {
                "delisted": False,
                "security_id": row["security_id"],
                "status": row["status"],
                "reason": "observation_not_delisting",
            }

    def record_delisting(
        self,
        symbol: str,
        venue: str,
        delist_date: str,
        *,
        confirmed_by: str,
        observed_ns: int | None = None,
        security_id: str | None = None,
    ) -> dict[str, Any]:
        """Confirm a delisting: stop live subscription from delist_date while preserving history."""
        _valid_day(delist_date)
        check(isinstance(confirmed_by, str) and len(confirmed_by.strip()) > 0, "market_range")
        ts = observed_ns if observed_ns is not None else time.time_ns()
        with exclusive(self.lock, create=True), closing(self._connect()) as db, db:
            if security_id:
                row = db.execute(
                    "SELECT * FROM securities WHERE security_id=?", (security_id,)
                ).fetchone()
            else:
                row = db.execute(
                    "SELECT * FROM securities WHERE symbol=? AND venue=? AND status='active' ORDER BY effective_date DESC LIMIT 1",
                    (symbol, venue),
                ).fetchone()
            check(row is not None, "market_range")
            assert row is not None
            check(delist_date >= row["effective_date"], "market_range")
            db.execute(
                """UPDATE securities
                   SET delist_date=?, status='delisted', sync_state='pending_sync', updated_ns=?
                   WHERE security_id=?""",
                (delist_date, ts, row["security_id"]),
            )
            db.execute(
                """INSERT INTO lifecycle_events(
                    security_id, symbol, event_type, effective_date, delist_date,
                    observed_ns, source, reason, sync_state
                ) VALUES (?, ?, 'delisted', ?, ?, ?, ?, ?, 'pending_sync')""",
                (
                    row["security_id"],
                    row["symbol"],
                    row["effective_date"],
                    delist_date,
                    ts,
                    row["source"],
                    confirmed_by.strip(),
                ),
            )
            return {
                "security_id": row["security_id"],
                "symbol": row["symbol"],
                "status": "delisted",
                "delist_date": delist_date,
                "sync_state": "pending_sync",
            }

    def list_securities(self) -> list[dict[str, Any]]:
        with closing(self._connect()) as db:
            rows = db.execute(
                "SELECT * FROM securities ORDER BY symbol ASC, effective_date ASC"
            ).fetchall()
        return [dict(r) for r in rows]

    def live_symbols(self, as_of_day: str | None = None) -> list[str]:
        """Return currently active symbols eligible for live subscription (excludes delisted)."""
        today = as_of_day or date.today().isoformat()
        _valid_day(today)
        with closing(self._connect()) as db:
            rows = db.execute(
                """SELECT DISTINCT symbol FROM securities
                   WHERE status='active' AND effective_date <= ?
                     AND (delist_date = '' OR ? < delist_date)
                   ORDER BY symbol ASC""",
                (today, today),
            ).fetchall()
        return [str(r["symbol"]) for r in rows]

    def point_in_time_query(
        self,
        symbol: str,
        query_day: str,
        *,
        as_of_ns: int | None = None,
    ) -> list[dict[str, Any]]:
        """Point-in-time query preserving pre-delist history and separating reused tickers."""
        _valid_day(query_day)
        with closing(self._connect()) as db:
            rows = db.execute(
                """SELECT * FROM securities
                   WHERE symbol=? AND effective_date <= ?
                     AND (delist_date = '' OR ? <= delist_date)
                     AND (? IS NULL OR first_known_ns <= ?)
                   ORDER BY effective_date ASC""",
                (symbol, query_day, query_day, as_of_ns, as_of_ns),
            ).fetchall()
        return [dict(r) for r in rows]

    def export_definitions_csv(self) -> str:
        header = "symbol,venue,asset,since,until,available_ns,version"
        lines = [header]
        for row in self.list_securities():
            lines.append(
                ",".join(
                    [
                        row["symbol"],
                        row["venue"],
                        row["asset"],
                        row["effective_date"],
                        row["delist_date"],
                        str(row["first_known_ns"]),
                        row["version"],
                    ]
                )
            )
        return "\n".join(lines) + "\n"

    def _build_snapshot(self, db: sqlite3.Connection) -> tuple[bytes, dict[str, Any]]:
        sec_rows = [
            dict(r)
            for r in db.execute(
                "SELECT security_id,symbol,venue,asset,effective_date,delist_date,"
                "first_known_ns,source,status,version,updated_ns FROM securities "
                "ORDER BY security_id ASC"
            ).fetchall()
        ]
        evt_rows = [
            dict(r)
            for r in db.execute(
                "SELECT security_id,symbol,event_type,effective_date,delist_date,"
                "observed_ns,source,reason FROM lifecycle_events ORDER BY seq ASC"
            ).fetchall()
        ]
        payload = {
            "schema": "equity-catalog.v1",
            "securities": sec_rows,
            "lifecycle_events": evt_rows,
        }
        raw = _encode(payload)
        digest = sha256(raw).hexdigest()
        active_count = sum(1 for r in sec_rows if r["status"] == "active")
        delisted_count = sum(1 for r in sec_rows if r["status"] == "delisted")
        manifest = {
            "schema": "equity-catalog-manifest.v1",
            "revision": digest,
            "sha256": digest,
            "count": len(sec_rows),
            "active_count": active_count,
            "delisted_count": delisted_count,
            "updated_ns": time.time_ns(),
        }
        return raw, manifest

    def _read_remote_verified(
        self, drive: Any, remote_prefix: str
    ) -> tuple[str, dict[str, Any] | None, dict[str, Any] | None]:
        """Read and verify remote manifest + snapshot. Distinguishes empty / permission_denied / read_failed."""
        prefix = remote_prefix.rstrip("/")
        dir_status, rows = _lsjson_safe(drive, prefix)
        if dir_status == "permission_denied":
            return "permission_denied", None, None
        if dir_status == "read_failed":
            return "read_failed", None, None
        if dir_status in ("missing", "empty"):
            return "remote_empty", None, None
        if dir_status == "incompatible":
            return "read_failed", None, None
        manifest_names = [r.get("Name") for r in rows if r.get("IsDir") is False]
        if "catalog-manifest.v1.json" not in manifest_names:
            return "remote_empty", None, None
        try:
            raw_manifest = drive.run("cat", f"{prefix}/catalog-manifest.v1.json")
            manifest = decode(raw_manifest)
            rev = manifest.get("revision", "")
            check(
                manifest.get("schema") == "equity-catalog-manifest.v1"
                and isinstance(rev, str)
                and bool(DIGEST_RE.fullmatch(rev))
                and manifest.get("sha256") == rev,
                "catalog_corrupt",
            )
            raw_snap = drive.run("cat", f"{prefix}/snapshots/{rev}.json")
            check(sha256(raw_snap).hexdigest() == rev, "catalog_corrupt")
            snap = decode(raw_snap)
            check(
                snap.get("schema") == "equity-catalog.v1"
                and isinstance(snap.get("securities"), list),
                "catalog_corrupt",
            )
            return "ok", manifest, snap
        except Exception as exc:
            kind = _classify_drive_error(exc)
            return (
                ("permission_denied" if kind == "permission_denied" else "read_failed"),
                None,
                None,
            )

    def auto_restore_from_drive(
        self, drive: Any, *, remote_prefix: str = "setup:data/universe"
    ) -> dict[str, Any]:
        """Auto-restore verified catalog (including delisted history) on a fresh host."""
        with exclusive(self.lock, create=True), closing(self._connect()) as db, db:
            local_count = int(db.execute("SELECT count(*) FROM securities").fetchone()[0])
            if local_count > 0:
                meta = dict(db.execute("SELECT * FROM sync_meta WHERE id=1").fetchone())
                return {
                    "status": "already_populated",
                    "restored": local_count,
                    "revision": meta["remote_revision"],
                }
            state, manifest, snap = self._read_remote_verified(drive, remote_prefix)
            if state != "ok" or manifest is None or snap is None:
                db.execute(
                    "UPDATE sync_meta SET last_restore_state=?, last_error=? WHERE id=1",
                    (state, "" if state == "remote_empty" else state),
                )
                return {"status": state, "restored": 0, "active": 0, "delisted": 0}
            for row in snap["securities"]:
                db.execute(
                    """INSERT OR REPLACE INTO securities(
                        security_id, symbol, venue, asset, effective_date, delist_date,
                        first_known_ns, source, status, sync_state, version, updated_ns
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, 'synced', ?, ?)""",
                    (
                        row["security_id"],
                        row["symbol"],
                        row["venue"],
                        row["asset"],
                        row["effective_date"],
                        row["delist_date"],
                        int(row["first_known_ns"]),
                        row["source"],
                        row["status"],
                        row["version"],
                        int(row["updated_ns"]),
                    ),
                )
            for evt in snap.get("lifecycle_events", []):
                db.execute(
                    """INSERT INTO lifecycle_events(
                        security_id, symbol, event_type, effective_date, delist_date,
                        observed_ns, source, reason, sync_state
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, 'synced')""",
                    (
                        evt["security_id"],
                        evt["symbol"],
                        evt["event_type"],
                        evt["effective_date"],
                        evt["delist_date"],
                        int(evt["observed_ns"]),
                        evt["source"],
                        evt["reason"],
                    ),
                )
            now = time.time_ns()
            db.execute(
                "UPDATE sync_meta SET remote_revision=?, last_sync_ns=?, last_restore_state='restored', last_error='' WHERE id=1",
                (manifest["revision"], now),
            )
            return {
                "status": "restored",
                "restored": len(snap["securities"]),
                "active": manifest["active_count"],
                "delisted": manifest["delisted_count"],
                "revision": manifest["revision"],
            }

    def sync_to_drive(
        self, drive: Any, *, remote_prefix: str = "setup:data/universe"
    ) -> dict[str, Any]:
        """Incrementally write pending catalog changes to Drive with concurrency guard & read-back."""
        prefix = remote_prefix.rstrip("/")
        with exclusive(self.lock, create=True), closing(self._connect()) as db, db:
            meta = dict(db.execute("SELECT * FROM sync_meta WHERE id=1").fetchone())
            local_rows = {
                r["security_id"]: dict(r) for r in db.execute("SELECT * FROM securities").fetchall()
            }
            remote_state, remote_manifest, remote_snap = self._read_remote_verified(drive, prefix)
            if remote_state in ("permission_denied", "read_failed"):
                db.execute("UPDATE sync_meta SET last_error=? WHERE id=1", (remote_state,))
                return {
                    "status": "retry_pending",
                    "error": remote_state,
                    "pending_sync": sum(
                        1 for r in local_rows.values() if r["sync_state"] == "pending_sync"
                    ),
                }
            # Hard guard: NEVER overwrite a non-empty remote catalog with an empty local table!
            if not local_rows:
                if remote_state == "ok" and remote_snap and remote_snap["securities"]:
                    db.execute(
                        "UPDATE sync_meta SET last_error='empty_local_overwrite_blocked' WHERE id=1"
                    )
                    raise Refused("empty_local_overwrite_blocked")
                return {"status": "empty_noop", "synced": 0, "pending_sync": 0}

            # Optimistic concurrency: merge non-conflicting remote changes instead of overwriting!
            merged_remote = 0
            conflicts: list[str] = []
            if (
                remote_state == "ok"
                and remote_manifest is not None
                and remote_snap is not None
                and remote_manifest["revision"] != meta["remote_revision"]
            ):
                for rrow in remote_snap["securities"]:
                    sid = rrow["security_id"]
                    if sid not in local_rows:
                        db.execute(
                            """INSERT INTO securities(
                                security_id, symbol, venue, asset, effective_date, delist_date,
                                first_known_ns, source, status, sync_state, version, updated_ns
                            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, 'synced', ?, ?)""",
                            (
                                rrow["security_id"],
                                rrow["symbol"],
                                rrow["venue"],
                                rrow["asset"],
                                rrow["effective_date"],
                                rrow["delist_date"],
                                int(rrow["first_known_ns"]),
                                rrow["source"],
                                rrow["status"],
                                rrow["version"],
                                int(rrow["updated_ns"]),
                            ),
                        )
                        merged_remote += 1
                    else:
                        lrow = local_rows[sid]
                        if lrow["sync_state"] == "synced" and int(rrow["updated_ns"]) > int(
                            lrow["updated_ns"]
                        ):
                            db.execute(
                                """UPDATE securities SET delist_date=?, status=?, version=?, updated_ns=?
                                   WHERE security_id=?""",
                                (
                                    rrow["delist_date"],
                                    rrow["status"],
                                    rrow["version"],
                                    int(rrow["updated_ns"]),
                                    sid,
                                ),
                            )
                            merged_remote += 1
                        elif (
                            lrow["sync_state"] == "pending_sync"
                            and (
                                rrow["status"] != lrow["status"]
                                or rrow["delist_date"] != lrow["delist_date"]
                            )
                            and int(rrow["updated_ns"]) > int(lrow["updated_ns"])
                        ):
                            conflicts.append(sid)
                if conflicts:
                    db.execute(
                        "UPDATE sync_meta SET last_error='remote_concurrent_conflict' WHERE id=1"
                    )
                    return {
                        "status": "conflict",
                        "conflicts": conflicts,
                        "merged_remote": merged_remote,
                        "pending_sync": sum(
                            1 for r in local_rows.values() if r["sync_state"] == "pending_sync"
                        ),
                    }

            raw_snap, manifest = self._build_snapshot(db)
            raw_manifest = _encode(manifest)
            rev = manifest["revision"]
            csv_bytes = self.export_definitions_csv().encode("utf-8")
            try:
                # A preflight can become stale while observations are being processed.
                # Keep local rows pending if takeover or another writer wins the race.
                for path, content in (
                    (f"snapshots/{rev}.json", raw_snap),
                    ("definitions.csv", csv_bytes),
                    ("catalog-manifest.v1.json", raw_manifest),
                ):
                    check(
                        not drive_write_blocked(self.root / "secrets"), "migration_unlock_required"
                    )
                    from drive_migration import WRITER_LOCK_PATH

                    status, entries = _lsjson_safe(drive, "setup:")
                    check(status in ("present", "empty"), "drive")
                    locks = [item for item in entries if item.get("Name") == WRITER_LOCK_PATH]
                    if locks:
                        check(len(locks) == 1 and locks[0].get("IsDir") is False, "writer_conflict")
                        lock = decode(drive.run("cat", "setup:" + WRITER_LOCK_PATH))
                        check(
                            isinstance(lock, dict) and lock.get("active") is False,
                            "writer_conflict",
                        )
                    check(
                        not drive_write_blocked(self.root / "secrets"), "migration_unlock_required"
                    )
                    drive.run("rcat", f"{prefix}/{path}", body=content)
                # Mandatory read-back verification before marking synced!
                readback_manifest = drive.run("cat", f"{prefix}/catalog-manifest.v1.json")
                readback_snap = drive.run("cat", f"{prefix}/snapshots/{rev}.json")
                check(
                    readback_manifest == raw_manifest and sha256(readback_snap).hexdigest() == rev,
                    "drive",
                )
            except Exception as exc:
                err = _classify_drive_error(exc)
                db.execute("UPDATE sync_meta SET last_error=? WHERE id=1", (err,))
                return {
                    "status": "retry_pending",
                    "error": err,
                    "pending_sync": int(
                        db.execute(
                            "SELECT count(*) FROM securities WHERE sync_state='pending_sync'"
                        ).fetchone()[0]
                    ),
                }

            now = time.time_ns()
            db.execute("UPDATE securities SET sync_state='synced' WHERE sync_state='pending_sync'")
            db.execute(
                "UPDATE lifecycle_events SET sync_state='synced' WHERE sync_state='pending_sync'"
            )
            db.execute(
                "UPDATE sync_meta SET remote_revision=?, last_sync_ns=?, last_error='' WHERE id=1",
                (rev, now),
            )
            return {
                "status": "synced",
                "revision": rev,
                "count": manifest["count"],
                "active": manifest["active_count"],
                "delisted": manifest["delisted_count"],
                "merged_remote": merged_remote,
                "pending_sync": 0,
            }

    def summary(self) -> dict[str, Any]:
        with closing(self._connect()) as db:
            rows = [
                dict(r)
                for r in db.execute(
                    "SELECT security_id,symbol,venue,asset,effective_date,delist_date,"
                    "first_known_ns,source,status,sync_state,version FROM securities "
                    "ORDER BY symbol ASC, effective_date ASC"
                ).fetchall()
            ]
            meta = dict(db.execute("SELECT * FROM sync_meta WHERE id=1").fetchone())
        active = [r for r in rows if r["status"] == "active"]
        delisted = [r for r in rows if r["status"] == "delisted"]
        pending = [r for r in rows if r["sync_state"] == "pending_sync"]
        return {
            "active_count": len(active),
            "delisted_count": len(delisted),
            "pending_sync_count": len(pending),
            "synced_count": len(rows) - len(pending),
            "total_count": len(rows),
            "last_sync_ns": meta["last_sync_ns"],
            "last_sync_at": _utc_iso(meta["last_sync_ns"]),
            "restore_state": meta["last_restore_state"],
            "last_error": meta["last_error"],
            "remote_revision": meta["remote_revision"],
            "active_symbols": sorted({r["symbol"] for r in active}),
            "delisted_symbols": sorted({r["symbol"] for r in delisted}),
            "symbols": rows,
        }

    def record_restore_status(self, state: str, error: str = "") -> dict[str, Any]:
        """Persist explicit restore/connect error states (never swallow exceptions silently)."""
        check(
            state
            in (
                "restored",
                "remote_empty",
                "read_failed",
                "permission_denied",
                "local_preserved",
                "uninitialized",
            ),
            "production",
        )
        with exclusive(self.lock, create=True), closing(self._connect()) as db, db:
            db.execute(
                "UPDATE sync_meta SET last_restore_state=?, last_error=? WHERE id=1",
                (state, str(error)[:256]),
            )
        return {"status": state, "error": str(error)[:256]}

    def apply_listing_observations(
        self,
        observations: list[dict[str, Any]],
        *,
        drive: Any = None,
        remote_prefix: str = "setup:data/universe",
    ) -> dict[str, Any]:
        """Collector patrol hook: auto-record verified new listings & confirmed delistings, ignore halts, sync Drive."""
        before_active = set(self.summary()["active_symbols"])
        new_listings: list[str] = []
        delistings: list[str] = []
        anomalies_recorded: list[str] = []
        skipped: list[dict[str, str]] = []
        now = time.time_ns()

        for obs in observations:
            if not isinstance(obs, dict):
                continue
            event = str(obs.get("event") or obs.get("kind") or "").strip().lower()
            symbol = str(obs.get("symbol") or "").strip().upper()
            venue = str(obs.get("venue") or "XNYS").strip().upper()
            if not symbol:
                continue
            if event in ("new_listing", "listed"):
                asset = str(obs.get("asset") or "equity").strip().lower()
                eff_date = str(obs.get("effective_date") or "").strip()
                first_known_ns = int(obs.get("first_known_ns") or now)
                source = str(obs.get("source") or "collector_patrol").strip()
                version = str(obs.get("version") or "v1").strip()
                res = self.record_new_listing(
                    symbol,
                    venue,
                    asset,
                    eff_date,
                    first_known_ns=first_known_ns,
                    source=source,
                    version=version,
                )
                if res.get("created"):
                    new_listings.append(symbol)
            elif event in ("halt", "missing_row", "source_error", "temporary_gap"):
                self.observe_anomaly(
                    symbol,
                    kind=event,
                    observed_ns=int(obs.get("observed_ns") or now),
                    source=str(obs.get("source") or "collector_patrol"),
                    detail=str(obs.get("detail") or ""),
                )
                anomalies_recorded.append(symbol)
            elif event in ("delisted", "confirmed_delisting"):
                confirmed_by = str(obs.get("confirmed_by") or "").strip()
                delist_date = str(obs.get("delist_date") or "").strip()
                if not confirmed_by or not delist_date:
                    skipped.append({"symbol": symbol, "reason": "unconfirmed_delisting"})
                    continue
                res = self.record_delisting(
                    symbol,
                    venue,
                    delist_date,
                    confirmed_by=confirmed_by,
                    observed_ns=int(obs.get("observed_ns") or now),
                    security_id=obs.get("security_id"),
                )
                if res.get("status") == "delisted":
                    delistings.append(symbol)
            else:
                skipped.append({"symbol": symbol, "reason": f"unknown_event:{event}"})

        after = self.summary()
        after_active = set(after["active_symbols"])
        sync_result: dict[str, Any] | None = None
        if drive is not None and after["pending_sync_count"] > 0:
            sync_result = self.sync_to_drive(drive, remote_prefix=remote_prefix)
            after = self.summary()
            after_active = set(after["active_symbols"])

        return {
            "new_listings": new_listings,
            "delistings": delistings,
            "anomalies_recorded": anomalies_recorded,
            "skipped": skipped,
            "sync_result": sync_result,
            "active_symbols_changed": before_active != after_active,
            "active_symbols": after["active_symbols"],
            "delisted_symbols": after["delisted_symbols"],
            "pending_sync_count": after["pending_sync_count"],
        }


_OTHERLISTED_VENUE_MAP: dict[str, str] = {
    "N": "XNYS",
    "P": "ARCX",
    "A": "XASE",
    "Z": "BATS",
    "V": "IEXG",
    "Q": "XNAS",
}


def verify_parquet_bytes(data: bytes) -> bool:
    """Validate Parquet magic, footer length bounds, and full PyArrow decoding when installed."""
    if not isinstance(data, (bytes, bytearray)) or len(data) < 12:
        return False
    raw = bytes(data)
    if raw[:4] != b"PAR1" or raw[-4:] != b"PAR1":
        return False
    footer_len = int.from_bytes(raw[-8:-4], "little")
    if footer_len <= 0 or footer_len > len(raw) - 12:
        return False
    try:
        import pyarrow.parquet as pq  # type: ignore[import-not-found]
    except ImportError:
        return True
    try:
        pq.ParquetFile(io.BytesIO(raw)).read()
        return True
    except Exception:
        return False


def _parse_definitions_csv_rows(text: str, source_name: str) -> list[dict[str, Any]]:
    rows: list[dict[str, Any]] = []
    for idx, line in enumerate(text.splitlines()):
        stripped = line.strip()
        if not stripped:
            continue
        if idx == 0 and stripped.lower().startswith("symbol,"):
            continue
        parts = [p.strip() for p in stripped.split(",")]
        if len(parts) != 7:
            continue
        symbol, venue, asset, since, until, avail_raw, version = parts
        symbol = symbol.upper()
        venue = venue.upper()
        asset = asset.lower()
        if not (
            SYMBOL_RE.fullmatch(symbol)
            and cash_candidate(symbol)
            and VENUE_RE.fullmatch(venue)
            and asset in ("stock", "etf")
            and VERSION_RE.fullmatch(version)
            and avail_raw.isdigit()
            and int(avail_raw) > 0
        ):
            continue
        try:
            _valid_day(since)
            if until:
                _valid_day(until)
        except Refused:
            continue
        rows.append(
            {
                "symbol": symbol,
                "venue": venue,
                "asset": asset,
                "effective_date": since,
                "delist_date": until,
                "available_ns": int(avail_raw),
                "version": version,
                "source": source_name,
            }
        )
    return rows


def _parse_nasdaq_trader_directory(
    text: str, *, is_nasdaq: bool, observed_ns: int
) -> list[dict[str, Any]]:
    from zoneinfo import ZoneInfo

    rows: list[dict[str, Any]] = []
    today = datetime.now(ZoneInfo("America/New_York")).date().isoformat()
    for idx, line in enumerate(text.splitlines()):
        stripped = line.strip()
        if not stripped or stripped.startswith("File Creation Time"):
            continue
        parts = stripped.split("|")
        if idx == 0 and parts[0].strip().lower() in ("symbol", "act symbol"):
            continue
        if is_nasdaq:
            if len(parts) < 7:
                continue
            symbol = parts[0].strip().upper()
            test_issue = parts[3].strip().upper()
            etf_flag = parts[6].strip().upper()
            venue = "XNAS"
            source = "nasdaq_trader_nasdaqlisted"
        else:
            if len(parts) < 7:
                continue
            symbol = parts[0].strip().upper()
            exch = parts[2].strip().upper()
            etf_flag = parts[4].strip().upper()
            test_issue = parts[6].strip().upper()
            venue = _OTHERLISTED_VENUE_MAP.get(exch, "XNYS")
            source = "nasdaq_trader_otherlisted"
        if test_issue == "Y":
            continue
        if not (
            SYMBOL_RE.fullmatch(symbol) and cash_candidate(symbol) and VENUE_RE.fullmatch(venue)
        ):
            continue
        rows.append(
            {
                "symbol": symbol,
                "venue": venue,
                "asset": "etf" if etf_flag == "Y" else "stock",
                "effective_date": today,
                "delist_date": "",
                "available_ns": observed_ns,
                "version": f"nt-{today.replace('-', '')}",
                "source": source,
            }
        )
    return rows


def collect_upstream_listing_observations(
    root: Path,
    catalog: UnifiedEquityCatalog,
    *,
    upstream_sources: list[Path] | None = None,
) -> tuple[list[dict[str, Any]], list[str]]:
    """Auto-discover new listings, halts/missing rows, and confirmed delistings from upstream snapshots.

    Reads real adapter definition snapshots and official notices without requiring manually
    authored patrol-observations.json. Single missing rows or halts NEVER emit delistings.
    """
    summary = catalog.summary()
    existing_rows = summary["symbols"]
    active_by_sym_venue: dict[tuple[str, str], dict[str, Any]] = {
        (r["symbol"], r["venue"]): r for r in existing_rows if r["status"] == "active"
    }
    active_by_sym: dict[str, list[dict[str, Any]]] = {}
    for r in existing_rows:
        if r["status"] == "active":
            active_by_sym.setdefault(r["symbol"], []).append(r)
    known_keys: set[tuple[str, str, str]] = {
        (r["symbol"], r["venue"], r["effective_date"]) for r in existing_rows
    }

    now_ns = time.time_ns()
    observations: list[dict[str, Any]] = []
    discovered_sources: list[str] = []
    emitted_new: set[tuple[str, str, str]] = set()
    emitted_delist: set[tuple[str, str]] = set()
    emitted_anomaly: set[tuple[str, str]] = set()

    def _emit_def_row(row: dict[str, Any]) -> None:
        sym = row["symbol"]
        venue = row["venue"]
        eff = row["effective_date"]
        delist = row["delist_date"]
        avail_ns = int(row["available_ns"])
        src = str(row["source"])
        ver = str(row["version"])
        active = active_by_sym_venue.get((sym, venue))
        if delist:
            if (
                active is not None
                and (sym, venue) not in emitted_delist
                and delist >= active["effective_date"]
            ):
                emitted_delist.add((sym, venue))
                observations.append(
                    {
                        "event": "confirmed_delisting",
                        "symbol": sym,
                        "venue": venue,
                        "delist_date": delist,
                        "confirmed_by": f"upstream_snapshot:{src}:{ver}",
                        "observed_ns": avail_ns,
                        "security_id": active["security_id"],
                    }
                )
            return
        if (sym, venue, eff) in known_keys or (sym, venue) in active_by_sym_venue:
            return
        if (sym, venue, eff) in emitted_new:
            return
        emitted_new.add((sym, venue, eff))
        observations.append(
            {
                "event": "new_listing",
                "symbol": sym,
                "venue": venue,
                "asset": row["asset"],
                "effective_date": eff,
                "first_known_ns": avail_ns,
                "source": src,
                "version": ver,
            }
        )

    def _consume_json_notice_doc(doc: Any, label: str) -> None:
        if not isinstance(doc, dict):
            return
        schema = str(doc.get("schema") or "")
        events_list: list[dict[str, Any]] = []
        if (
            schema in ("listing-facts.v1", "listing-notices.v1", "reference-listings.v1")
            or isinstance(doc.get("events"), list)
            or isinstance(doc.get("notices"), (list, dict))
        ):
            raw_events = doc.get("events")
            if isinstance(raw_events, list):
                events_list.extend(e for e in raw_events if isinstance(e, dict))
            raw_notices = doc.get("notices")
            if isinstance(raw_notices, list):
                events_list.extend(e for e in raw_notices if isinstance(e, dict))
            elif isinstance(raw_notices, dict):
                for _sym_key, item in raw_notices.items():
                    if isinstance(item, dict):
                        fact = item.get("fact") if isinstance(item.get("fact"), dict) else item
                        if isinstance(fact, dict):
                            events_list.append(fact)
        for ev in events_list:
            action = (
                str(ev.get("action") or ev.get("event") or ev.get("kind") or "").strip().lower()
            )
            sym = str(ev.get("symbol") or "").strip().upper()
            venue = str(ev.get("venue") or "").strip().upper()
            if not sym or not SYMBOL_RE.fullmatch(sym) or not cash_candidate(sym):
                continue
            obs_ns = int(
                ev.get("observed_ns")
                or ev.get("available_ns")
                or ev.get("first_known_ns")
                or now_ns
            )
            src = str(ev.get("source") or label).strip() or label
            ver = str(ev.get("version") or "v1").strip() or "v1"
            if action in ("list", "listed", "new_listing", "add"):
                v = venue or "XNYS"
                asset = str(ev.get("asset") or "stock").strip().lower()
                eff = str(ev.get("effective_date") or ev.get("since") or "").strip()
                if not eff or asset not in ("stock", "etf") or not VENUE_RE.fullmatch(v):
                    continue
                try:
                    _valid_day(eff)
                except Refused:
                    continue
                if (
                    (sym, v, eff) not in known_keys
                    and (sym, v) not in active_by_sym_venue
                    and (sym, v, eff) not in emitted_new
                ):
                    emitted_new.add((sym, v, eff))
                    observations.append(
                        {
                            "event": "new_listing",
                            "symbol": sym,
                            "venue": v,
                            "asset": asset,
                            "effective_date": eff,
                            "first_known_ns": obs_ns,
                            "source": src,
                            "version": ver,
                        }
                    )
            elif action in (
                "halt",
                "halted",
                "suspended",
                "missing_row",
                "source_error",
                "temporary_gap",
            ):
                kind = "halt" if action in ("halt", "halted", "suspended") else action
                if (sym, kind) not in emitted_anomaly:
                    emitted_anomaly.add((sym, kind))
                    observations.append(
                        {
                            "event": kind,
                            "symbol": sym,
                            "venue": venue or "XNYS",
                            "observed_ns": obs_ns,
                            "source": src,
                            "detail": str(ev.get("detail") or ev.get("reason") or ""),
                        }
                    )
            elif action in ("delist", "delisted", "confirmed_delisting"):
                delist_date = str(ev.get("delist_date") or ev.get("until") or "").strip()
                confirmed_by = str(
                    ev.get("confirmed_by") or ev.get("authority") or ev.get("notice_id") or ""
                ).strip()
                if not delist_date or not confirmed_by:
                    if (sym, "temporary_gap") not in emitted_anomaly:
                        emitted_anomaly.add((sym, "temporary_gap"))
                        observations.append(
                            {
                                "event": "temporary_gap",
                                "symbol": sym,
                                "venue": venue or "XNYS",
                                "observed_ns": obs_ns,
                                "source": src,
                                "detail": "unconfirmed_delisting_notice",
                            }
                        )
                    continue
                try:
                    _valid_day(delist_date)
                except Refused:
                    continue
                target_row = active_by_sym_venue.get((sym, venue)) if venue else None
                if target_row is None and not venue:
                    candidates = active_by_sym.get(sym, [])
                    if len(candidates) == 1:
                        target_row = candidates[0]
                if (
                    target_row is not None
                    and delist_date >= target_row["effective_date"]
                    and (sym, target_row["venue"]) not in emitted_delist
                ):
                    emitted_delist.add((sym, target_row["venue"]))
                    observations.append(
                        {
                            "event": "confirmed_delisting",
                            "symbol": sym,
                            "venue": target_row["venue"],
                            "delist_date": delist_date,
                            "confirmed_by": confirmed_by,
                            "observed_ns": obs_ns,
                            "security_id": target_row["security_id"],
                        }
                    )

    candidate_files: list[Path] = []
    if upstream_sources is not None:
        for p in upstream_sources:
            if p.is_dir():
                candidate_files.extend(sorted(c for c in p.iterdir() if c.is_file()))
            elif p.is_file():
                candidate_files.append(p)
    else:
        universe_dir = root / "data/universe"
        head_path = universe_dir / "head.json"
        if head_path.is_file():
            try:
                head = decode(read(head_path, 1024 * 1024))
                gen = str(head.get("generation") or "")
                if DIGEST_RE.fullmatch(gen):
                    gen_defs = universe_dir / "listings" / gen / "definitions.csv"
                    if gen_defs.is_file():
                        candidate_files.append(gen_defs)
            except (OSError, ValueError, Refused):
                pass
        direct_defs = universe_dir / "definitions.csv"
        if direct_defs.is_file():
            candidate_files.append(direct_defs)
        ref_dir = universe_dir / "reference_listings"
        if ref_dir.is_dir():
            candidate_files.extend(sorted(c for c in ref_dir.iterdir() if c.is_file()))
        for secret_feed in (
            root / "secrets/universe-definitions.json",
            root / "secrets/universe-notices.json",
        ):
            if secret_feed.is_file():
                candidate_files.append(secret_feed)

    seen_paths: set[Path] = set()
    directory_present_symbols: set[tuple[str, str]] = set()
    saw_full_directory = False
    for path in candidate_files:
        resolved = path.resolve()
        if resolved in seen_paths or not path.is_file():
            continue
        seen_paths.add(resolved)
        name_lower = path.name.lower()
        try:
            if path.is_symlink():
                continue
            st = path.lstat()
            if not stat.S_ISREG(st.st_mode) or st.st_size > 64 * 1024 * 1024:
                continue
            raw = path.read_bytes()
        except OSError:
            continue
        if name_lower.endswith(".csv"):
            discovered_sources.append(f"csv:{path.name}")
            for row in _parse_definitions_csv_rows(
                raw.decode("utf-8", errors="replace"), path.stem
            ):
                _emit_def_row(row)
        elif name_lower in ("nasdaqlisted.txt", "otherlisted.txt"):
            is_nasdaq = name_lower == "nasdaqlisted.txt"
            discovered_sources.append(f"nasdaq_trader:{path.name}")
            saw_full_directory = True
            nt_rows = _parse_nasdaq_trader_directory(
                raw.decode("utf-8", errors="replace"), is_nasdaq=is_nasdaq, observed_ns=now_ns
            )
            for row in nt_rows:
                directory_present_symbols.add((row["symbol"], row["venue"]))
                _emit_def_row(row)
        elif name_lower.endswith(".json"):
            try:
                doc = decode(raw)
            except (ValueError, Refused):
                continue
            discovered_sources.append(f"json:{path.name}")
            _consume_json_notice_doc(doc, path.stem)

    # Active symbols absent from a full directory snapshot without explicit delisting ->
    # record missing_row anomaly ONLY, NEVER auto-delist!
    if saw_full_directory and directory_present_symbols:
        covered_venues = {v for _, v in directory_present_symbols}
        for sym, venue in sorted(active_by_sym_venue):
            if (
                venue in covered_venues
                and (sym, venue) not in directory_present_symbols
                and (sym, venue) not in emitted_delist
                and (sym, "missing_row") not in emitted_anomaly
            ):
                emitted_anomaly.add((sym, "missing_row"))
                observations.append(
                    {
                        "event": "missing_row",
                        "symbol": sym,
                        "venue": venue,
                        "observed_ns": now_ns,
                        "source": "nasdaq_trader_diff",
                        "detail": "absent_from_directory_snapshot_not_delisted",
                    }
                )

    # Also inspect Databento SQLite definitions ledger if present on host.
    if upstream_sources is None:
        db_path = root / "data/market-radar/databento-v1.sqlite"
        if db_path.is_file():
            try:
                with closing(
                    sqlite3.connect(db_path.as_uri() + "?mode=ro", uri=True, timeout=1)
                ) as db:
                    has_defs = db.execute(
                        "SELECT 1 FROM sqlite_master WHERE type='table' AND name='definitions'"
                    ).fetchone()
                    if has_defs:
                        discovered_sources.append("sqlite:databento-v1.sqlite")
                        for sym, venue, asset, since, until_day, avail, version in db.execute(
                            "SELECT symbol,venue,asset,since,until_day,available,version FROM definitions"
                        ):
                            until_clean = (
                                ""
                                if not until_day or str(until_day) == "9999-12-31"
                                else str(until_day)
                            )
                            _emit_def_row(
                                {
                                    "symbol": str(sym).upper(),
                                    "venue": str(venue).upper(),
                                    "asset": str(asset).lower(),
                                    "effective_date": str(since),
                                    "delist_date": until_clean,
                                    "available_ns": int(avail),
                                    "version": str(version),
                                    "source": "databento_definitions",
                                }
                            )
            except (OSError, sqlite3.Error, ValueError):
                pass

    return observations, discovered_sources


class PlaintextHistoryMigrator:
    """Partition-by-partition verified migration from v1.1.1 rclone crypt vault to plaintext Drive."""

    def __init__(self, journal_path: Path):
        self.journal_path = journal_path
        private_dir(journal_path.parent)

    def load_journal(self) -> dict[str, Any]:
        if not self.journal_path.exists():
            return {
                "schema": "plaintext-migration.v1",
                "state": "idle",
                "legacy_preserved": True,
                "remote_uploaded": False,
                "remote_readback_verified": False,
                "target_primary": "",
                "partitions": {},
                "switched_at_ns": 0,
            }
        data = decode(read(self.journal_path, 4 * 1024 * 1024))
        data.setdefault("remote_uploaded", False)
        data.setdefault("remote_readback_verified", False)
        data.setdefault("target_primary", "")
        return data

    def _save_journal(self, journal: dict[str, Any]) -> None:
        write(self.journal_path, _encode(journal))

    def migrate_partitions(
        self,
        partitions: list[str],
        *,
        read_legacy_plaintext: Any,
        write_staging: Any,
        read_staging: Any,
        limit: int | None = None,
        target_primary: str = "",
    ) -> dict[str, Any]:
        """Decrypt on host -> upload to isolated target -> SHA-256 verify remote readback; resume safely."""
        journal = self.load_journal()
        if journal["state"] == "switched":
            return {"status": "already_switched", "journal": journal}
        journal["state"] = "in_progress"
        journal["legacy_preserved"] = True
        if target_primary:
            journal["target_primary"] = target_primary
        for pid in partitions:
            journal["partitions"].setdefault(
                pid, {"status": "pending", "sha256": "", "size": 0, "error": ""}
            )
        self._save_journal(journal)

        processed = 0
        for pid in partitions:
            entry = journal["partitions"][pid]
            if entry["status"] == "staged_verified":
                try:
                    existing_remote = read_staging(pid)
                    if (
                        isinstance(existing_remote, (bytes, bytearray))
                        and len(existing_remote) == int(entry.get("size", -1))
                        and sha256(existing_remote).hexdigest() == entry.get("sha256")
                    ):
                        continue
                except Exception:
                    pass
                entry["status"] = "pending"
                entry["error"] = ""
            if limit is not None and processed >= limit:
                break
            try:
                plaintext = read_legacy_plaintext(pid)
                check(isinstance(plaintext, (bytes, bytearray)), "migration_read")
                expected_sha = sha256(plaintext).hexdigest()
                write_staging(pid, bytes(plaintext))
                readback = read_staging(pid)
                check(
                    isinstance(readback, (bytes, bytearray))
                    and len(readback) == len(plaintext)
                    and sha256(readback).hexdigest() == expected_sha,
                    "migration_verify",
                )
                entry.update(
                    status="staged_verified",
                    sha256=expected_sha,
                    size=len(plaintext),
                    error="",
                )
                processed += 1
                self._save_journal(journal)
            except Exception as exc:
                entry["status"] = "failed"
                entry["error"] = str(exc) or type(exc).__name__
                journal["state"] = "failed_rollback_ready"
                journal["remote_uploaded"] = False
                journal["remote_readback_verified"] = False
                self._save_journal(journal)
                return {
                    "status": "failed",
                    "failed_partition": pid,
                    "ciphertext_preserved": True,
                    "remote_uploaded": False,
                    "remote_readback_verified": False,
                    "journal": journal,
                }

        all_verified = all(
            journal["partitions"].get(pid, {}).get("status") == "staged_verified"
            for pid in partitions
        )
        journal["state"] = "ready_to_switch" if all_verified else "in_progress"
        journal["remote_uploaded"] = all_verified
        self._save_journal(journal)
        return {
            "status": journal["state"],
            "processed": processed,
            "verified_count": sum(
                1 for p in journal["partitions"].values() if p["status"] == "staged_verified"
            ),
            "total": len(partitions),
            "ciphertext_preserved": True,
            "remote_uploaded": all_verified,
            "remote_readback_verified": False,
            "journal": journal,
        }

    def commit_switch(
        self,
        *,
        read_staging: Any,
        switch_target: Any,
        verify_finance_reader: Any = None,
        verify_research_reader: Any = None,
        verify_remote_manifest: Any = None,
        target_primary: str = "",
    ) -> dict[str, Any]:
        """Re-verify every target partition & manifest (Finance + keyless research readers) before switching."""
        journal = self.load_journal()
        parts = journal["partitions"]
        if not parts or any(p["status"] != "staged_verified" for p in parts.values()):
            raise Refused("migration_incomplete")
        manifest_partitions: dict[str, dict[str, Any]] = {}
        for pid, entry in sorted(parts.items()):
            manifest_partitions[pid] = {
                "sha256": entry["sha256"],
                "size": entry["size"],
                "state": "verified",
            }
        if verify_remote_manifest is not None:
            try:
                manifest_ok = bool(verify_remote_manifest(manifest_partitions))
            except Exception:
                manifest_ok = False
            if not manifest_ok:
                for entry in parts.values():
                    entry["status"] = "pending"
                    entry["error"] = "remote_manifest_verify_failed"
                journal["state"] = "failed_rollback_ready"
                journal["remote_uploaded"] = False
                journal["remote_readback_verified"] = False
                self._save_journal(journal)
                raise Refused("migration_verify")

        for pid, entry in sorted(parts.items()):
            try:
                data = read_staging(pid)
            except Exception:
                data = None
            if (
                not isinstance(data, (bytes, bytearray))
                or len(data) != int(entry["size"])
                or sha256(data).hexdigest() != entry["sha256"]
            ):
                entry["status"] = "failed"
                entry["error"] = "pre_switch_verify_failed"
                journal["state"] = "failed_rollback_ready"
                journal["remote_readback_verified"] = False
                self._save_journal(journal)
                raise Refused("migration_verify")
            if verify_finance_reader is not None:
                try:
                    fin_ok = bool(verify_finance_reader(pid, bytes(data)))
                except Exception:
                    fin_ok = False
                if not fin_ok:
                    entry["status"] = "failed"
                    entry["error"] = "finance_reader_verify_failed"
                    journal["state"] = "failed_rollback_ready"
                    journal["remote_readback_verified"] = False
                    self._save_journal(journal)
                    raise Refused("migration_verify")
            if verify_research_reader is not None:
                try:
                    res_ok = bool(verify_research_reader(pid, bytes(data)))
                except Exception:
                    res_ok = False
                if not res_ok:
                    entry["status"] = "failed"
                    entry["error"] = "research_reader_verify_failed"
                    journal["state"] = "failed_rollback_ready"
                    journal["remote_readback_verified"] = False
                    self._save_journal(journal)
                    raise Refused("migration_verify")
        switch_target(manifest_partitions)
        journal["state"] = "switched"
        journal["switched_at_ns"] = time.time_ns()
        journal["legacy_preserved"] = True
        journal["remote_uploaded"] = True
        journal["remote_readback_verified"] = True
        if target_primary:
            journal["target_primary"] = target_primary
        journal["finance_reader_verified"] = verify_finance_reader is not None
        journal["research_reader_verified"] = verify_research_reader is not None
        self._save_journal(journal)
        return {
            "status": "switched",
            "partitions": len(manifest_partitions),
            "ciphertext_preserved": True,
            "remote_uploaded": True,
            "remote_readback_verified": True,
            "target_primary": journal.get("target_primary", ""),
            "finance_reader_verified": journal["finance_reader_verified"],
            "research_reader_verified": journal["research_reader_verified"],
        }

    def rollback(self) -> dict[str, Any]:
        """Roll back to original ciphertext without touching or deleting encrypted originals."""
        journal = self.load_journal()
        journal["state"] = "rolled_back"
        journal["legacy_preserved"] = True
        self._save_journal(journal)
        return {
            "status": "rolled_back",
            "ciphertext_preserved": True,
            "journal": journal,
        }


def verify_plaintext_history_store(store_dir: Path) -> dict[str, Any]:
    """Offline research/Colab verification of plaintext data/history without host or keys."""
    manifest_path = store_dir / "manifest.v1.json"
    if not manifest_path.is_file():
        return {
            "verified": False,
            "reason": "manifest_missing",
            "tampered": [],
            "missing": [],
            "partitions": {},
        }
    manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    parts = manifest.get("partitions", {})
    tampered: list[str] = []
    missing: list[str] = []
    verified_parts: dict[str, dict[str, Any]] = {}
    for rel_path, expected in sorted(parts.items()):
        target = (store_dir / rel_path).resolve()
        if not target.is_relative_to(store_dir.resolve()) or not target.is_file():
            missing.append(rel_path)
            continue
        raw = target.read_bytes()
        actual_sha = sha256(raw).hexdigest()
        expected_size = expected.get("size")
        size_bad = expected_size is not None and len(raw) != int(expected_size)
        if actual_sha != expected.get("sha256") or size_bad:
            tampered.append(rel_path)
        else:
            verified_parts[rel_path] = {
                "sha256": actual_sha,
                "size": len(raw),
                "state": "recoverable",
            }
    return {
        "verified": not tampered and not missing and bool(verified_parts),
        "reason": "ok"
        if (not tampered and not missing and verified_parts)
        else "checksum_mismatch",
        "version": manifest.get("version", ""),
        "tampered": tampered,
        "missing": missing,
        "partitions": verified_parts,
    }


def rebuild_research_snapshot_from_plaintext(
    history_dir: Path,
    snapshot_dir: Path,
    *,
    transform_rule: str = "identity-v1",
) -> dict[str, Any]:
    """Rebuild a traceable derived research snapshot directly from plaintext Drive history."""
    check_res = verify_plaintext_history_store(history_dir)
    if not check_res["verified"]:
        raise Refused(
            "history_unverified",
            details=[
                dict(
                    field="history",
                    reason=f"明文历史校验失败：{check_res['reason']}（tampered={check_res['tampered']}, missing={check_res['missing']}）",
                )
            ],
        )
    snapshot_dir.mkdir(parents=True, exist_ok=True)
    derived_parts: dict[str, dict[str, Any]] = {}
    for rel_path, info in sorted(check_res["partitions"].items()):
        src = history_dir / rel_path
        dst = snapshot_dir / rel_path
        dst.parent.mkdir(parents=True, exist_ok=True)
        payload = src.read_bytes()
        dst.write_bytes(payload)
        derived_parts[rel_path] = {
            "source_partition": rel_path,
            "source_sha256": info["sha256"],
            "snapshot_sha256": sha256(payload).hexdigest(),
        }
    provenance = {
        "schema": "derived-research-snapshot.v1",
        "source_version": check_res["version"],
        "transform_rule": transform_rule,
        "requires_archive_key": False,
        "partitions": derived_parts,
    }
    (snapshot_dir / "snapshot-provenance.v1.json").write_bytes(_encode(provenance))
    return provenance


def resolve_strategy_trade_targets(
    bindings: list[dict[str, Any]],
    strategy_specs: dict[str, dict[str, Any]],
    contract_resolver: dict[str, list[int]] | Any | None = None,
    *,
    canonical_symbols: dict[str, str] | None = None,
) -> dict[str, Any]:
    """Derive tradable targets vs reference-only inputs strictly from bound strategy versions.

    - Adding symbols to market data collection NEVER expands trade_targets.
    - Reference inputs (e.g. VIX) NEVER enter trade_targets.
    - Unresolved or ambiguous contracts block new orders for that target with explicit reason.
    """
    trade_map: dict[str, dict[str, Any]] = {}
    ref_map: dict[str, dict[str, Any]] = {}

    def lookup_contracts(symbol: str) -> list[int]:
        if contract_resolver is None:
            return []
        if callable(contract_resolver):
            found = contract_resolver(symbol)
            if isinstance(found, (list, tuple)):
                return [int(x) for x in found if isinstance(x, int) and 0 < x < 2**31 - 1]
            return []
        if isinstance(contract_resolver, dict):
            val = contract_resolver.get(symbol, [])
            if isinstance(val, int) and 0 < val < 2**31 - 1:
                return [val]
            if isinstance(val, (list, tuple)):
                return [int(x) for x in val if isinstance(x, int) and 0 < x < 2**31 - 1]
        return []

    for binding in bindings:
        strategy_id = binding.get("strategy_id") or binding.get("plan")
        strategy_version = binding.get("strategy_version") or binding.get("version") or ""
        strategy_digest = binding.get("strategy_digest") or binding.get("digest") or ""
        switch_state = binding.get("switch_state") or binding.get("switch") or "steady"
        if not strategy_id or switch_state == "unbound":
            continue
        spec_key = f"{strategy_id}@{strategy_version}" if strategy_version else str(strategy_id)
        spec = (
            strategy_specs.get(strategy_digest)
            or strategy_specs.get(spec_key)
            or strategy_specs.get(str(strategy_id))
        )
        if not isinstance(spec, dict):
            continue
        raw_inst = spec.get("instruments")
        instruments: dict[str, Any] = raw_inst if isinstance(raw_inst, dict) else spec
        raw_targets: list[str] = []
        tt_val = instruments.get("trade_targets")
        if isinstance(tt_val, list):
            raw_targets.extend(str(s).strip().upper() for s in tt_val if s)
        target_val = instruments.get("target") or instruments.get("instrument_id")
        if isinstance(target_val, str) and target_val.strip():
            raw_targets.append(target_val.strip().upper())
        raw_refs: list[str] = []
        for ref_key in ("reference_inputs", "references"):
            rv = instruments.get(ref_key)
            if isinstance(rv, list):
                raw_refs.extend(str(s).strip().upper() for s in rv if s)

        prov = {
            "sub_account_id": str(binding.get("sub_account_id") or binding.get("id") or ""),
            "strategy_id": str(strategy_id),
            "strategy_version": str(strategy_version),
            "strategy_digest": str(strategy_digest),
            "binding_revision": binding.get("binding_revision")
            or binding.get("bindingRevision")
            or 0,
        }
        for sym in dict.fromkeys(raw_targets):
            entry = trade_map.setdefault(
                sym,
                {
                    "symbol": sym,
                    "role": "trade_target",
                    "strategies": [],
                },
            )
            entry["strategies"].append(prov)
        for sym in dict.fromkeys(raw_refs):
            entry = ref_map.setdefault(
                sym,
                {
                    "symbol": sym,
                    "role": "reference_input",
                    "strategies": [],
                },
            )
            entry["strategies"].append(prov)

    trade_targets: list[dict[str, Any]] = []
    blocked_targets: list[dict[str, Any]] = []
    for sym in sorted(trade_map):
        item = trade_map[sym]
        matches = sorted(set(lookup_contracts(sym)))
        route_sym = canonical_symbols.get(sym, sym) if isinstance(canonical_symbols, dict) else sym
        if len(matches) == 1:
            resolved = {
                **item,
                "route_symbol": route_sym,
                "con_id": matches[0],
                "status": "resolved",
                "order_allowed": True,
                "block_reason": "",
            }
        elif len(matches) == 0:
            resolved = {
                **item,
                "route_symbol": route_sym,
                "con_id": None,
                "status": "unresolved",
                "order_allowed": False,
                "block_reason": "contract_unresolved",
            }
            blocked_targets.append(resolved)
        else:
            resolved = {
                **item,
                "route_symbol": route_sym,
                "con_id": None,
                "candidate_con_ids": matches,
                "status": "ambiguous",
                "order_allowed": False,
                "block_reason": "contract_ambiguous",
            }
            blocked_targets.append(resolved)
        trade_targets.append(resolved)

    reference_inputs = [ref_map[sym] for sym in sorted(ref_map)]
    return {
        "trade_targets": trade_targets,
        "trade_target_symbols": [t["symbol"] for t in trade_targets],
        "reference_inputs": reference_inputs,
        "reference_input_symbols": [r["symbol"] for r in reference_inputs],
        "blocked_targets": blocked_targets,
        "has_blocked_targets": bool(blocked_targets),
        "manual_whitelist_required": False,
        "manual_conid_import_required": False,
    }


def setup_folder_id(drive_path: Path) -> str:
    return folder_id(read(drive_path)).decode().split(" = ")[1]
