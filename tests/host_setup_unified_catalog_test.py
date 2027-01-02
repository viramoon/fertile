"""Comprehensive regression suite for #310: unified symbol catalog, 4-class progressive sources,
streamlined Equity/Option/Indi/Futures, strategy-derived tradable targets, plaintext history storage,
removal of cross-device/hosted-Colab gates, and fresh-host restore + listing/delisting lifecycle.
"""

from hashlib import md5, sha256
from io import StringIO
import json
from pathlib import Path
import subprocess
import sys
import tempfile
import time
import unittest
from unittest.mock import Mock, patch

REPO = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO / "scripts"))
sys.path.insert(0, str(REPO / "tests"))

from host_config import Refused, admin_token, initialize, private_dir, read, write  # noqa: E402
from host_drive import Drive  # noqa: E402
from host_setup import Console  # noqa: E402
from production_catalog import (  # noqa: E402
    PlaintextHistoryMigrator,
    UnifiedEquityCatalog,
    discover_drive_layout,
    rebuild_research_snapshot_from_plaintext,
    resolve_strategy_trade_targets,
    verify_plaintext_history_store,
)
import production_market as market  # noqa: E402
import production_policy as policy  # noqa: E402
import production_test as base  # noqa: E402


class InMemoryDrive:
    """Deterministic in-memory Drive stub for rclone lsjson / cat / rcat testing."""

    def __init__(self, tree: dict[str, bytes] | None = None):
        self.files: dict[str, bytes] = dict(tree or {})
        self.dirs: set[str] = set()
        self.offline = False
        self.permission_denied = False
        self.corrupt_next_readback = False

    def add_dir(self, rel: str) -> None:
        self.dirs.add(rel.strip("/"))

    def put(self, rel: str, content: bytes) -> None:
        self.files[rel.strip("/")] = content

    def _strip_prefix(self, remote_path: str) -> str:
        assert remote_path.startswith("setup:"), remote_path
        return remote_path[len("setup:") :].strip("/")

    def run(self, *args, body: bytes | None = None) -> bytes:
        if self.permission_denied:
            raise Refused("permission_denied: 403 forbidden")
        if self.offline:
            raise Refused("read_failed: network unreachable")
        cmd = args[0]
        rel = self._strip_prefix(args[1])
        if cmd == "lsjson":
            prefix = f"{rel}/" if rel else ""
            entries: dict[str, dict] = {}
            found_any = rel == "" or rel in self.dirs
            for fpath, data in self.files.items():
                if not fpath.startswith(prefix):
                    continue
                found_any = True
                rest = fpath[len(prefix) :]
                if "/" in rest:
                    child = rest.split("/", 1)[0]
                    entries.setdefault(
                        child,
                        {
                            "Name": child,
                            "Path": child,
                            "IsDir": True,
                            "ID": f"dir-{sha256((prefix + child).encode()).hexdigest()[:12]}",
                        },
                    )
                elif rest:
                    mime = (
                        "text/csv"
                        if rest.endswith(".csv")
                        else "application/octet-stream"
                    )
                    entries[rest] = {
                        "Name": rest,
                        "Path": rest,
                        "IsDir": False,
                        "MimeType": mime,
                        "ID": f"id-{sha256(fpath.encode()).hexdigest()[:12]}",
                        "Size": len(data),
                        "ModTime": "2027-01-01T00:00:00Z",
                        "Hashes": {"md5": md5(data).hexdigest()},
                    }
            for dpath in self.dirs:
                if dpath == rel:
                    found_any = True
                    continue
                if dpath.startswith(prefix):
                    rest = dpath[len(prefix) :]
                    child = rest.split("/", 1)[0]
                    if child:
                        found_any = True
                        entries.setdefault(
                            child,
                            {
                                "Name": child,
                                "Path": child,
                                "IsDir": True,
                                "ID": f"dir-{sha256((prefix + child).encode()).hexdigest()[:12]}",
                            },
                        )
            if not found_any:
                raise Refused("directory not found")
            return json.dumps(list(entries.values())).encode("utf-8")
        if cmd == "cat":
            if rel not in self.files:
                raise Refused("object not found")
            data = self.files[rel]
            if self.corrupt_next_readback:
                self.corrupt_next_readback = False
                return data + b"CORRUPTED"
            return data
        if cmd == "rcat":
            assert body is not None
            self.files[rel] = body
            return b""
        raise AssertionError(f"unsupported rclone cmd: {cmd}")


class UnifiedCatalogAndSourcesTests(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        for name in (
            "run",
            "config",
            "cache",
            "data/replay",
            "data/research/research-v2",
        ):
            (self.root / name).mkdir(parents=True)
        (self.root / "run/control.lock").touch(mode=0o600)
        (self.root / "config/runtime.env").write_text(
            "FERTILE_MARKET_SOURCE=replay\nFERTILE_ENABLE_STRATEGY_SYNC=0\n"
        )
        self.secrets = private_dir(self.root / "secrets")
        self.log = StringIO()
        initialize(self.secrets, "production", self.log)
        self.key = admin_token(self.secrets)
        self.app = Console(self.root, REPO)
        self.session = self.app.authenticate("login", self.key)
        self.owner = self.app.production
        self.cfg = self.app.config
        self.addCleanup(self.owner.close)

    def invoke(self, name, **args):
        return self.app.dispatch(name, args, self.cfg.revision(), self.session)[
            "status"
        ]

    def policy(self, **kw):
        return self.invoke("production", value=dict(policy.DEFAULT, **kw))

    def update(self, **kw):
        current = policy.current(self.cfg)
        current.pop("key", None)
        current.pop("password", None)
        current.pop("legacy", None)
        current.update(kw)
        with (
            patch(
                "production_policy.subprocess.run", return_value=Mock(stdout=b"a" * 45)
            ),
            patch.object(Drive, "run", return_value=b""),
        ):
            return self.invoke("production", value=current)

    def remote(self):
        write(self.app.drive.path, base.DRIVE)
        with (
            patch(
                "production_policy.subprocess.run", return_value=Mock(stdout=b"a" * 45)
            ),
            patch.object(Drive, "run", return_value=b""),
        ):
            return self.policy(
                ib=True,
                theta="pro",
                archive_ib=True,
                archive_theta=True,
                primary="https://drive.google.com/drive/folders/history-only?usp=sharing",
                backup="second-folder",
                macro_source="events",
                macro_license="licensed",
                macro_until="2099-12-31",
                budget_gib=16,
            )

    def _seed_drive_and_creds(self):
        self.invoke(
            "ibkr",
            value=dict(mode="paper", account="DU123456", username="u", password="p"),
        )
        self.invoke("theta", value="theta-synthetic-key-310")
        self.invoke("databento", value="db-synthetic-key-310")
        self.remote()

    # ------------------------------------------------------------------
    # 1. Unified fertile/ layout auto-discovery, external sources, & one-click preview
    # ------------------------------------------------------------------
    def test_drive_layout_auto_discovery_and_external_sources_isolation(self):
        pkg_hex = "a" * 64 + ".zip"
        drive = InMemoryDrive(
            {
                "config/futures-roots.csv": b"root\nES\nNQ\n",
                "config/index-roots.csv": b"root\nSPX\nVIX\n",
                "config/option-focus-underlyings.csv": b"root\nSPY\nQQQ\n",
                "data/history/manifest.v1.json": b"{}",
                "data/universe/catalog-manifest.v1.json": b"{}",
                f"data/macro/fed/{pkg_hex}": b"zipbytes",
                f"data/macro/economic_calendar/{pkg_hex}": b"zipbytes",
                f"data/fundamentals/sec_filings/{pkg_hex}": b"zipbytes",
                "data/fundamentals/sec_filings/bad-name.txt": b"bad",
                "data/fundamentals/unknown_vendor/x.zip": b"x",
                f"data/macro/news/{pkg_hex}": b"news",
                "backups/placeholder.txt": b"ok",
                "research/placeholder.txt": b"ok",
            }
        )
        layout = discover_drive_layout(drive, paused_sources=["fed"])
        self.assertEqual(layout["layout_mode"], "standard")
        self.assertFalse(layout["needs_root_selection"])
        for key in (
            "config",
            "history",
            "macro",
            "fundamentals",
            "universe",
            "backups",
            "research",
        ):
            self.assertEqual(layout["directories"][key]["status"], "present")
        by_name = {s["source"]: s for s in layout["external_sources"]}
        self.assertEqual(
            set(by_name), {"fed", "economic_calendar", "sec_filings", "news"}
        )
        self.assertEqual(by_name["fed"]["status"], "paused")
        self.assertTrue(by_name["fed"]["paused"])
        self.assertEqual(by_name["economic_calendar"]["category"], "calendar")
        self.assertEqual(by_name["sec_filings"]["category"], "fundamentals")
        self.assertEqual(by_name["sec_filings"]["anomalies"], ["bad-name.txt"])
        self.assertEqual(by_name["news"]["category"], "news")
        self.assertTrue(by_name["news"]["supports_news_text"])
        # Unknown vendor isolated into anomalies without failing discovery
        reasons = {a["reason"] for a in layout["anomalies"]}
        self.assertIn("unknown_source", reasons)
        self.assertIn("incompatible_package", reasons)

        # Legacy / ambiguous / permission_denied / read_failed modes
        legacy_cfg = InMemoryDrive({"futures-roots.csv": b"root\nES\n"})
        self.assertEqual(
            discover_drive_layout(legacy_cfg)["root_notice"], "setup_root_config_only"
        )
        ambig = InMemoryDrive(
            {
                "config/futures-roots.csv": b"root\nES\n",
                "futures-roots.csv": b"root\nES\n",
            }
        )
        ambig_res = discover_drive_layout(ambig)
        self.assertEqual(ambig_res["layout_mode"], "ambiguous")
        self.assertTrue(ambig_res["needs_root_selection"])
        drive.permission_denied = True
        self.assertEqual(
            discover_drive_layout(drive)["layout_mode"], "permission_denied"
        )
        drive.permission_denied = False
        drive.offline = True
        self.assertEqual(discover_drive_layout(drive)["layout_mode"], "read_failed")

    def test_one_click_drive_preview_confirm_unchanged_cancel_and_four_tracks(self):
        self._seed_drive_and_creds()
        self.update(
            ib=True,
            references_only=True,
            indexes=["SPX", "VIX"],
            ib_futures=[],
            vx=False,
        )
        # Ensure release has intent policy inside an isolated temp release dir (never mutate REPO!)
        fake_release = self.root / "fake-release"
        fin_base = fake_release / "finance/python/fertile_finance"
        (fin_base / "core").mkdir(parents=True, exist_ok=True)
        (fin_base / "runtime").mkdir(parents=True, exist_ok=True)
        (fin_base / "runtime/reference_owner.py").write_text(
            "# stub\n", encoding="utf-8"
        )
        (fin_base / "core/market_policy.json").write_text(
            json.dumps(
                {
                    "version": "market-policy.v1",
                    "indexes": {"SPX": {}, "VIX": {}, "NDX": {}},
                    "legacy_indexes": {},
                    "aliases": {},
                    "futures": {"ES": {"depth": 2}, "NQ": {"depth": 2}},
                    "focus_series": {"SPY": ["SPY"], "QQQ": ["QQQ"]},
                }
            ),
            encoding="utf-8",
        )
        # Re-init intent on owner with deterministic InMemoryDrive
        import production_intent as intent_mod

        drive = InMemoryDrive(
            {
                "config/futures-roots.csv": b"root\nES\nBADFUT\n",
                "config/index-roots.csv": b"root\nSPX\nVIX\n",
                "config/option-focus-underlyings.csv": b"root\nSPY\n",
            }
        )
        drive.path = self.app.drive.path
        self.app.drive = drive
        self.owner.intent = intent_mod.Intent(self.cfg, fake_release, drive=drive)

        # One click: market-intent preview reads Drive and populates complete 4-group preview immediately!
        status = self.invoke("market-intent", operation="preview", generation="")
        mi = status["production"]["market_intent"]
        self.assertTrue(mi["preview"])
        self.assertTrue(mi["is_first_apply"])
        self.assertFalse(mi["unchanged"])
        self.assertFalse(mi["preview_expired"])
        self.assertEqual(mi["preview_groups"]["futures"]["candidate"], ["ES"])
        self.assertEqual(
            mi["preview_groups"]["futures"]["source_file"], "config/futures-roots.csv"
        )
        self.assertEqual(
            mi["preview_groups"]["futures"]["quarantined"][0]["symbol"], "BADFUT"
        )
        self.assertTrue(mi["preview_groups"]["futures"]["quarantined"][0]["reason"])
        self.assertEqual(mi["preview_groups"]["indexes"]["candidate"], ["SPX", "VIX"])
        self.assertEqual(mi["preview_groups"]["focus"]["candidate"], ["SPY"])
        self.assertEqual(mi["focus"], ["SPY"])
        # Four separate status tracks present
        tracks = status["production"]["catalog_tracks"]
        self.assertEqual(
            set(tracks),
            {
                "drive_sync",
                "catalog_effective",
                "market_collection",
                "subscription_receipt",
            },
        )
        self.assertEqual(tracks["catalog_effective"]["state"], "preview_pending")
        self.assertIn("待核验", tracks["subscription_receipt"]["detail"])

        # Cancel preview leaves active catalog unchanged
        cancelled = self.invoke(
            "market-intent", operation="cancel_preview", generation=""
        )
        self.assertIsNone(cancelled["production"]["market_intent"]["preview"])
        self.assertIsNone(cancelled["production"]["market_intent"]["active"])

        # Preview again and activate (post-confirmation read promotes approved -> active)
        s2 = self.invoke("market-intent", operation="preview", generation="")
        gen = s2["production"]["market_intent"]["preview"]
        activated = self.invoke("market-intent", operation="activate", generation=gen)
        self.assertEqual(
            activated["production"]["market_intent"]["reason"], "intent_pending"
        )
        self.owner.intent.synchronize()
        after_sync = self.app.status(self.session)
        self.assertEqual(after_sync["production"]["market_intent"]["active"], gen)
        self.assertEqual(
            after_sync["production"]["catalog_tracks"]["catalog_effective"]["state"],
            "active",
        )

        # Preview again with identical Drive files -> unchanged=True
        same = self.invoke("market-intent", operation="preview", generation="")
        self.assertTrue(same["production"]["market_intent"]["unchanged"])

        # Test drive-discover and external-source-toggle actions via host_setup
        pkg = "b" * 64 + ".zip"
        drive.put(f"data/macro/fed/{pkg}", b"zip")
        disc = self.app.dispatch(
            "drive-discover", {}, self.cfg.revision(), self.session
        )
        self.assertEqual(disc["layout"]["layout_mode"], "standard")
        toggled = self.app.dispatch(
            "external-source-toggle",
            {"source": "fed", "paused": True},
            self.cfg.revision(),
            self.session,
        )
        self.assertTrue(toggled["paused"])
        self.assertIn("fed", policy.current(self.cfg)["external_source_paused"])

    # ------------------------------------------------------------------
    # 2. 4-class -> source -> product persistence, Option 7-row, Indi/Futures isolation, IBKR shared 95-line budget
    # ------------------------------------------------------------------
    def test_four_class_source_switch_persistence_and_ibkr_shared_95_budget(self):
        self._seed_drive_and_creds()
        # Configure all 4 classes with distinct product parameters
        self.update(
            asset_sources={
                "option": "thetadata",
                "indi": "ibkr",
                "equity": "databento",
                "futures": "ibkr",
            },
            theta="pro",
            theta_history_start="2023-06-01",
            theta_items={
                "chain": {"enabled": True},
                "daily_oi": {"enabled": True},
                "minute_ohlcv": {"enabled": True},
                "historical_trade_quote": {"enabled": True},
                "eod_greeks": {"enabled": True},
                "minute_greeks": {"enabled": True},
                "live_trades": {
                    "enabled": False
                },  # Pro historical enabled, live trades OFF!
            },
            databento=True,
            eq_mini_mode="live_and_history",
            eq_mini_start="2024-02-01",
            eq_daily=True,
            eq_daily_start="2020-01-01",
            eq_definitions="EXAMPLE,XNYS,etf,2024-01-01,,1710000000000000000,d1",
            ib=True,
            ib_lines=100,
            ib_reserve=2,  # User reserve 2 < system min 5 => effective reserve 5, shared limit 95!
            ib_indi_enabled=True,
            ib_indi_live=True,
            ib_indi_history=True,
            ib_indi_history_start="2024-03-01",
            ib_futures_enabled=True,
            ib_futures_live=True,
            ib_futures_history=True,
            ib_futures_history_start="2024-04-01",
        )
        cfg = policy.current(self.cfg)
        # Pro live_trades disabled -> radar must set capture_trades=False & history_only=True, while options history keeps Pro features!
        radar = policy.radar(cfg, True, True, {})
        self.assertFalse(radar["theta"]["capture_trades"])
        self.assertTrue(radar["theta"]["history_only"])
        eff_theta = policy.effective_theta_items(cfg)
        self.assertFalse(eff_theta["live_trades"]["enabled"])
        self.assertTrue(eff_theta["minute_greeks"]["enabled"])
        self.assertTrue(eff_theta["eod_greeks"]["enabled"])

        # live_trades MUST reject history dates!
        with self.assertRaises(Refused):
            self.update(
                theta_items={
                    "live_trades": {"enabled": True, "history_start": "2024-01-01"}
                }
            )

        # Shared IBKR budget: 100 - max(2, 5) = 95 across Indi + Futures + rollover overlap (NEVER 95 each!)
        budget_ok = policy.ibkr_shared_budget(
            cfg, indi_count=20, futures_count=60, roll_overlap=10
        )
        self.assertEqual(budget_ok["effective_reserve"], 5)
        self.assertEqual(budget_ok["shared_limit"], 95)
        self.assertEqual(budget_ok["total_used"], 90)
        self.assertFalse(budget_ok["over_budget"])
        budget_over = policy.ibkr_shared_budget(
            cfg, indi_count=30, futures_count=55, roll_overlap=12
        )
        self.assertEqual(budget_over["total_used"], 97)
        self.assertTrue(budget_over["over_budget"])

        # Turning off Indi does NOT turn off Futures or change Futures dates!
        self.update(
            asset_sources={
                "option": "thetadata",
                "indi": "",
                "equity": "databento",
                "futures": "ibkr",
            }
        )
        cfg_fut_only = policy.current(self.cfg)
        self.assertTrue(cfg_fut_only["ib"])
        self.assertFalse(cfg_fut_only["ib_indi_enabled"])
        self.assertTrue(cfg_fut_only["ib_futures_enabled"])
        self.assertEqual(cfg_fut_only["ib_futures_history_start"], "2024-04-01")
        # Indi usage drops to 0 in shared budget while Futures stays active
        b_fut = policy.ibkr_shared_budget(
            cfg_fut_only, indi_count=30, futures_count=55, roll_overlap=12
        )
        self.assertEqual(b_fut["indi_used"], 0)
        self.assertEqual(b_fut["total_used"], 67)
        self.assertFalse(b_fut["over_budget"])

        # Preview source switch before switching Equity away and back -> saved params restored!
        preview = self.app.dispatch(
            "source-switch-preview",
            {"asset_class": "equity", "target_source": ""},
            self.cfg.revision(),
            self.session,
        )["preview"]
        self.assertEqual(preview["from_source"], "databento")
        self.assertEqual(preview["to_source"], "")
        self.assertTrue(preview["catalog_preserved"])
        self.assertTrue(preview["trade_authorization_unchanged"])

        self.update(
            asset_sources={
                "option": "thetadata",
                "indi": "",
                "equity": "",
                "futures": "ibkr",
            }
        )
        self.assertFalse(policy.current(self.cfg)["databento"])
        # Switch Equity back to databento without re-entering dates -> restores saved params!
        self.update(
            asset_sources={
                "option": "thetadata",
                "indi": "",
                "equity": "databento",
                "futures": "ibkr",
            }
        )
        restored = policy.current(self.cfg)
        self.assertTrue(restored["databento"])
        self.assertEqual(restored["eq_mini_mode"], "live_and_history")
        self.assertEqual(restored["eq_mini_start"], "2024-02-01")
        self.assertTrue(restored["eq_daily"])
        self.assertEqual(restored["eq_daily_start"], "2020-01-01")

    # ------------------------------------------------------------------
    # 3. Streamlined Equity -> Databento (MINI 4-way, independent SUMMARY, Tick Trades vs MBP-1, cost check, v1.1.1 migration)
    # ------------------------------------------------------------------
    def test_equity_mini_live_only_plus_daily_never_requests_mini_history_and_tick_separation(
        self,
    ):
        self._seed_drive_and_creds()
        # Live-only MINI + Historical SUMMARY daily (independent start & fixed inclusive end!)
        self.update(
            databento=True,
            eq_mini_mode="live_only",
            eq_daily=True,
            eq_daily_start="2020-01-01",
            eq_daily_end_mode="fixed",
            eq_daily_end="2024-12-31",
            eq_tick_trades_mode="live",
            eq_tick_mbp1_mode="live",
            eq_definitions="EXAMPLE,XNYS,etf,2020-01-01,,1710000000000000000,d1",
        )
        cfg = policy.current(self.cfg)
        # MUST NOT request historical MINI!
        self.assertEqual(market.history_starts(cfg), {"daily": "2020-01-01"})
        private = policy.materialize(self.cfg, cfg)
        eq_spec = json.loads(read(private / "equities.json"))
        self.assertEqual(eq_spec["history_start"], {"daily": "2020-01-01"})
        self.assertEqual(eq_spec["history_end"], {"daily": "2024-12-31"})
        self.assertEqual(eq_spec["live"]["series"], "mini")
        self.assertEqual(eq_spec["live"]["schemas"], ["ohlcv-1m", "mbp-1"])
        self.assertEqual(eq_spec["ticks"], {"trades": "live", "mbp1": "live"})

        # Fixed MINI end date constrains backfill ONLY and does NOT stop live stream!
        self.update(
            eq_mini_mode="live_and_history",
            eq_mini_start="2024-01-01",
            eq_mini_end_mode="fixed",
            eq_mini_end="2024-06-30",
        )
        cfg2 = policy.current(self.cfg)
        plan_nonzero = market.equity_collection_plan(
            cfg2,
            cost_estimator=lambda alias, _rng: {
                "verifiable": True,
                "estimated_cost_usd": 12.5,
            },
        )
        self.assertTrue(plan_nonzero["mini"]["live"])
        self.assertTrue(plan_nonzero["mini"]["cost_check"]["backfill_blocked"])
        self.assertFalse(plan_nonzero["mini"]["cost_check"]["live_affected"])
        # User settings are NEVER mutated by plan/cost calculation
        self.assertEqual(cfg2["eq_mini_start"], "2024-01-01")
        self.assertEqual(cfg2["eq_mini_end"], "2024-06-30")

        # Trades vs MBP-1 cannot substitute; live MBP-1 fails when MINI is history_only
        with self.assertRaises(Refused):
            self.update(eq_mini_mode="history_only", eq_tick_mbp1_mode="live")

        # v1.1.1 upgrade migration: preserves range, live-only, L1 without inventing end dates or Trades!
        v111_live_only = {
            **policy.DEFAULT,
            "databento": True,
            "eq_mini": True,
            "eq_live": True,
            "eq_mini_live_only": True,
            "eq_l1": True,
            "eq_daily": True,
            "eq_start": "2021-01-01",
        }
        v111_live_only.pop("eq_mini_mode")
        v111_live_only.pop("eq_tick_mbp1_mode")
        v111_live_only.pop("eq_tick_trades_mode")
        migrated = market.upgrade_equity_fields(v111_live_only)
        self.assertEqual(migrated["eq_mini_mode"], "live_only")
        self.assertEqual(migrated["eq_mini_start"], "")
        self.assertEqual(migrated["eq_daily_start"], "2021-01-01")
        self.assertEqual(migrated["eq_mini_end"], "")
        self.assertEqual(migrated["eq_daily_end"], "")
        self.assertEqual(migrated["eq_tick_mbp1_mode"], "live")
        self.assertEqual(migrated["eq_tick_trades_mode"], "off")

    # ------------------------------------------------------------------
    # 4. Strategy-derived tradable targets (SPY traded, VIX reference-only, unresolved/ambiguous blocked)
    # ------------------------------------------------------------------
    def test_strategy_derived_tradable_targets_exclude_reference_inputs_and_block_unresolved(
        self,
    ):
        bindings = [
            {
                "sub_account_id": "sub_alpha",
                "strategy_id": "strat_spy_vol",
                "strategy_version": "v2.1",
                "strategy_digest": "d" * 64,
                "binding_revision": 3,
                "switch_state": "steady",
            }
        ]
        specs = {
            "strat_spy_vol@v2.1": {
                "instruments": {
                    "trade_targets": ["SPY"],
                    "reference_inputs": ["VIX", "SPX"],
                }
            }
        }
        # Only SPY enters trade_targets; VIX/SPX remain reference_inputs!
        res = resolve_strategy_trade_targets(
            bindings, specs, {"SPY": [756733], "VIX": [13455763]}
        )
        self.assertEqual(res["trade_target_symbols"], ["SPY"])
        self.assertEqual(res["reference_input_symbols"], ["SPX", "VIX"])
        self.assertTrue(res["trade_targets"][0]["order_allowed"])
        self.assertEqual(res["trade_targets"][0]["con_id"], 756733)
        self.assertFalse(res["has_blocked_targets"])
        self.assertFalse(res["manual_whitelist_required"])
        self.assertFalse(res["manual_conid_import_required"])

        # Unresolved contract -> blocks new orders for that target with explicit reason
        res_unres = resolve_strategy_trade_targets(bindings, specs, {})
        self.assertTrue(res_unres["has_blocked_targets"])
        self.assertFalse(res_unres["trade_targets"][0]["order_allowed"])
        self.assertEqual(
            res_unres["trade_targets"][0]["block_reason"], "contract_unresolved"
        )

        # Ambiguous contract (>1 conId) -> blocks new orders with contract_ambiguous
        res_ambig = resolve_strategy_trade_targets(
            bindings, specs, {"SPY": [756733, 999999]}
        )
        self.assertTrue(res_ambig["has_blocked_targets"])
        self.assertEqual(
            res_ambig["trade_targets"][0]["block_reason"], "contract_ambiguous"
        )

        # Unbinding strategy clears trade_targets automatically
        unbound = resolve_strategy_trade_targets(
            [{**bindings[0], "switch_state": "unbound"}], specs, {"SPY": [756733]}
        )
        self.assertEqual(unbound["trade_target_symbols"], [])

    # ------------------------------------------------------------------
    # 5. Plaintext data/history, legacy cross_device=False/hosted_colab=False upgrade pass, & legacy crypt migration
    # ------------------------------------------------------------------
    def test_plaintext_history_offline_colab_rebuild_legacy_false_pass_and_crypt_migration(
        self,
    ):
        self._seed_drive_and_creds()
        # Legacy config with ALL cross_device=False and hosted_colab=False smoothly passes and publishes!
        self.update(
            ib=True,
            references_only=False,
            archive_ib=True,
            ib_cross_device=False,
            ib_hosted_colab=False,
            theta="standard",
            archive_theta=True,
            theta_cross_device=False,
            theta_hosted_colab=False,
            databento=True,
            eq_mini_mode="history_only",
            eq_mini_start="2024-01-01",
            eq_cross_device=False,
            eq_hosted_colab=False,
            eq_definitions="EXAMPLE,XNYS,etf,2024-01-01,,1710000000000000000,d1",
            research_snapshot=True,
            research_dev="synthetic-dev",
            research_holdout="synthetic-holdout",
            market_requests_enabled=True,
            market_requests_in="synthetic-in",
            market_requests_out="synthetic-out",
        )
        cfg = policy.current(self.cfg)
        private = policy.materialize(self.cfg, cfg)
        hist_conf = read(private / "history.conf").decode()
        self.assertEqual(hist_conf.count("type = drive"), 2)
        self.assertEqual(hist_conf.count("type = crypt"), 0)
        snap_spec = json.loads(read(private / "research-snapshot.json"))
        self.assertEqual(
            set(snap_spec["sources"]), {"databento", "ibkr", "thetadata", "macro"}
        )
        for src in snap_spec["sources"].values():
            self.assertTrue(src["cross_device"])
            self.assertTrue(src["hosted_colab"])

        # Offline research/Colab verification & snapshot rebuild directly from plaintext data/history (no keys/host!)
        with tempfile.TemporaryDirectory() as tmp:
            hist_dir = Path(tmp) / "history"
            snap_dir = Path(tmp) / "snapshot"
            (hist_dir / "equities").mkdir(parents=True)
            p1 = b"parquet-partition-2024-01-02"
            (hist_dir / "equities/2024-01-02.parquet").write_bytes(p1)
            (hist_dir / "manifest.v1.json").write_text(
                json.dumps(
                    {
                        "schema": "plaintext-history.v1",
                        "version": "v1",
                        "partitions": {
                            "equities/2024-01-02.parquet": {
                                "sha256": sha256(p1).hexdigest()
                            }
                        },
                    }
                ),
                encoding="utf-8",
            )
            verified = verify_plaintext_history_store(hist_dir)
            self.assertTrue(verified["verified"])
            prov = rebuild_research_snapshot_from_plaintext(hist_dir, snap_dir)
            self.assertFalse(prov["requires_archive_key"])
            self.assertIn("equities/2024-01-02.parquet", prov["partitions"])
            # Tampering is immediately detected!
            (hist_dir / "equities/2024-01-02.parquet").write_bytes(b"TAMPERED")
            self.assertFalse(verify_plaintext_history_store(hist_dir)["verified"])
            with self.assertRaises(Refused):
                rebuild_research_snapshot_from_plaintext(hist_dir, snap_dir)

            # v1.1.1 legacy crypt partition-by-partition verified migration + resume + failure rollback!
            legacy_cipher = {
                "p1": b"secret-pt-1",
                "p2": b"secret-pt-2",
                "p3": b"secret-pt-3",
            }
            staging: dict[str, bytes] = {}
            migrator = PlaintextHistoryMigrator(Path(tmp) / "migration.json")
            # Step 1: migrate 1 partition (checkpoint)
            r1 = migrator.migrate_partitions(
                ["p1", "p2", "p3"],
                read_legacy_plaintext=lambda pid: legacy_cipher[pid],
                write_staging=lambda pid, data: staging.__setitem__(pid, data),
                read_staging=lambda pid: staging[pid],
                limit=1,
            )
            self.assertEqual(r1["status"], "in_progress")
            self.assertEqual(r1["verified_count"], 1)
            # Step 2: simulate corrupted readback on p2 -> fails cleanly & preserves ciphertext!
            r2 = migrator.migrate_partitions(
                ["p1", "p2", "p3"],
                read_legacy_plaintext=lambda pid: legacy_cipher[pid],
                write_staging=lambda pid, data: staging.__setitem__(pid, data),
                read_staging=lambda pid: b"CORRUPT" if pid == "p2" else staging[pid],
            )
            self.assertEqual(r2["status"], "failed")
            self.assertEqual(r2["failed_partition"], "p2")
            self.assertTrue(r2["ciphertext_preserved"])
            rb = migrator.rollback()
            self.assertEqual(rb["status"], "rolled_back")
            self.assertEqual(len(legacy_cipher), 3)  # Originals untouched!
            # Step 3: resume cleanly and switch
            r3 = migrator.migrate_partitions(
                ["p1", "p2", "p3"],
                read_legacy_plaintext=lambda pid: legacy_cipher[pid],
                write_staging=lambda pid, data: staging.__setitem__(pid, data),
                read_staging=lambda pid: staging[pid],
            )
            self.assertEqual(r3["status"], "ready_to_switch")
            switched_targets = {}
            sw = migrator.commit_switch(
                read_staging=lambda pid: staging[pid],
                switch_target=lambda m: switched_targets.update(m),
            )
            self.assertEqual(sw["status"], "switched")
            self.assertEqual(set(switched_targets), {"p1", "p2", "p3"})
            self.assertTrue(sw["ciphertext_preserved"])

    # ------------------------------------------------------------------
    # 6. E2E Lifecycle: Host A restore -> new listing -> offline retry -> sync -> anomaly -> delist & ticker reuse -> Host B rebuild
    # ------------------------------------------------------------------
    def test_e2e_fresh_host_restore_new_listing_offline_retry_delist_and_host_b_rebuild(
        self,
    ):
        drive = InMemoryDrive()
        drive.add_dir("data/universe")
        with tempfile.TemporaryDirectory() as tmp:
            host_a = Path(tmp) / "host_a"
            host_b = Path(tmp) / "host_b"
            host_a.mkdir()
            host_b.mkdir()
            cat_a = UnifiedEquityCatalog(host_a)

            # Empty remote vs permission_denied vs read_failed
            self.assertEqual(
                cat_a.auto_restore_from_drive(drive)["status"], "remote_empty"
            )
            drive.permission_denied = True
            self.assertEqual(
                cat_a.auto_restore_from_drive(drive)["status"], "permission_denied"
            )
            drive.permission_denied = False
            drive.offline = True
            self.assertEqual(
                cat_a.auto_restore_from_drive(drive)["status"], "read_failed"
            )
            drive.offline = False

            # Host A records verified listings (AAPL, OLDCO) and syncs to Drive
            t0 = time.time_ns()
            r_aapl = cat_a.record_new_listing(
                "AAPL",
                "XNAS",
                "stock",
                "2020-01-02",
                first_known_ns=t0,
                source="nasdaq_trader",
            )
            self.assertTrue(r_aapl["created"])
            self.assertEqual(r_aapl["sync_state"], "pending_sync")
            # Duplicate ignored idempotently
            dup = cat_a.record_new_listing(
                "AAPL",
                "XNAS",
                "stock",
                "2020-01-02",
                first_known_ns=t0,
                source="nasdaq_trader",
            )
            self.assertFalse(dup["created"])
            self.assertTrue(dup["duplicate"])

            # Offline write-back keeps pending_sync and retries cleanly when back online
            drive.offline = True
            res_offline = cat_a.sync_to_drive(drive)
            self.assertEqual(res_offline["status"], "retry_pending")
            self.assertEqual(res_offline["pending_sync"], 1)
            drive.offline = False

            # Corrupt read-back also refuses to mark synced!
            drive.corrupt_next_readback = True
            res_bad_rb = cat_a.sync_to_drive(drive)
            self.assertEqual(res_bad_rb["status"], "retry_pending")

            # Clean retry succeeds with read-back verification
            res_ok = cat_a.sync_to_drive(drive)
            self.assertEqual(res_ok["status"], "synced")
            self.assertEqual(res_ok["pending_sync"], 0)

            # Empty Host B MUST NOT overwrite non-empty remote catalog with empty local table!
            cat_b = UnifiedEquityCatalog(host_b)
            with self.assertRaisesRegex(Refused, "empty_local_overwrite_blocked"):
                cat_b.sync_to_drive(drive)

            # Host A adds NEWCO, observes single missing_row/halt/source_error -> NEVER delisted!
            cat_a.record_new_listing(
                "NEWCO",
                "XNYS",
                "stock",
                "2024-05-01",
                first_known_ns=t0 + 1,
                source="nasdaq_trader",
            )
            for kind in ("missing_row", "halt", "source_error"):
                obs = cat_a.observe_anomaly("NEWCO", kind=kind)
                self.assertFalse(obs["delisted"])
                self.assertEqual(obs["status"], "active")
            self.assertIn("NEWCO", cat_a.live_symbols("2025-01-10"))

            # Confirm delisting of NEWCO on 2025-02-15
            delist_res = cat_a.record_delisting(
                "NEWCO", "XNYS", "2025-02-15", confirmed_by="exchange_notice"
            )
            self.assertEqual(delist_res["status"], "delisted")
            self.assertNotIn("NEWCO", cat_a.live_symbols("2025-02-15"))
            # Pre-delist point-in-time query still works!
            self.assertEqual(len(cat_a.point_in_time_query("NEWCO", "2025-02-10")), 1)
            self.assertEqual(len(cat_a.point_in_time_query("NEWCO", "2025-02-16")), 0)

            # Ticker reuse guard: overlapping date rejected; post-delist reuse creates distinct security_id!
            with self.assertRaisesRegex(Refused, "ticker_overlap"):
                cat_a.record_new_listing(
                    "NEWCO",
                    "XNYS",
                    "stock",
                    "2025-02-15",
                    first_known_ns=t0 + 2,
                    source="nasdaq_trader",
                )
            reused = cat_a.record_new_listing(
                "NEWCO",
                "XNYS",
                "stock",
                "2025-06-01",
                first_known_ns=t0 + 3,
                source="nasdaq_trader",
            )
            self.assertNotEqual(reused["security_id"], delist_res["security_id"])
            # Point-in-time queries never splice old and new NEWCO histories!
            old_pit = cat_a.point_in_time_query("NEWCO", "2025-01-15")
            new_pit = cat_a.point_in_time_query("NEWCO", "2025-06-15")
            self.assertEqual(len(old_pit), 1)
            self.assertEqual(len(new_pit), 1)
            self.assertNotEqual(old_pit[0]["security_id"], new_pit[0]["security_id"])

            # Sync Host A to Drive, then auto-restore on empty Host B
            self.assertEqual(cat_a.sync_to_drive(drive)["status"], "synced")
            restored_b = cat_b.auto_restore_from_drive(drive)
            self.assertEqual(restored_b["status"], "restored")
            self.assertEqual(restored_b["restored"], 3)
            self.assertEqual(restored_b["delisted"], 1)
            # Host B preserves pre-delist history AND stops live subscription for delisted entity!
            self.assertEqual(len(cat_b.point_in_time_query("NEWCO", "2025-01-15")), 1)
            self.assertEqual(cat_b.live_symbols("2025-03-01"), ["AAPL"])
            self.assertEqual(cat_b.live_symbols("2025-06-02"), ["AAPL", "NEWCO"])

    def test_js_unified_catalog_ui_regression_suite(self):
        result = subprocess.run(
            ["node", str(REPO / "tests/host_setup_unified_catalog_js_test.mjs")],
            check=False,
            capture_output=True,
            text=True,
            timeout=30,
        )
        self.assertEqual(result.returncode, 0, msg=result.stdout + result.stderr)
        self.assertIn("PASS #310", result.stdout)


if __name__ == "__main__":
    unittest.main()
