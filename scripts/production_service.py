"""Small process owner for a production console. All durable work lives in Finance."""

from configparser import ConfigParser
from contextlib import closing, suppress
from hashlib import sha256
import json
import os
from pathlib import Path
import signal
import sqlite3
import socket
import stat
import subprocess
import sys
import tempfile
import threading
import time

from host_config import Refused, check, decode, drive_write_blocked, private_dir, read, write
from host_drive import folder_id
from ibkr_config import load_ibkr
import production_backfill as health
from production_backfill import Backfill, LIFETIME
from production_jobs import colab_environment, has_coordinator
import production_catalog as catalog
import production_market as market
import production_policy as policy
import production_macro
import production_references as references
import production_intent as intent
from production_status import _connect_readonly, observe, query


def dispatch_backlog(ledger, cfg, run, now_ns):
    """Count only due work in the enabled acquisition scope."""
    count = 0
    if cfg["theta"] != "off" and (ledger / "options-v1.sqlite").is_file():
        with closing(_connect_readonly(ledger / "options-v1.sqlite")) as db:
            count += db.execute(
                "SELECT count(*) FROM work WHERE state IN ('waiting','retry') AND next_ns<=?",
                (now_ns,),
            ).fetchone()[0]
    if cfg["ib"] and (ledger / "minutes-v1.sqlite").is_file():
        with closing(_connect_readonly(ledger / "minutes-v1.sqlite")) as db:
            cols = {r[1] for r in db.execute("PRAGMA table_info(jobs)")}
            timer, tick = (
                ("due_ms", now_ns // 1_000_000) if "due_ms" in cols else ("retry_ns", now_ns)
            )
            query = f"SELECT count(*) FROM jobs WHERE source='ibkr' AND state IN ('waiting','retry') AND {timer}<=?"
            params = [tick]
            if cfg["references_only"]:
                if (
                    (ledger / "contracts.sqlite").is_file()
                    and (ledger / "intent-v1.sqlite").exists()
                    and (run.parent.parent / "secrets/production/intent.json").is_file()
                ):
                    with closing(_connect_readonly(ledger / "contracts.sqlite")) as catalog:
                        row = catalog.execute(
                            "SELECT body FROM market_head JOIN market_outbox USING(generation)"
                        ).fetchone()
                    plan = decode(row[0]) if row else None
                    scope = (
                        [entry["name"] for entry in plan["history"] if entry["ends_ns"] > now_ns]
                        if plan and plan["expires"] > now_ns
                        else []
                    )
                else:
                    contracts = decode(read(run / "vx.json")) if cfg["vx"] else {}
                    _, scope = references.plan(cfg, contracts)
                if not scope:
                    return count
                query += (
                    " AND asset IN ('index','future') AND symbol IN ("
                    + ",".join("?" for _ in scope)
                    + ")"
                )
                params.extend(scope)
            count += db.execute(query, params).fetchone()[0]
    return count


RETRY = 60
# Allow Finance to reconcile and release a hosted runtime after SIGTERM.
# This stays below the host-setup service manager's 120 second limit.
RELEASE_GRACE = 100


def listening(port):
    try:
        with socket.create_connection(("127.0.0.1", port), timeout=0.2):
            return True
    except OSError:
        return False


def signal_group(child, sig):
    if child.poll() is None:
        with suppress(ProcessLookupError):
            os.killpg(child.pid, sig)


class Job:
    def __init__(self, name):
        self.name = name
        self.process = None
        self.next = 0
        self.success = False
        self.failed = False
        self.failures = 0
        self.release_by = None

    def retry(self, now, reason):
        self.failed = True
        self.failures += 1
        delay = min(900, RETRY * 2 ** min(4, self.failures - 1))
        self.next = now + delay
        # Keep provider arguments, paths, environment and raw exception text out of journald.
        print("production", self.name, reason, f"retry_in={delay}s", flush=True)
        return "retrying"

    def tick(self, env, cwd, argv, *, interval=None, prepare=None):
        """None for daemons, positive delay for periodic jobs, zero for one pass."""
        now = time.monotonic()
        if self.process is not None:
            status = self.process.poll()
            if status is None:
                return "running" if interval is None else "starting"
            self.process = None
            if status != 0 or interval is None:
                return self.retry(now, f"exit={status}")
            self.failed = False
            self.failures = 0
            self.success = True
            self.next = now + interval if interval else float("inf")
        if now < self.next:
            return "retrying" if self.failed else "running"
        try:
            if prepare:
                prepare()
            self.process = subprocess.Popen(
                argv,
                cwd=cwd,
                env=env,
                start_new_session=True,
                stdin=subprocess.DEVNULL,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
            )
        except (OSError, ValueError):
            return self.retry(now, "start_failed")
        return "starting"


class Production:
    def __init__(self, console):
        self.app = console
        self.root = console.root
        self.config = console.config
        self.release = console.strategy.release
        self.scripts = self.release / "fertile/scripts"
        self.bin = self.release / "finance/scripts"
        self.data = self.root / "data"
        self.ledger = private_dir(self.data / "market-radar")
        self.run = private_dir(self.root / "run/production")
        self.intent = None
        self.intent_boot_problem = None
        try:
            if intent.release_policy(self.release):
                self.intent = intent.Intent(self.config, self.release)
            elif os.path.lexists(self.ledger / "intent-v1.sqlite"):
                self.intent_boot_problem = "ib_version"
        except intent.INVALID:
            self.intent_boot_problem = "intent_digest"
        self.intent_problem = self.intent_boot_problem
        self.managed_references = bool(self.intent_problem)
        self.backfill = Backfill(self.run)
        self.unified = health.supported(self.release)
        self.research_pending = True
        self.research_invalid = False
        self.research_stopping = False
        self.paused = self.run / "gateway.paused"
        self.env = dict(
            console.strategy.env,
            FERTILE_MARKET_SOURCE="ib",
            FERTILE_DATA_ROOT=str(self.data),
            FERTILE_RESEARCH_ROOT=str(self.data / "research"),
        )
        self.env.pop("FINANCE_BACKFILL_HEALTH", None)
        self.env.pop("FINANCE_REFERENCE_DB", None)
        self.env.pop("FINANCE_CONTRACT_DB", None)
        check(
            read(self.config.directory / "production.enabled") == b"production-v1\n", "production"
        )
        # A manually enabled Finance owner is authoritative during migration.
        # Never point a second collector at its journals, Terminal or Gateway.
        self.manual = any(
            console.strategy.settings.get(flag) == "1"
            for flag in ("FERTILE_ENABLE_MARKET_RADAR", "FERTILE_ENABLE_OPTION_HISTORY")
        )
        # The operator opts in by provisioning an isolated source journal.
        # An absent or unsafe destination must not affect acquisition.
        self.env.pop("FINANCE_SOURCE_OBSERVATIONS", None)
        sources = self.data / "private-diagnostics/sources"
        with suppress(OSError, ValueError, RuntimeError):
            if sources.is_dir() and sources.resolve() == sources:
                for path in (sources.parent, sources):
                    info = path.stat()
                    check(info.st_uid == os.getuid() and stat.S_IMODE(info.st_mode) == 0o700)
                self.env["FINANCE_SOURCE_OBSERVATIONS"] = str(sources)
        self.gateway_due = 0
        self.gateway_status = "unconfigured"
        self.gateway_observed = 0
        self.gateway_installed = False
        self.jobs = {}
        self.shutdown = threading.Event()
        self.dirty = threading.Event()
        self.thread = threading.Thread(target=self.loop, name="production", daemon=True)
        self.generation = None
        self.cfg: dict = {}
        self.last_radar = None
        self.source_states = {}
        self.market_day = None
        self.refresh = 0
        self.detail: dict = {}
        self.errors = set()

    def summary(self):
        if self.manual:
            if self.unified:
                return {"manual": True, "history": self.history_status()}
            return {"manual": True}
        try:
            result: dict = policy.summary(self.config)
            if policy.data_exchange(result):
                from production_market_requests import summary

                result["market_requests_status"] = summary(self.run)
            result["source_states"] = dict(self.source_states)
            if result.get("databento") and "symbols_known" in self.detail:
                result["databento_status"] = dict(
                    symbols=self.detail["symbols"] if self.detail["symbols_known"] else None,
                    coverage=next(
                        (r for r in self.detail["coverage"] if r["product"] == "databento"), None
                    ),
                )
            if result.get("eq_official"):
                with suppress(ValueError, OSError, KeyError):
                    head = decode(read(self.data / "universe/head.json"))
                    result["listing_status"] = {
                        k: head[k]
                        for k in (
                            "day",
                            "known",
                            "pending",
                            "unresolved",
                            "conflicts",
                            "missing",
                            "cloud",
                        )
                    }
            if result.get("macro_source"):
                with suppress(ValueError, OSError, KeyError):
                    macro_status = decode(read(self.run / "macro-import-status.json"))
                    if macro_status.get("schema") == "macro-import-status.v1":
                        result["macro_import_status"] = {
                            k: macro_status[k]
                            for k in (
                                "checked_at",
                                "mode",
                                "layout",
                                "root_notice",
                                "state",
                                "sources",
                                "anomalies",
                            )
                        }
            if self.unified:
                result["history"] = self.history_status()
            if not self.config.production.exists():
                for key, value in self.existing_licenses():
                    result[key] = value
            worker = self.release / "finance/python/fertile_finance/runtime/account_execution.py"
            result["worker_version"] = (
                "present" if worker.is_file() and not worker.is_symlink() else "worker_version"
            )
            problem = self.intent_problem
            try:
                result["market_intent"] = (
                    self.intent.status()
                    if self.intent
                    else {"mode": "unsupported", "reason": problem or "ib_version"}
                )
            except intent.INVALID:
                problem = "intent_digest"
                result["market_intent"] = {"mode": "unsupported", "reason": problem}
            # Before migration an operator can still select the index and VX
            # feeds of the older package. Dated lists are never editable here.
            result["initial_indexes"] = (
                []
                if problem or result["market_intent"].get("active") or result.get("ib_futures")
                else [name for name in references.INDEXES if name != "XSP"]
            )
            if self.intent:
                from production_approvals import status

                result["market_permissions"] = status(self.config, policy.current(self.config))
                if not problem:
                    with suppress(*intent.INVALID):
                        result["reference_status"] = intent.current_report(self, result)
                if self.config.directory.joinpath("contract-archive.json").is_file() and result.get(
                    "research_snapshot"
                ):
                    with suppress(OSError, ValueError, KeyError):
                        proof = decode(read(self.run / "contract-status.json"))
                        from production_contracts import binding

                        if (
                            0 <= time.time_ns() - proof["at"] < 3600 * 10**9
                            and proof.get("binding") == binding(self.config)
                            and result["market_permissions"].get("archive") == "stored"
                        ):
                            result["contract_status"] = {
                                "at": proof["at"],
                                "datasets": proof["datasets"],
                            }
            if result["ib"] and (
                self.managed_references or problem or result["market_intent"].get("active")
            ):
                report = result.get("reference_status") or {}
                result["ib_usage"] = report.get("counts", {}).get("requested", 0)
                if report.get("stale", True):
                    result["ib_problem"] = problem or "intent_evidence"
                result["ib_report"] = references.report(
                    self.ledger / "minutes-v1.sqlite",
                    report.get("target_names", []),
                    references.market_day(),
                )
            elif result["ib"]:
                try:
                    generated = self.run / "vx.json"
                    contracts = (
                        decode(read(generated)) if result["vx"] and generated.exists() else {}
                    )
                    core, history = references.plan(result, contracts)
                    result["ib_usage"] = len(core)
                    result["ib_report"] = references.report(
                        self.ledger / "minutes-v1.sqlite", list(history), references.market_day()
                    )
                    if not self.supports_references(result):
                        result["ib_problem"] = "ib_version"
                    elif result["vx"] and not contracts:
                        result["ib_problem"] = "ib_pending"
                except Refused as error:
                    result["ib_problem"] = str(error)
            result["equity_plan"] = market.equity_collection_plan(
                result,
                ledger=None,
                legacy_tick_notices=result.get("legacy_history_tick_notices"),
            )
            cat_db = self.data / "universe/catalog-v1.sqlite"
            if cat_db.is_file():
                with suppress(OSError, ValueError, sqlite3.Error, Refused):
                    result["equity_catalog"] = catalog.UnifiedEquityCatalog(self.root).summary()
            if "equity_catalog" not in result:
                result["equity_catalog"] = {
                    "active_count": 0,
                    "delisted_count": 0,
                    "pending_sync_count": 0,
                    "synced_count": 0,
                    "total_count": 0,
                    "last_sync_ns": 0,
                    "last_sync_at": "",
                    "restore_state": "uninitialized",
                    "last_error": "",
                    "remote_revision": "",
                    "active_symbols": [],
                    "delisted_symbols": [],
                    "symbols": [],
                }
            layout_path = self.run / "drive-layout.json"
            if layout_path.is_file():
                with suppress(OSError, ValueError):
                    result["drive_layout"] = decode(read(layout_path, 2 * 1024 * 1024))
            else:
                result["drive_layout"] = None
            mig_path = self.run / "plaintext-migration.json"
            if mig_path.is_file():
                with suppress(OSError, ValueError):
                    mig_state = decode(read(mig_path, 4 * 1024 * 1024))
            else:
                mig_state = {
                    "schema": "plaintext-migration.v1",
                    "state": "idle",
                    "legacy_preserved": True,
                    "partitions": {},
                }
            drive_ok = self.app.drive.path.exists()
            archive_state = self.source_states.get("archive") or (
                result.get("history", {}).get("state")
                if isinstance(result.get("history"), dict)
                else ""
            )
            if not drive_ok or not policy.remote_enabled(result):
                store_state = "not_uploaded"
            elif archive_state in ("running", "ok", "ready"):
                store_state = "recoverable"
            else:
                store_state = "uploaded"
            enc_mode = policy.effective_history_encryption(self.config, policy.current(self.config))
            cov_by_product = {
                row.get("product"): row
                for row in (self.detail.get("coverage") or [])
                if isinstance(row, dict)
            }
            raw_history = result.get("history")
            history_map: dict = raw_history if isinstance(raw_history, dict) else {}
            remote_bound = bool(drive_ok or result.get("remote"))

            def _source_storage(
                source_id: str,
                label: str,
                enabled: bool,
                archive_enabled: bool,
                cov_key: str,
                hist_key: str,
            ) -> dict:
                cov = cov_by_product.get(cov_key) or {}
                raw_hist = history_map.get(hist_key)
                hist: dict = raw_hist if isinstance(raw_hist, dict) else {}
                archived_count = int(cov.get("archived") or 0)
                completed_count = int(hist.get("completed") or 0)
                if not enabled:
                    sync_state = "collection_disabled"
                    backup_state = "collection_disabled"
                    detail = "未启用该来源采集，主盘同步与备份未运行（已有远端数据保留）"
                elif not archive_enabled:
                    sync_state = "archive_disabled"
                    backup_state = "archive_disabled"
                    detail = "已启用采集，但未开启 Drive 明文归档至主盘与副本"
                elif not drive_ok:
                    sync_state = "remote_unbound"
                    backup_state = "remote_unbound"
                    detail = "已开启归档，但尚未连接 Drive 主盘"
                elif store_state == "recoverable" and (archived_count > 0 or completed_count > 0):
                    sync_state = "verified"
                    backup_state = "recoverable"
                    detail = (
                        f"已同步至 Drive 主盘（已归档 {archived_count} 个分区，可离线校验恢复）"
                    )
                elif archive_state in ("running", "ok", "ready"):
                    sync_state = "syncing"
                    backup_state = "ready"
                    detail = "已绑定主盘目录，等待新分区完成归档与回读校验"
                else:
                    sync_state = "uploaded" if archived_count > 0 else "pending"
                    backup_state = "pending"
                    detail = "已绑定主盘，等待后台归档任务同步并回读校验"
                return {
                    "source": source_id,
                    "label": label,
                    "collection_enabled": enabled,
                    "archive_enabled": archive_enabled,
                    "sync_state": sync_state,
                    "backup_state": backup_state,
                    "archived": archived_count,
                    "detail": detail,
                }

            result["storage_status"] = {
                "encryption": "legacy_encrypted" if enc_mode == "legacy_crypt" else "plaintext",
                "legacy_encrypted": enc_mode == "legacy_crypt",
                "migration_required": enc_mode == "legacy_crypt",
                "history_path": "data/history",
                "state": store_state,
                "cross_device_gate_removed": True,
                "hosted_colab_gate_removed": True,
                "migration": mig_state,
                "cache_budget_gib": result.get("budget_gib", 32),
                "cache_budget_scope": "reclaimable_disk_cache",
                "remote_bound": remote_bound,
                "backup_bound": remote_bound,
                "sources": [
                    _source_storage(
                        "databento",
                        "Databento",
                        bool(result.get("databento")),
                        bool(result.get("databento")),
                        "databento",
                        "databento",
                    ),
                    _source_storage(
                        "ibkr",
                        "IBKR",
                        bool(result.get("ib")),
                        policy.effective_archive_ib(result),
                        "ibkr",
                        "ibkr",
                    ),
                    _source_storage(
                        "thetadata",
                        "ThetaData",
                        result.get("theta", "off") != "off",
                        policy.effective_archive_theta(result),
                        "theta",
                        "thetadata",
                    ),
                ],
            }
            result["default_query_window"] = market.last_completed_trading_day()
            indi_count = 0
            futures_count = 0
            roll_overlap = 0
            ref_status = result.get("reference_status") or {}
            indi_enabled, futures_enabled = policy.effective_ib_classes(result)
            if isinstance(ref_status, dict) and ref_status.get("targets"):
                fut_by_root: dict[str, int] = {}
                for row in ref_status.get("targets", []):
                    if not isinstance(row, dict):
                        continue
                    asset = row.get("asset") or row.get("kind") or ""
                    if asset == "index":
                        if indi_enabled:
                            indi_count += 1
                    elif asset == "future":
                        if futures_enabled:
                            futures_count += 1
                            root_sym = str(
                                row.get("root") or str(row.get("name", "")).partition("-")[0]
                            )
                            if root_sym:
                                fut_by_root[root_sym] = fut_by_root.get(root_sym, 0) + 1
                roll_overlap = sum(max(0, cnt - 1) for cnt in fut_by_root.values())
            elif result.get("ib"):
                if indi_enabled:
                    indi_count = len(result.get("indexes") or [])
                if futures_enabled:
                    futures_count = len(result.get("ib_futures") or []) + (
                        2 if result.get("vx") else 0
                    )
                    roll_overlap = 1 if result.get("vx") else 0
            result["ibkr_shared_budget"] = policy.ibkr_shared_budget(
                result,
                indi_count=indi_count,
                futures_count=futures_count,
                roll_overlap=roll_overlap,
            )
            mi = result.get("market_intent") or {}
            if not drive_ok:
                drive_track = {
                    "state": "unconfigured",
                    "detail": "尚未连接 Google Drive",
                    "next_step": "请先在「账户与凭据」中连接指向 fertile/ 的 rclone 配置。",
                }
            elif mi.get("sync_state") == "failed":
                drive_track = {
                    "state": "failed",
                    "detail": mi.get("sync_error") or "Drive 同步失败",
                    "next_step": "请检查网络与 rclone 权限后重新点击「从 Drive 读取并预览」。",
                }
            elif result["drive_layout"] and result["drive_layout"].get("layout_mode") in (
                "permission_denied",
                "read_failed",
            ):
                drive_track = {
                    "state": "failed",
                    "detail": result["drive_layout"]["layout_mode"],
                    "next_step": "请检查 Drive 根目录读写权限或网络连通性。",
                }
            elif (
                mi.get("preview")
                or mi.get("active")
                or result["equity_catalog"]["last_sync_ns"] > 0
            ):
                drive_track = {
                    "state": "synced",
                    "detail": "Drive 连接正常，目录已读取",
                    "next_step": "",
                }
            else:
                drive_track = {
                    "state": "ready",
                    "detail": "已连接 Drive，尚未读取清单",
                    "next_step": "点击「从 Drive 读取并预览」拉取最新清单。",
                }
            if mi.get("active"):
                act_val = mi["active"]
                effective_track = {
                    "state": "active",
                    "generation": act_val
                    if isinstance(act_val, str)
                    else act_val.get("generation", ""),
                    "detail": "统一标的清单已生效",
                    "next_step": "若 Drive 文件已更新，可重新读取并预览变更。"
                    if not mi.get("preview")
                    else "检测到新候选预览，请核对后点击「确认应用变更」。",
                }
            elif mi.get("preview"):
                prev_val = mi["preview"]
                effective_track = {
                    "state": "preview_pending",
                    "generation": prev_val
                    if isinstance(prev_val, str)
                    else prev_val.get("generation", ""),
                    "detail": "已读取候选清单，尚未应用生效",
                    "next_step": "核对预览内容与接管范围后点击「确认应用变更」。",
                }
            else:
                effective_track = {
                    "state": "uninitialized",
                    "generation": "",
                    "detail": "尚未应用 Drive 清单",
                    "next_step": "点击「从 Drive 读取并预览」查看候选清单并确认应用。",
                }
            active_collect_states = {
                k: v for k, v in self.source_states.items() if v not in ("unconfigured", "disabled")
            }
            if not active_collect_states:
                collect_track = {
                    "state": "idle",
                    "detail": "尚未启用实时或历史采集来源",
                    "next_step": "在下方四类资产中选择数据源并保存设置。",
                }
            elif any(v == "attention" for v in active_collect_states.values()):
                collect_track = {
                    "state": "attention",
                    "detail": "部分数据源需要处理",
                    "next_step": "请检查对应数据源的凭据、Gateway/Terminal 状态或错误详情。",
                }
            elif all(v == "running" for v in active_collect_states.values()):
                collect_track = {
                    "state": "running",
                    "detail": "已启用的数据源均在采集中",
                    "next_step": "",
                }
            else:
                collect_track = {
                    "state": "waiting",
                    "detail": "数据源正在启动或等待就绪",
                    "next_step": "等待本地组件就绪或检查上游连接状态。",
                }
            ib_rep = result.get("ib_report") or []
            if not result.get("ib"):
                receipt_track = {
                    "state": "not_applicable",
                    "detail": "未启用 IBKR 订阅",
                    "next_step": "",
                }
            elif result.get("ib_problem"):
                receipt_track = {
                    "state": "failed",
                    "detail": f"订阅未就绪（{result['ib_problem']}）",
                    "next_step": "请先解决 IBKR 通道、版本或清单问题后再核验回执。",
                }
            elif isinstance(ib_rep, list) and ib_rep:
                if any(
                    isinstance(r, dict)
                    and r.get("status") in ("no_permission", "missing_permission", "denied")
                    for r in ib_rep
                ):
                    receipt_track = {
                        "state": "missing_permission",
                        "detail": "部分标的缺少 IBKR 行情权限",
                        "next_step": "请在 IBKR 账户管理页核对对应交易所行情订阅。",
                    }
                elif any(
                    isinstance(r, dict) and r.get("status") in ("ok", "stored", "ingested", "ready")
                    for r in ib_rep
                ):
                    receipt_track = {
                        "state": "verified",
                        "detail": "已收到行情订阅回执并入库",
                        "next_step": "",
                    }
                else:
                    receipt_track = {
                        "state": "pending_verification",
                        "detail": "待核验（尚未收到确定回执，可能未开市或仍在排队）",
                        "next_step": "若处于非交易时段请等待开市；开市后仍无回执请检查 Gateway 日志与订阅权限。",
                    }
            else:
                receipt_track = {
                    "state": "pending_verification",
                    "detail": "待核验",
                    "next_step": "尚未收到订阅回执；请确认只读通道已就绪并处于可接收时段。",
                }
            result["catalog_tracks"] = {
                "drive_sync": drive_track,
                "catalog_effective": effective_track,
                "market_collection": collect_track,
                "subscription_receipt": receipt_track,
            }
            return result
        except Exception:
            return {"invalid": True}

    def history_status(self):
        return health.status(self.run, self.detail, self.source_states)

    def supports_references(self, cfg):
        # The three-source package introduced this adapter together with the
        # expanded IB contract vocabulary. Never hand new names to a prior owner.
        return (
            not references.requires_new_owner(cfg)
            or (
                self.release / "finance/python/fertile_finance/data_layer/databento_l1.py"
            ).is_file()
        )

    def existing_licenses(self):
        for file, sql, key in (
            ("minutes-v1.sqlite", "SELECT ib_license FROM handoff WHERE id=1", "ib_license"),
            ("options-v1.sqlite", "SELECT license FROM option_owner WHERE id=1", "theta_license"),
            ("tape-v1.sqlite", "SELECT license FROM tape_owner WHERE id=1", "theta_license"),
        ):
            path = self.ledger / file
            if path.exists():
                try:
                    row = query(path, sql)
                except sqlite3.Error:
                    raise ValueError("license") from None
                check(row and policy.TOKEN.fullmatch(row[0]), "license")
                yield key, row[0]

    def check_settings(self, cfg):
        check(not self.manual, "manual_collection")
        cfg = policy.upgrade(cfg)
        policy.validate(cfg)
        previous = policy.current(self.config)
        if previous["key"]:
            check(
                all(cfg[key] == previous[key] for key in ("primary", "key", "password"))
                and (not previous["backup"] or cfg["backup"] == previous["backup"])
                and cfg.get("legacy") == previous.get("legacy"),
                "drive_folder",
            )
        for rkey in ("research_dev", "research_holdout", *policy.DATA_FOLDERS):
            if previous.get(rkey):
                check(cfg.get(rkey) == previous[rkey], "drive_folder")
        if not previous.get("research_dev"):
            policy.check_snapshot_consumer(self.config, cfg)
        if policy.remote_enabled(cfg) or cfg["research_in"]:
            policy.drive_template(self.config, cfg)
        if policy.research_snapshot_enabled(cfg):
            policy.research_drive_profile(self.config, cfg)
        policy.cache_directory(self.config, cfg)
        for key, value in self.existing_licenses():
            if cfg["ib"] if key == "ib_license" else cfg["theta"] != "off":
                check(
                    value == cfg[key],
                    "license",
                    field=key,
                    label="IBKR 许可标识" if key == "ib_license" else "ThetaData 许可标识",
                    reason="已有本地账本必须沿用原许可标识。",
                    suggestion="请恢复原始许可标识后再保存。",
                )

    def check_drive(self, raw):
        cfg = policy.current(self.config)
        excluded = [
            ("root_folder_id = " + cfg[k]).encode()
            for k in (
                "primary",
                "backup",
                "research_dev",
                "research_holdout",
                *policy.RESEARCH_FOLDERS,
                *policy.DATA_FOLDERS,
            )
            if cfg.get(k)
        ]
        if excluded:
            check(folder_id(raw) not in excluded, "drive_folder")

    def start(self):
        settings = self.app.strategy.settings
        legacy_options = (
            settings.get("FERTILE_ENABLE_MARKET_RADAR") == "1"
            and settings.get("FERTILE_ENABLE_OPTION_HISTORY") == "1"
            and settings.get("FERTILE_MARKET_SOURCE", "ib") == "ib"
        )
        if not self.manual or self.unified or legacy_options:
            self.thread.start()

    def request_shutdown(self):
        self.shutdown.set()
        self.changed()

    def close(self):
        self.request_shutdown()
        if self.thread.is_alive():
            self.thread.join(timeout=RELEASE_GRACE + 10)

    def changed(self):
        self.source_states = {}
        self.dirty.set()

    def collect_ib(self):
        if self.manual or not self.config.market_ib.exists():
            return False
        cfg = policy.current(self.config, collection_only=True)
        return cfg["ib"] and (not cfg["references_only"] or market.supported(self.release))

    def pause_gateway(self):
        write(self.paused, b"paused\n")

    def allow_gateway(self):
        self.paused.unlink(missing_ok=True)
        self.gateway_due = 0

    def monitor(self):
        # Called by the console with its strategy/Gateway lock held. Reconnects,
        # 2FA timeouts and user intervention remain the existing Gateway's job.
        gateway = self.app.gateway
        try:
            desired = self.collect_ib() and not self.paused.exists()
            if desired:
                desired = self.supports_references(
                    policy.current(self.config, collection_only=True)
                )
            if not desired:
                if gateway.collection and gateway.processes:
                    gateway.stop_legacy()
                self.gateway_status = "disabled" if self.paused.exists() else "unconfigured"
            elif not self.gateway_installed:
                self.gateway_status = "starting"
            elif not self.config.market_channel and not gateway.processes:
                self.gateway_status = "waiting"
                if time.monotonic() >= self.gateway_due:
                    self.gateway_due = time.monotonic() + 300
                    cfg = gateway.credentials(True)
                    gateway.login(cfg.mode, False, collection=True)
            else:
                channel = self.config.market_channel
                state = gateway.channel_state(channel) if channel else gateway.state()
                self.gateway_status = {
                    "ready": "running",
                    "startup": "starting",
                    "backoff": "retrying",
                    "needs_attention": "attention",
                    "waiting_for_2fa": "waiting",
                }.get(state, "waiting")
        except Exception:
            self.gateway_status = "attention"
        self.gateway_observed = time.monotonic()

    def stop(self, *names):
        children = []
        for name in names:
            job = self.jobs.get(name)
            if not job or job.process is None:
                self.jobs.pop(name, None)
                continue
            try:
                if job.release_by is None:
                    signal_group(job.process, signal.SIGTERM)
                    if name == "drive-colab":
                        job.release_by = time.monotonic() + RELEASE_GRACE
                children.append((name, job.process, job.release_by))
            except OSError:
                if name != "drive-colab":
                    raise
        deadline = time.monotonic() + 16
        for name, child, release_by in sorted(children, key=lambda row: row[2] is not None):
            try:
                # Poll the retiring coordinator between regular collection
                # passes. Only shutdown may wait for its full cleanup window.
                remaining = max(0, (release_by or deadline) - time.monotonic())
                polling = release_by is not None and remaining > 0 and not self.shutdown.is_set()
                try:
                    child.wait(timeout=0 if polling else remaining)
                except subprocess.TimeoutExpired:
                    if polling:
                        continue
                    signal_group(child, signal.SIGKILL)
                    child.wait(timeout=4)
            except (OSError, subprocess.TimeoutExpired):
                if name != "drive-colab":
                    raise
            else:
                self.jobs.pop(name)
        if "drive-colab" in names:
            # Keep ownership on an inconclusive stop. Retry that stop before
            # replacing its private inputs or launching another coordinator.
            self.research_stopping = "drive-colab" in self.jobs
            if (
                self.research_stopping
                and not self.unified
                and not self.cfg.get("market_requests_enabled")
            ):
                self.backfill.reset()

    def job(self, name, argv, interval=None, **kwargs):
        if self.shutdown.is_set():
            return "disabled"
        self.required.add(name)
        job = self.jobs.setdefault(name, Job(name))
        return job.tick(
            kwargs.pop("env", self.env),
            kwargs.pop("cwd", self.root),
            argv,
            interval=interval,
            **kwargs,
        )

    def done(self, name):
        return name in self.jobs and self.jobs[name].success

    def reset_socket(self):
        path = self.run / "radar.sock"
        if os.path.lexists(path):
            info = path.lstat()
            check(stat.S_ISSOCK(info.st_mode) and info.st_uid == os.getuid(), "unsafe")
            with socket.socket(socket.AF_UNIX) as sock:
                sock.settimeout(0.3)
                try:
                    sock.connect(str(path))
                except ConnectionRefusedError:
                    path.unlink()
                else:
                    raise ValueError("radar already active")

    def market_environment(self, cfg):
        env = self.env.copy()
        if self.unified or cfg["drive_colab_enabled"]:
            env["FINANCE_BACKFILL_HEALTH"] = str(self.backfill.path)
        return env

    def radar(self, settings, private, cfg, connection=None):
        if not settings:
            self.last_radar = None
            return "waiting"
        path = private / "radar.json"
        env = dict(self.market_environment(cfg), FINANCE_MARKET_RADAR_FILE=str(path))
        # Only the supervisor owns the EQUS writer, including on a database-only host.
        # A default credential file in the radar directory must not start another writer.
        disabled = private / "no-embedded-equity-writer"
        check(not os.path.lexists(disabled), "unsafe")
        env["FINANCE_DATABENTO_FILE"] = str(disabled)
        if self.intent:
            env["FINANCE_CONTRACT_DB"] = str(self.ledger / "contracts.sqlite")
        if "ib" in settings:
            if self.managed_references:
                env["FINANCE_REFERENCE_DB"] = str(self.ledger / "contracts.sqlite")
            if connection is None or not connection.allowed_account:
                raise ValueError("missing collection account")
            env.update(
                IB_GATEWAY_ADDRESS=connection.address,
                IB_ACCOUNT_MODE=connection.mode,
                IB_ALLOWED_ACCOUNT=connection.allowed_account,
            )
        raw = policy.encode(settings)
        if raw != self.last_radar:
            self.stop("radar")
            policy.save(path, raw)
            self.last_radar = raw
        state = self.job(
            "radar",
            [self.release / "bin/finance-api", "serve-radar", self.run / "radar.sock"],
            env=env,
            prepare=self.reset_socket,
        )
        if state == "running" and not (self.run / "radar.sock").is_socket():
            return "starting"
        return state

    def research(self, cfg, cache, jobs, states):
        # This optional integration has its own failure boundary. A missing
        # release capability, CLI or private file must not stop market writers.
        try:
            if self.research_stopping:
                return "attention"
            if self.research_pending:
                policy.materialize_research(self.config, cfg)
                self.research_pending = False
            if self.research_invalid:
                return "attention"
            if not cfg["drive_colab_enabled"]:
                return "disabled"
            if not has_coordinator(self.release):
                return "waiting"
            try:
                env = colab_environment(self.root, cfg)
            except FileNotFoundError:
                return "unconfigured"
            # Start independently of provider availability so that cleanup and
            # cloud-only requests never wait for an unrelated market source.
            return self.job(
                "drive-colab",
                [*jobs, "drive-colab"],
                env=dict(env, FERTILE_ROOT=str(self.root)),
                cwd=env["HOME"],
            )
        except Exception:
            self.required.discard("drive-colab")
            self.research_pending = True
            if not self.unified and not cfg.get("market_requests_enabled"):
                self.backfill.reset()
            return "attention"

    def sample_history(self, cfg, cache, states, equities):
        # Older releases only consume v1 for Drive and pure data requests.
        if not self.unified and not (
            cfg["drive_colab_enabled"] or cfg.get("market_requests_enabled")
        ):
            return
        ib = (
            (self.unified or policy.effective_archive_ib(cfg))
            and states["ibkr"] == states["gateway"] == "running"
            and 0 <= time.monotonic() - self.gateway_observed < LIFETIME
            and "ibkr" not in self.errors
        )
        theta = (
            (self.unified or policy.effective_archive_theta(cfg))
            and states["terminal"] == states["options"] == "running"
            and "options" not in self.errors
        )
        if not self.unified:
            self.backfill.sample(self.ledger, cache, ibkr=ib, theta=theta)
            return
        current, backlog = health.option_pressure(self.ledger) if theta else (False, False)
        self.backfill.sample(
            self.ledger,
            cache,
            ibkr=ib,
            theta=theta and current,
            databento=equities == "running",
            realtime=not (backlog or self.app.strategy.failure),
        )

    def schedule(self, cfg, private, cache):
        states = {}
        jobs = [self.env["FINANCE_PYTHON"], "-I", "-B", self.scripts / "production_jobs.py"]
        ingest = [self.bin / "finance-ingest", "--data-root", self.data]
        history = private / "history.json"
        for key, installer in (
            ("gateway", "install-ibgateway.sh"),
            ("terminal", "install-theta.sh"),
        ):
            states[key] = self.job("install-" + key, ["/bin/bash", self.scripts / installer], 0)
        self.gateway_installed = self.done("install-gateway")
        if self.gateway_installed:
            states["gateway"] = self.gateway_status
        equities = market.schedule(self, cfg, private)
        old_ib = cfg["ib"] and cfg["references_only"] and not market.supported(self.release)
        ib = cfg["ib"] and self.config.market_ib.exists() and not old_ib
        theta = cfg["theta"] != "off" and self.config.theta.exists()
        if self.done("install-terminal"):
            states["terminal"] = "unconfigured"
            if theta:
                if "terminal" not in self.jobs and (listening(25503) or listening(25520)):
                    states["terminal"] = "attention"
                else:
                    state = self.job("terminal", ["/bin/bash", self.scripts / "theta-terminal.sh"])
                    states["terminal"] = (
                        "waiting" if state == "running" and not listening(25503) else state
                    )

        states["drive"] = "unconfigured"
        if self.app.drive.path.exists():
            states["drive"] = self.job(
                "drive",
                [
                    "/usr/bin/rclone",
                    "--config",
                    self.app.drive.path,
                    "--retries",
                    "1",
                    "--low-level-retries",
                    "1",
                    "--contimeout",
                    "10s",
                    "--timeout",
                    "30s",
                    "lsf",
                    "setup:",
                    "--max-depth",
                    "1",
                    "--dirs-only",
                ],
                300,
            )
        drive_paused = drive_write_blocked(self.config.directory)
        if not drive_paused and (
            cfg.get("databento")
            or (
                self.app.drive.path.exists()
                and (self.data / "universe/catalog-v1.sqlite").is_file()
            )
            or (self.data / "universe/reference_listings").is_dir()
            or (self.data / "universe/definitions.csv").is_file()
        ):
            self.job("catalog-patrol", [*jobs, "catalog-patrol"], 300)
        states["macro"] = "disabled"
        if cfg["macro_source"]:
            states["macro"] = self.job("macro", [*jobs, "macro"], 300)
            if states["macro"] == "running":
                with suppress(OSError, ValueError, KeyError):
                    import_status = decode(read(self.run / "macro-import-status.json"))
                    if import_status.get("schema") == "macro-import-status.v1" and (
                        import_status.get("root_notice")
                        or import_status.get("state")
                        not in ("imported", "no_new_packages", "paused")
                    ):
                        states["macro"] = "attention"
        # Private source workers are independent of Drive, Web and each other.
        try:
            feeds = production_macro.schedule(self.root)
        except (OSError, ValueError, KeyError, TypeError):
            feeds = ()
            states["macro"] = "attention"
        for name in (*feeds, "report") if feeds else ():
            result = self.job(
                "macro-" + name,
                [*jobs, "macro-feed", name],
                3600 if name == "report" else 30,
                env={
                    "FERTILE_ROOT": str(self.root),
                    "PATH": "/usr/bin:/bin",
                    "HOME": str(self.root),
                },
            )
            result = production_macro.health(self.root, name, result)
            if (
                states["macro"] == "disabled"
                or result == "retrying"
                or (result == "attention" and states["macro"] != "retrying")
            ):
                states["macro"] = result

        # Recovery may take the radar directory's exclusive lock. Only cold
        # creation waits for it. An installed local ledger always wins.
        cold = False
        restored = {}
        archive = []
        for key in ("ib", "theta"):
            alias = key + "-index"
            active_archive = (
                policy.effective_archive_ib(cfg)
                if key == "ib"
                else policy.effective_archive_theta(cfg)
            )
            if not active_archive:
                restored[key] = True
                continue
            missing = not self.done("resume-" + key)
            if missing and (
                "resume-" + key not in self.jobs
                or self.jobs["resume-" + key].next <= time.monotonic()
            ):
                self.stop("radar")
            state = self.job(
                "resume-" + key,
                [*ingest, "resume", "--config", history, "--series", alias, "--recover-legacy"],
                0,
            )
            restored[key] = self.done("resume-" + key)
            if not restored[key]:
                cold |= state == "starting"
                archive.append("retrying" if state == "retrying" else "recovering")
                continue
            if drive_paused:
                archive.append("waiting")
                continue
            archive.append(
                self.job(
                    "checkpoint-" + key,
                    [*ingest, "checkpoint", "--config", history, "--series", alias, "--release"],
                    60,
                )
            )
            channels = list(policy.CHANNELS[key])[:-1]
            if key == "theta":
                channels = [
                    name
                    for name in channels
                    if (
                        self.ledger
                        / (
                            "option-days-v1.sqlite"
                            if name in ("theta-oi", "theta-chain")
                            else "tape-v1.sqlite"
                        )
                    ).exists()
                ]
            elif not (self.ledger / "minutes-v1.sqlite").exists():
                channels = []
            if channels:
                archive.append(
                    self.job(
                        "archive-" + key,
                        [
                            *ingest,
                            "archive",
                            "--config",
                            history,
                            "--series",
                            *channels,
                            "--limit",
                            "100",
                            "--release",
                        ],
                        15,
                    )
                )
        if not drive_paused and history.exists():
            archive.append(
                self.job("trim", [self.bin / "finance-history", "--config", history, "trim"], 600)
            )
        if cfg["macro_source"] or feeds:
            archive.append(states["macro"])
        if (
            not drive_paused
            and policy.research_snapshot_enabled(cfg)
            and (private / "research-snapshot.json").exists()
        ):
            archive.append(self.job("research-snapshot", [*jobs, "research-snapshot"], 120))
        states["archive"] = next(
            (s for s in ("retrying", "recovering", "starting", "running") if s in archive),
            "disabled",
        )

        states["universe"] = "unconfigured"
        minutes = self.ledger / "minutes-v1.sqlite"
        if ib and restored["ib"] and self.supports_references(cfg):
            if not minutes.exists() and (
                "universe" not in self.jobs or self.jobs["universe"].next <= time.monotonic()
            ):
                self.stop("radar")
            states["universe"] = self.job(
                "universe",
                [*ingest, "automatic", "--approved", "--ib-license", cfg["ib_license"]],
                21600,
            )
            cold |= not minutes.exists() and states["universe"] == "starting"
        ib_ready = ib and restored["ib"] and minutes.exists() and not self.paused.exists()
        connection = None
        if ib_ready:
            # Bad or rotated IB credentials must not block an independent
            # Theta history stream (or the ongoing Drive publications).
            try:
                connection = load_ibkr(self.root, channel=self.config.market_channel, read=False)
                ib_ready = bool(connection.allowed_account)
            except (OSError, ValueError, RuntimeError):
                ib_ready = False
            if not ib_ready:
                states["gateway"] = "attention"
        contracts = {}
        self.intent_problem = self.intent_boot_problem
        active = None
        radar_cfg = cfg
        try:
            if self.intent:
                active = intent.schedule(self, cfg, connection, private)
                if not active:
                    # Static legacy definitions can still be inspected. Old
                    # breadth instruments can never reach the new owner.
                    rule = intent.release_policy(self.release)
                    if rule is None:
                        raise Refused("ib_version")
                    public, _ = rule
                    radar_cfg = {
                        **cfg,
                        "indexes": [r for r in cfg["indexes"] if r in public["indexes"]],
                        "ib_futures": [
                            n
                            for n in cfg["ib_futures"]
                            if public["futures"].get(n.partition("-")[0], {}).get("depth")
                        ],
                    }
        except intent.INVALID as error:
            self.intent_problem = (
                str(error)
                if isinstance(error, Refused) and str(error) in ("ib_version", "ib_migrate")
                else "intent_digest"
            )
        if self.intent_problem:
            ib_ready = False
        # Even if a restored policy is incompatible, never resurrect a
        # previous static scope behind an accepted or disabled root generation.
        managed = bool(active or self.intent_problem)
        if managed != self.managed_references:
            self.last_radar = None
            self.managed_references = managed
        if managed:
            radar_cfg = {**cfg, "ib_futures": [], "vx": False, "indexes": []}
        if ib_ready and radar_cfg["vx"]:
            self.job("vx", [*jobs, "vx"], 86400)
            if self.done("vx"):
                contracts = decode(read(self.run / "vx.json"))
            elif self.jobs["vx"].failed:
                states["universe"] = "attention"
        theta_ready = theta and restored["theta"]
        ib_blocked = bool(self.intent_problem and ib)
        if ib_ready:
            try:
                check(self.supports_references(cfg), "ib_version")
                check(not radar_cfg["vx"] or contracts, "ib_pending")
                references.plan(radar_cfg, contracts)
            except Refused:
                ib_ready = False
                ib_blocked = True
        settings = policy.radar(radar_cfg, ib_ready, theta_ready, contracts)
        # Only a compatible radar accepts a standalone, read-only MINI policy.
        mini_reader = self.release / "finance/python/fertile_finance/data_layer/equity_products.py"
        if (
            (mini_reader.is_file() or (self.intent and theta_ready))
            and cfg["databento"]
            and cfg["eq_mini"]
        ):
            settings["mini"] = dict(
                **policy.LOCAL,
                source="databento",
                product="equs.mini",
                license=cfg["databento_license"],
                backup_personal_drive=False,
            )
        states["radar"] = self.radar({} if cold else settings, private, cfg, connection)
        if not ib and not theta and "mini" not in settings:
            states["radar"] = "unconfigured"
        states["ibkr"] = (
            "unconfigured"
            if not ib
            else "recovering"
            if not restored["ib"]
            else (states["radar"] if ib_ready and states["gateway"] == "running" else "waiting")
        )
        if ib_blocked:
            states["ibkr"] = "attention"
        theta_items = policy.effective_theta_items(cfg)
        theta_live_trades = bool(theta_items["live_trades"]["enabled"])
        states["theta"] = (
            "unconfigured"
            if not theta
            else "recovering"
            if not restored["theta"]
            else (
                states["terminal"]
                if not theta_live_trades or states["terminal"] != "running"
                else states["radar"]
            )
        )
        states["options"] = "unconfigured" if not theta else "waiting"
        if theta_ready and states["terminal"] == "running":
            states["options"] = self.job(
                "options",
                [
                    self.bin / "finance-options",
                    "--config",
                    private / "options.json",
                    "--data-root",
                    self.data,
                    "sync",
                    "--follow",
                ],
                env=self.market_environment(cfg),
            )
            if (self.ledger / "tape-v1.sqlite").exists() and theta_live_trades:
                result = self.job(
                    "snapshots",
                    [*ingest, "snapshots", "--follow"],
                    env=self.market_environment(cfg),
                )
                if result == "retrying":
                    states["options"] = result
        if cfg["databento"] and "symbols_known" in self.detail:
            states["databento"] = (
                "attention" if equities in ("version", "scope_changed") else equities
            )
        for key in self.errors:
            states[key] = "attention"
        if old_ib:
            states["ibkr"] = "attention"
        self.source_states = {
            "ib": "version" if old_ib else states["ibkr"],
            "theta": states["theta"],
            "databento": "attention" if "databento" in self.errors else equities,
        }
        self.sample_history(cfg, cache, states, equities)
        states["research"] = "waiting" if drive_paused else self.research(cfg, cache, jobs, states)
        return states

    def tick(self):
        self.required = set()
        dirty = self.dirty.is_set()
        self.dirty.clear()
        generation = {}
        for name, path in {**self.config.market_paths, "ibkr": self.config.market_ib}.items():
            try:
                info = path.lstat()
                generation[name] = (info.st_ino, info.st_ctime_ns)
            except FileNotFoundError:
                generation[name] = None
        today = market.market_day()
        if self.generation is not None and self.market_day != today and self.cfg.get("eq_live"):
            self.stop("equities")
            self.market_day = today
            try:
                market.materialize(self.cfg, self.private, self.config.databento, policy.save)
            except ValueError:
                (self.private / "equities.json").unlink(missing_ok=True)
        if dirty or self.generation != generation:
            self.research_pending = True
            try:
                cfg = policy.current(self.config)
                self.research_invalid = False
            except (ValueError, KeyError, TypeError):
                # Reject malformed research grants but still require a fully
                # valid closed collection policy before touching either source.
                cfg = policy.current(self.config, collection_only=True)
                self.research_invalid = True
            research_only = (
                self.generation is not None
                and self.generation["production"] != generation["production"]
                and all(self.generation[k] == generation[k] for k in ("ibkr", "theta", "databento"))
                and {**self.cfg, **policy.RESEARCH} == {**cfg, **policy.RESEARCH}
            )
            if not research_only or not self.unified:
                self.backfill.reset()
            if research_only:
                self.stop("drive-colab")
                if (
                    not self.unified
                    and self.cfg["drive_colab_enabled"] != cfg["drive_colab_enabled"]
                ):
                    # Only these two processes inherit the opt-in health path.
                    self.stop("radar", "options")
            else:
                self.stop(*(k for k in self.jobs if not k.startswith("install-")))
                self.private = policy.materialize(self.config, cfg, with_research=False)
                self.last_radar = None
                self.refresh = 0
            self.market_day = today
            self.generation = generation
            self.cfg = cfg
        cache = policy.cache_directory(self.config, self.cfg)
        if time.monotonic() >= self.refresh:
            # A saved grant alone does not provision a collector. Include
            # its status once credentials or a durable ledger are present.
            observed = self.cfg
            if (
                not self.config.databento.exists()
                and not (self.ledger / "databento-v1.sqlite").exists()
            ):
                observed = dict(self.cfg, databento=False)
            self.detail, self.errors = observe(
                self.ledger, cache, self.cfg["budget_gib"], cfg=observed, run_dir=self.run
            )
            if (
                self.cfg["macro_source"]
                and self.done("macro")
                and (self.run / "events.json").exists()
            ):
                macro_cov = decode(read(self.run / "events.json"))
                wm_file = self.run / "research-snapshot-status.json"
                if wm_file.exists():
                    try:
                        wm_products = decode(read(wm_file)).get("products", {})
                        if isinstance(wm_products, dict) and isinstance(
                            wm_products.get("macro"), str
                        ):
                            macro_cov["research_snapshot_at"] = wm_products["macro"]
                    except Exception:
                        pass
                self.detail["coverage"].append(macro_cov)
            self.refresh = time.monotonic() + 60
        states = self.schedule(self.cfg, self.private, cache)
        self.stop(*(self.jobs.keys() - self.required))
        if self.research_stopping:
            deadline = self.jobs["drive-colab"].release_by
            states["research"] = (
                "recovering"
                if deadline is not None and time.monotonic() < deadline
                else "attention"
            )
        # Keep the isolated dispatcher's own detail. Its healthy state must
        # never mask a failed Drive coordinator or an inconclusive stop.
        dispatcher = self.detail.get("research_dispatcher")
        if dispatcher is not None:
            status = str(dispatcher["status"])
            if states["research"] == "disabled" or status == "attention":
                states["research"] = status
        services = [dict(component=name, state=value) for name, value in states.items()]
        write(self.run / "status.json", policy.encode(dict(self.detail, services=services)))
        try:
            pending_total = dispatch_backlog(self.ledger, self.cfg, self.run, time.time_ns())
            unreadable = False
        except (OSError, sqlite3.Error, Refused, ValueError):
            pending_total, unreadable = 0, True
        trading_alert = bool(self.app.strategy.failure) or any(
            states.get(k) == "attention" for k in ("gateway", "ibkr", "radar")
        )
        backlog_tripped = unreadable or pending_total > 50 or bool(self.errors)
        write(
            self.run / "research-health.json",
            policy.encode(
                dict(
                    healthy=not (backlog_tripped or trading_alert),
                    ingest_backlog_count=pending_total,
                    ingest_backlog_tripped=backlog_tripped,
                    trading_health_alert=trading_alert,
                    observed_at=int(time.time()),
                    reason=(
                        "trading_alert"
                        if trading_alert
                        else ("ingest_backlog_high" if backlog_tripped else "ok")
                    ),
                )
            ),
        )

    def manual_sample(self):
        # The standalone writers own their connections and check the actual
        # grants, pacing and live lane locally. Never launch duplicate owners.
        ledger = self.app.strategy.data / "market-radar"
        current, backlog = health.option_pressure(ledger)
        if not self.unified:
            # Standalone v1 has no distinct realtime flag.
            self.backfill.sample(
                ledger,
                self.root / "cache",
                ibkr=False,
                theta=current and not backlog and not self.app.strategy.failure,
            )
            return
        self.backfill.sample(
            ledger,
            self.root / "cache",
            ibkr=self.app.strategy.settings.get("FERTILE_ENABLE_MARKET_RADAR") == "1",
            theta=current,
            databento=True,
            realtime=not (backlog or self.app.strategy.failure),
        )

    def migrate_legacy_history(
        self,
        *,
        target_primary: str = "",
        staging_dir: Path | None = None,
        partitions: list[str] | None = None,
        read_legacy_plaintext=None,
        write_staging=None,
        read_staging=None,
        verify_finance_reader=None,
        verify_research_reader=None,
        limit: int | None = None,
    ) -> dict:
        """Migrate v1.1.1 rclone crypt vault to plaintext via remote upload + uncached dual-reader verification."""
        cfg = policy.current(self.config)
        check(
            policy.effective_history_encryption(self.config, cfg) == "legacy_crypt",
            "not_legacy_encrypted",
        )
        private = private_dir(self.config.directory / "production")
        legacy_conf = private / "history.conf"
        if not legacy_conf.exists():
            policy.materialize(self.config, cfg, with_research=False)
        legacy_conf_bytes = read(legacy_conf, 256 * 1024)
        check(b"type = crypt" in legacy_conf_bytes, "not_legacy_encrypted")

        # Require an isolated target Drive folder distinct from the legacy encrypted primary/backup.
        if target_primary:
            resolved_target_primary = policy.folder(
                target_primary, field_name="primary", field_label="历史主目录"
            )
        else:
            resolved_target_primary = policy.resolve_history_primary_from_layout(self.config) or ""
        check(
            bool(resolved_target_primary)
            and resolved_target_primary != cfg.get("primary", "")
            and resolved_target_primary != cfg.get("backup", ""),
            "drive_folder",
            field="primary",
            label="历史主目录",
            reason="明文迁移必须指定与旧加密主/副目录隔离的独立目标目录。",
            suggestion="请提供新的独立 Google Drive 目标文件夹 ID。",
        )

        # Build an isolated candidate plaintext rclone config (zero crypt, zero password).
        raw_setup = policy.profile(
            read(self.config.directory / "setup-rclone.conf").decode(), "setup"
        )
        check(
            b"scope = drive.readonly" not in raw_setup,
            "drive_config",
            field="primary",
            label="配置盘授权",
            reason="当前配置盘 rclone 授权为只读（drive.readonly），无法向明文目标目录上传。",
        )
        candidate_conf_bytes = policy.drive_remote(raw_setup, "history", resolved_target_primary)
        check(
            b"type = crypt" not in candidate_conf_bytes and b"password" not in candidate_conf_bytes,
            "migration_verify",
        )
        candidate_conf = private / "history.plaintext-candidate.conf"
        write(candidate_conf, candidate_conf_bytes)

        stage_root = (
            Path(staging_dir)
            if staging_dir is not None
            else self.data / "history-plaintext-staging"
        )
        stage_root.mkdir(parents=True, exist_ok=True)
        migrator = catalog.PlaintextHistoryMigrator(self.run / "plaintext-migration.json")

        def _rclone_with(conf_path: Path, *args: str) -> bytes:
            return subprocess.run(
                [
                    "/usr/bin/rclone",
                    "--config",
                    str(conf_path),
                    "--drive-skip-shortcuts",
                    *args,
                ],
                timeout=300,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                check=True,
                env={"PATH": "/usr/bin:/bin", "HOME": str(self.root)},
            ).stdout

        def _rclone_legacy(*args: str) -> bytes:
            return _rclone_with(legacy_conf, *args)

        def _rclone_target(*args: str) -> bytes:
            return _rclone_with(candidate_conf, *args)

        def _safe_rel(base_dir: Path, rel_path: str) -> Path:
            dst = (base_dir / rel_path).resolve()
            check(dst.is_relative_to(base_dir.resolve()), "unsafe")
            return dst

        def _verify_finance_candidate_conf() -> bool:
            parser = ConfigParser(interpolation=None)
            try:
                parser.read_string(read(candidate_conf, 256 * 1024).decode("utf-8"))
            except Exception:
                return False
            if parser.defaults() or set(parser.sections()) != {"history"}:
                return False
            sec = parser["history"]
            if (
                sec.get("type") != "drive"
                or sec.get("root_folder_id") != resolved_target_primary
                or "password" in sec
            ):
                return False
            finance_py = self.release / "finance/python"
            hs_file = finance_py / "fertile_finance/data_layer/history_storage.py"
            if hs_file.is_file():
                inserted = False
                if str(finance_py) not in sys.path:
                    sys.path.insert(0, str(finance_py))
                    inserted = True
                try:
                    import importlib

                    hs = importlib.import_module("fertile_finance.data_layer.history_storage")
                    reps = hs.replicas(
                        {"rclone_config": str(candidate_conf), "timeout_seconds": 120},
                        self.root,
                    )
                    if len(reps) != 1:
                        return False
                    drive_folders_fn = getattr(hs, "drive_folders", None)
                    if callable(drive_folders_fn) and drive_folders_fn(candidate_conf) != (
                        resolved_target_primary,
                    ):
                        return False
                except Exception:
                    return False
                finally:
                    if inserted and str(finance_py) in sys.path:
                        sys.path.remove(str(finance_py))
            return True

        def _verify_payload_structure(pid: str, raw: bytes) -> bool:
            if not raw:
                return False
            if pid.endswith(".parquet"):
                return catalog.verify_parquet_bytes(raw)
            if pid.endswith(".json"):
                try:
                    json.loads(raw.decode("utf-8"))
                    return True
                except (UnicodeDecodeError, ValueError):
                    return False
            return True

        try:
            if partitions is None:
                raw_list = _rclone_legacy("lsf", "history:", "-R", "--files-only")
                partitions = sorted(
                    line.strip() for line in raw_list.decode("utf-8").splitlines() if line.strip()
                )
            check(bool(partitions), "migration_empty")

            def _default_read_legacy(pid: str) -> bytes:
                return _rclone_legacy("cat", "history:" + pid)

            def _default_write_target(pid: str, data: bytes) -> None:
                # Write local staging copy first, then upload directly to target remote via rclone.
                local_dst = _safe_rel(stage_root, pid)
                local_dst.parent.mkdir(parents=True, exist_ok=True)
                local_dst.write_bytes(data)
                _rclone_target("copyto", str(local_dst), "history:" + pid)

            def _default_read_target(pid: str) -> bytes:
                # NEVER read local stage_root; always pull fresh bytes from target remote!
                return _rclone_target("cat", "history:" + pid)

            effective_write = write_staging or _default_write_target
            effective_read = read_staging or _default_read_target

            stage_res = migrator.migrate_partitions(
                partitions,
                read_legacy_plaintext=read_legacy_plaintext or _default_read_legacy,
                write_staging=effective_write,
                read_staging=effective_read,
                limit=limit,
                target_primary=resolved_target_primary,
            )
            if stage_res["status"] != "ready_to_switch":
                return {
                    **stage_res,
                    "legacy_encrypted": True,
                    "switched": False,
                    "target_primary": resolved_target_primary,
                    "staging_dir": str(stage_root),
                }

            manifest_holder: dict[str, bytes] = {}
            manifest_expected_parts: dict[str, dict] = {}
            research_downloaded: set[str] = set()

            with (
                tempfile.TemporaryDirectory(
                    dir=self.run, prefix="migrate-finance-verify-"
                ) as fin_tmp,
                tempfile.TemporaryDirectory(
                    dir=self.run, prefix="migrate-research-verify-"
                ) as res_tmp,
            ):
                fin_verify_dir = Path(fin_tmp)
                res_verify_dir = Path(res_tmp)

                def _verify_remote_manifest(manifest_partitions: dict) -> bool:
                    manifest = {
                        "schema": "plaintext-history-manifest.v1",
                        "version": f"migrated-{time.time_ns()}",
                        "requires_archive_key": False,
                        "target_primary": resolved_target_primary,
                        "partitions": manifest_partitions,
                    }
                    manifest_bytes = policy.encode(manifest)
                    manifest_local = stage_root / "manifest.v1.json"
                    manifest_local.write_bytes(manifest_bytes)
                    manifest_holder["bytes"] = manifest_bytes
                    manifest_expected_parts.clear()
                    manifest_expected_parts.update(manifest_partitions)
                    if write_staging is None:
                        _rclone_target("copyto", str(manifest_local), "history:manifest.v1.json")
                        remote_list_raw = _rclone_target("lsf", "history:", "-R", "--files-only")
                        remote_files = {
                            line.strip()
                            for line in remote_list_raw.decode("utf-8").splitlines()
                            if line.strip()
                        }
                        if "manifest.v1.json" not in remote_files:
                            return False
                        if not set(manifest_partitions).issubset(remote_files):
                            return False
                        remote_manifest = _rclone_target("cat", "history:manifest.v1.json")
                        if (
                            len(remote_manifest) != len(manifest_bytes)
                            or sha256(remote_manifest).hexdigest()
                            != sha256(manifest_bytes).hexdigest()
                        ):
                            return False
                    return True

                def _default_finance_verify(pid: str, data: bytes) -> bool:
                    if not _verify_finance_candidate_conf():
                        return False
                    # Pull fresh bytes from target remote into isolated verification dir (no stage cache).
                    fresh = (
                        _rclone_target("cat", "history:" + pid)
                        if read_staging is None
                        else effective_read(pid)
                    )
                    if (
                        not isinstance(fresh, (bytes, bytearray))
                        or len(fresh) != len(data)
                        or sha256(fresh).hexdigest() != sha256(data).hexdigest()
                    ):
                        return False
                    dst = _safe_rel(fin_verify_dir, pid)
                    dst.parent.mkdir(parents=True, exist_ok=True)
                    dst.write_bytes(bytes(fresh))
                    on_disk = dst.read_bytes()
                    return len(on_disk) == len(data) and _verify_payload_structure(pid, on_disk)

                def _default_research_verify(pid: str, data: bytes) -> bool:
                    # Independent keyless research reader: zero local staging cache, zero crypt password.
                    if read_staging is None:
                        remote_manifest_raw = _rclone_target("cat", "history:manifest.v1.json")
                        remote_part_raw = _rclone_target("cat", "history:" + pid)
                    else:
                        remote_manifest_raw = manifest_holder.get("bytes", b"")
                        remote_part_raw = effective_read(pid)
                    if not remote_manifest_raw or not isinstance(
                        remote_part_raw, (bytes, bytearray)
                    ):
                        return False
                    try:
                        parsed_manifest = json.loads(remote_manifest_raw.decode("utf-8"))
                    except (UnicodeDecodeError, ValueError):
                        return False
                    if parsed_manifest.get("requires_archive_key") is not False:
                        return False
                    expected = (parsed_manifest.get("partitions") or {}).get(pid)
                    if not isinstance(expected, dict):
                        return False
                    part_bytes = bytes(remote_part_raw)
                    if (
                        len(part_bytes) != len(data)
                        or len(part_bytes) != int(expected.get("size", -1))
                        or sha256(part_bytes).hexdigest() != expected.get("sha256")
                        or sha256(part_bytes).hexdigest() != sha256(data).hexdigest()
                    ):
                        return False
                    if not _verify_payload_structure(pid, part_bytes):
                        return False
                    (res_verify_dir / "manifest.v1.json").write_bytes(remote_manifest_raw)
                    dst = _safe_rel(res_verify_dir, pid)
                    dst.parent.mkdir(parents=True, exist_ok=True)
                    dst.write_bytes(part_bytes)
                    research_downloaded.add(pid)
                    if research_downloaded >= set(manifest_expected_parts):
                        store_check = catalog.verify_plaintext_history_store(res_verify_dir)
                        if not store_check["verified"]:
                            return False
                    return True

                def _switch_target(_manifest_partitions: dict) -> None:
                    # Preserve legacy crypt rclone config alongside original ciphertext for rollback.
                    write(private / "history.legacy-crypt.conf", legacy_conf_bytes)
                    next_cfg = {k: v for k, v in cfg.items() if k != "legacy"}
                    next_cfg["history_encryption"] = "plaintext"
                    next_cfg["password"] = ""
                    next_cfg["primary"] = resolved_target_primary
                    # Plaintext storage does not require a secondary folder; never carry legacy crypt backup.
                    next_cfg["backup"] = ""
                    encoded_cfg = policy.validate(next_cfg)
                    write(self.config.production, encoded_cfg)
                    # Mark switched before re-materializing so drive_profile writes verified plaintext history.conf.
                    migrator_journal = migrator.load_journal()
                    migrator_journal["state"] = "switched"
                    migrator_journal["switched_at_ns"] = time.time_ns()
                    migrator_journal["legacy_preserved"] = True
                    migrator_journal["remote_uploaded"] = True
                    migrator_journal["remote_readback_verified"] = True
                    migrator_journal["target_primary"] = resolved_target_primary
                    migrator_journal["legacy_conf_backup"] = str(
                        private / "history.legacy-crypt.conf"
                    )
                    migrator._save_journal(migrator_journal)
                    policy.materialize(self.config, next_cfg, with_research=False)

                switch_res = migrator.commit_switch(
                    read_staging=effective_read,
                    switch_target=_switch_target,
                    verify_finance_reader=verify_finance_reader or _default_finance_verify,
                    verify_research_reader=verify_research_reader or _default_research_verify,
                    verify_remote_manifest=_verify_remote_manifest,
                    target_primary=resolved_target_primary,
                )
            self.changed()
            return {
                **switch_res,
                "legacy_encrypted": False,
                "switched": True,
                "target_primary": resolved_target_primary,
                "staging_dir": str(stage_root),
                "legacy_conf_backup": str(private / "history.legacy-crypt.conf"),
            }
        finally:
            candidate_conf.unlink(missing_ok=True)

    def loop(self):
        try:
            while not self.shutdown.is_set():
                try:
                    if self.manual:
                        self.manual_sample()
                        self.shutdown.wait(health.INTERVAL)
                        continue
                    self.tick()
                except Exception:
                    self.backfill.reset()
                    self.stop(*self.jobs)
                    self.source_states = {}
                    self.generation = None
                    print("production configuration or storage unavailable", flush=True)
                    self.shutdown.wait(30)
                self.dirty.wait(3)
        finally:
            self.backfill.reset()
            self.stop(*self.jobs)
            self.gateway_installed = False
            if not self.manual:
                (self.run / "status.json").unlink(missing_ok=True)
