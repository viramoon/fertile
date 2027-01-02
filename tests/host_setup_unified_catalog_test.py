"""Comprehensive regression suite for #310: unified symbol catalog, 4-class progressive sources,
streamlined Equity/Option/Indi/Futures, strategy-derived tradable targets, plaintext history storage,
removal of cross-device/hosted-Colab gates, and fresh-host restore + listing/delisting lifecycle.
"""

import hashlib
from hashlib import md5, sha256
from io import StringIO
import json
from pathlib import Path
import sqlite3
import subprocess
import sys
import tempfile
import time
from types import SimpleNamespace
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
import production_intent as intent_mod  # noqa: E402
import production_market as market  # noqa: E402
import production_policy as policy  # noqa: E402
from production_policy import encode  # noqa: E402
import production_test as base  # noqa: E402


def _valid_parquet(body: bytes) -> bytes:
    """One uncompressed binary(32) sample, no dictionary, statistics or checksum.

    The fixed page header and footer come from pyarrow.parquet.write_table
    with store_schema=False. This also works in the dependency-free host tests.
    """
    assert 0 < len(body) <= 32
    header = bytes.fromhex("504152311506154415445c150215001502150015041500121c0000000201")
    footer = bytes.fromhex(
        "1504192c35001806736368656d61150200150e15401502180673616d706c65001602191c"
        "191c26001c150e1925060019180673616d706c6515001602167416742608491c15001500"
        "1502003c2906192600020000001674160226081674002820706172717565742d6370702d"
        "6172726f772076657273696f6e2032372e302e30191c1c0000008600000050415231"
    )
    return header + body.ljust(32, bytes(1)) + footer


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
        self.assertEqual(eq_spec["live"]["schemas"], ["ohlcv-1m", "mbp-1", "trades"])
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

    # ------------------------------------------------------------------
    # Review Finding #2: Legacy v1.1.1 encrypted vault protection, real
    # production migration via PlaintextHistoryMigrator, and single primary
    # auto-resolution from fertile/data/history.
    # ------------------------------------------------------------------
    def test_finding_2_legacy_v111_encrypted_protection_real_migration_and_single_primary(
        self,
    ):
        # 1. Fresh host with fertile/ common root layout auto-resolves data/history
        #    without forcing manual primary + backup dual folder IDs!
        write(self.app.drive.path, base.DRIVE)
        self.invoke(
            "ibkr",
            value=dict(mode="paper", account="DU123456", username="u", password="p"),
        )
        self.invoke("theta", value="theta-synthetic-key-310")
        self.invoke("databento", value="db-synthetic-key-310")
        layout_path = self.root / "run/production/drive-layout.json"
        layout_path.parent.mkdir(parents=True, exist_ok=True)
        write(
            layout_path,
            json.dumps(
                {
                    "schema": "drive-layout.v1",
                    "layout_mode": "standard",
                    "directories": {
                        "history": {
                            "status": "present",
                            "folder_id": "folder-auto-history-primary",
                        }
                    },
                }
            ).encode("utf-8"),
        )
        with (
            patch(
                "production_policy.subprocess.run", return_value=Mock(stdout=b"a" * 45)
            ),
            patch.object(Drive, "run", return_value=b""),
        ):
            self.policy(ib=True, archive_ib=True, primary="", backup="")
        cfg_plain = policy.current(self.cfg)
        self.assertEqual(cfg_plain["primary"], "folder-auto-history-primary")
        self.assertEqual(cfg_plain["backup"], "")
        self.assertEqual(
            policy.effective_history_encryption(self.cfg, cfg_plain), "plaintext"
        )
        priv_plain = policy.materialize(self.cfg, cfg_plain)
        hconf_plain = read(priv_plain / "history.conf").decode("utf-8")
        self.assertIn("[history]", hconf_plain)
        self.assertIn("root_folder_id = folder-auto-history-primary", hconf_plain)
        self.assertNotIn("[history-backup]", hconf_plain)
        self.assertNotIn("type = crypt", hconf_plain)
        self.assertNotIn("password =", hconf_plain)

        # Optional independent backup folder works when provided (and rejects duplicate).
        self.update(archive_ib=True, primary="", backup="folder-opt-backup-001")
        cfg_with_bak = policy.current(self.cfg)
        priv_bak = policy.materialize(self.cfg, cfg_with_bak)
        hconf_bak = read(priv_bak / "history.conf").decode("utf-8")
        self.assertIn("[history]", hconf_bak)
        self.assertIn("[history-backup]", hconf_bak)
        self.assertIn("root_folder_id = folder-opt-backup-001", hconf_bak)
        self.assertNotIn("type = crypt", hconf_bak)

        # 2. Synthetic v1.1.1 legacy encrypted host (password present, NO history_encryption
        #    field, NO legacy dict, existing crypt history.conf) MUST be identified as
        #    legacy_crypt and NEVER misclassified as plaintext!
        legacy_cfg = dict(cfg_with_bak)
        legacy_cfg.pop("history_encryption", None)
        legacy_cfg["primary"] = "folder-legacy-prim-111"
        legacy_cfg["backup"] = "folder-legacy-bak-111"
        legacy_cfg["password"] = "synthetic-v111-obfuscated-pass"
        write(self.cfg.directory / "production.json", encode(legacy_cfg))
        priv_legacy = policy.materialize(self.cfg, policy.current(self.cfg))
        hconf_legacy = read(priv_legacy / "history.conf").decode("utf-8")
        self.assertEqual(
            policy.effective_history_encryption(self.cfg, policy.current(self.cfg)),
            "legacy_crypt",
        )
        self.assertTrue(policy.summary(self.cfg)["legacy_encrypted"])
        self.assertIn("type = crypt", hconf_legacy)
        self.assertIn("[history-drive]", hconf_legacy)
        self.assertIn("[history-backup-drive]", hconf_legacy)
        self.assertIn("password = synthetic-v111-obfuscated-pass", hconf_legacy)

        # Attempting to flip directly to plaintext without verified migration MUST be refused!
        with self.assertRaisesRegex(Refused, "legacy_migration_required"):
            self.update(history_encryption="plaintext")

        # Production.status() reports legacy_encrypted + migration_required
        prod = self.owner
        st_before = prod.summary()
        self.assertEqual(st_before["storage_status"]["encryption"], "legacy_encrypted")
        self.assertTrue(st_before["storage_status"]["legacy_encrypted"])
        self.assertTrue(st_before["storage_status"]["migration_required"])

        # 3. Real production migration path: fail Finance reader check -> keeps legacy crypt intact!
        partitions_map = {
            "ibkr/2024-01-02/SPX.parquet": _valid_parquet(b"synthetic-spx-bar-payload"),
            "databento/2024-01-02/AAPL.parquet": _valid_parquet(
                b"synthetic-aapl-bar-payload"
            ),
        }
        remote_target_store: dict[str, bytes] = {}
        rclone_ops: list[tuple[str, str]] = []

        def _fake_rclone(cmd, **_kw):
            conf_path = Path(cmd[cmd.index("--config") + 1])
            conf_text = conf_path.read_text(encoding="utf-8")
            is_crypt = "type = crypt" in conf_text
            op = cmd[cmd.index("--drive-skip-shortcuts") + 1]
            rclone_ops.append(("crypt" if is_crypt else "target", op))
            if op == "copyto":
                src = Path(cmd[cmd.index("copyto") + 1])
                dst_remote = cmd[cmd.index("copyto") + 2].removeprefix("history:")
                remote_target_store[dst_remote] = src.read_bytes()
                return Mock(stdout=b"", returncode=0)
            if op == "lsf":
                store = partitions_map if is_crypt else remote_target_store
                listing = "\n".join(sorted(store)) + ("\n" if store else "")
                return Mock(stdout=listing.encode("utf-8"), returncode=0)
            if op == "cat":
                rel = cmd[cmd.index("cat") + 1].removeprefix("history:")
                store = partitions_map if is_crypt else remote_target_store
                if rel not in store:
                    raise subprocess.CalledProcessError(3, cmd)
                return Mock(stdout=store[rel], returncode=0)
            raise AssertionError(f"unexpected rclone cmd: {cmd}")

        with (
            patch("production_service.subprocess.run", side_effect=_fake_rclone),
            self.assertRaisesRegex(Refused, "migration_verify"),
        ):
            prod.migrate_legacy_history(
                partitions=list(partitions_map),
                read_legacy_plaintext=lambda pid: partitions_map[pid],
                verify_finance_reader=lambda _p, _d: False,
                verify_research_reader=lambda _p, _d: True,
            )
        # Old config & crypt history.conf MUST remain untouched on failure!
        self.assertEqual(
            policy.effective_history_encryption(self.cfg, policy.current(self.cfg)),
            "legacy_crypt",
        )
        self.assertIn(
            "type = crypt", read(priv_legacy / "history.conf").decode("utf-8")
        )

        # 4. Run real migration with both Finance reader & keyless research reader passing
        finance_seen: list[str] = []
        research_seen: list[str] = []
        with patch("production_service.subprocess.run", side_effect=_fake_rclone):
            mig_result = prod.migrate_legacy_history(
                partitions=list(partitions_map),
                read_legacy_plaintext=lambda pid: partitions_map[pid],
                verify_finance_reader=lambda rel, data: (
                    finance_seen.append(rel)
                    or (data.startswith(b"PAR1") and data.endswith(b"PAR1"))
                ),
                verify_research_reader=lambda rel, data: (
                    research_seen.append(rel) or (b"synthetic-" in data)
                ),
            )
        self.assertEqual(mig_result["status"], "switched")
        self.assertEqual(mig_result["partitions"], 2)
        self.assertTrue(mig_result["switched"])
        self.assertTrue(mig_result["remote_uploaded"])
        self.assertTrue(mig_result["remote_readback_verified"])
        self.assertTrue(mig_result["finance_reader_verified"])
        self.assertTrue(mig_result["research_reader_verified"])
        self.assertEqual(len(finance_seen), 2)
        self.assertEqual(len(research_seen), 2)
        self.assertIn("manifest.v1.json", remote_target_store)
        self.assertTrue(
            any(side == "target" and op == "copyto" for side, op in rclone_ops)
        )
        self.assertTrue(
            any(side == "target" and op == "lsf" for side, op in rclone_ops)
        )
        self.assertTrue(
            any(side == "target" and op == "cat" for side, op in rclone_ops)
        )
        # Legacy crypt backup is preserved for rollback
        self.assertTrue(
            (self.cfg.directory / "production/history.legacy-crypt.conf").is_file()
        )
        # Active history.conf is now pure plaintext without crypt or password
        hconf_after = read(self.cfg.directory / "production/history.conf").decode(
            "utf-8"
        )
        self.assertIn("type = drive", hconf_after)
        self.assertNotIn("type = crypt", hconf_after)
        self.assertNotIn("password =", hconf_after)
        st_after = prod.summary()
        self.assertEqual(st_after["storage_status"]["encryption"], "plaintext")
        self.assertFalse(st_after["storage_status"]["legacy_encrypted"])
        self.assertFalse(st_after["storage_status"]["migration_required"])

    # ------------------------------------------------------------------
    # Review Finding #3: Databento, ThetaData, and IBKR options actually
    # materialize into downstream consumer configs/plans.
    # ------------------------------------------------------------------
    def test_finding_3_databento_thetadata_ibkr_consumer_execution_plans(self):
        import production_references as references

        self._seed_drive_and_creds()

        # A. Databento: Trades-only live MUST emit live.schemas=["trades"] & series includes "mini"
        self.update(
            databento=True,
            eq_mini_mode="off",
            eq_daily=False,
            eq_tick_trades_mode="live",
            eq_tick_mbp1_mode="off",
            eq_definitions="AAPL,XNAS,stock,2020-01-02,,1710000000000000000,d1",
        )
        cfg_trades = policy.current(self.cfg)
        self.assertIn("mini", market.selected(cfg_trades))
        priv_t = policy.materialize(self.cfg, cfg_trades)
        eq_trades = json.loads(read(priv_t / "equities.json"))
        self.assertEqual(eq_trades["live"]["series"], "mini")
        self.assertEqual(eq_trades["live"]["symbols"], ["AAPL"])
        self.assertEqual(eq_trades["live"]["schemas"], ["trades"])
        self.assertEqual(eq_trades["ticks"], {"trades": "live", "mbp1": "off"})
        self.assertEqual(eq_trades["mini_mode"], "off")

        # B. Databento: MINI fixed cutoff + SUMMARY continuous + MBP-1 live
        self.update(
            databento=True,
            eq_mini_mode="live_and_history",
            eq_mini_start="2024-01-01",
            eq_mini_end_mode="fixed",
            eq_mini_end="2024-06-30",
            eq_daily=True,
            eq_daily_start="2020-01-01",
            eq_daily_end_mode="continuous",
            eq_tick_trades_mode="off",
            eq_tick_mbp1_mode="live",
        )
        priv_m = policy.materialize(self.cfg, policy.current(self.cfg))
        eq_mini = json.loads(read(priv_m / "equities.json"))
        self.assertEqual(
            eq_mini["history_start"], {"mini": "2024-01-01", "daily": "2020-01-01"}
        )
        self.assertEqual(eq_mini["history_end"], {"mini": "2024-06-30"})
        self.assertEqual(
            eq_mini["history_end_mode"], {"mini": "fixed", "daily": "continuous"}
        )
        self.assertEqual(eq_mini["live"]["schemas"], ["ohlcv-1m", "mbp-1"])
        self.assertEqual(eq_mini["ticks"], {"trades": "off", "mbp1": "live"})

        # C. ThetaData: fixed cutoff + per-item switches & dates (live_trades has NO dates)
        self.update(
            theta="pro",
            theta_history_start="2023-06-01",
            theta_history_end_mode="fixed",
            theta_history_end="2025-12-31",
            theta_items={
                "chain": {
                    "enabled": True,
                    "history_start": "2023-06-01",
                    "history_end": "",
                },
                "daily_oi": {
                    "enabled": True,
                    "history_start": "2023-06-01",
                    "history_end": "",
                },
                "minute_ohlcv": {
                    "enabled": False,
                    "history_start": "",
                    "history_end": "",
                },
                "historical_trade_quote": {
                    "enabled": True,
                    "history_start": "2024-01-01",
                    "history_end": "2025-09-30",
                },
                "eod_greeks": {
                    "enabled": True,
                    "history_start": "2023-06-01",
                    "history_end": "2025-06-30",
                },
                "minute_greeks": {
                    "enabled": True,
                    "history_start": "",
                    "history_end": "",
                },
                "live_trades": {"enabled": True},
            },
        )
        priv_o = policy.materialize(self.cfg, policy.current(self.cfg))
        opt_spec = json.loads(read(priv_o / "options.json"))
        self.assertEqual(opt_spec["tier"], "pro")
        self.assertEqual(opt_spec["history_start"], "2023-06-01")
        self.assertEqual(opt_spec["history_end"], "2025-12-31")
        self.assertEqual(opt_spec["history_end_mode"], "fixed")
        self.assertEqual(opt_spec["ohlc"], "off")
        self.assertEqual(opt_spec["intraday_ohlc"], [])
        self.assertFalse(opt_spec["minute_ohlcv"])
        self.assertTrue(opt_spec["live_trades"])
        self.assertEqual(
            opt_spec["items"]["eod_greeks"]["history_end"],
            "2025-06-30",
        )
        self.assertEqual(
            opt_spec["items"]["historical_trades_quotes"]["history_start"],
            "2024-01-01",
        )
        self.assertEqual(
            opt_spec["items"]["historical_trades_quotes"]["history_end"],
            "2025-09-30",
        )
        self.assertEqual(opt_spec["items"]["live_trades"], {"enabled": True})
        self.assertNotIn("history_start", opt_spec["items"]["live_trades"])
        self.assertNotIn("history_end", opt_spec["items"]["live_trades"])

        # D. IBKR: swapping Index(SPX) vs Futures(ES) live-only vs history-only MUST produce
        #    distinct intent.json AND distinct references.plan() outputs!
        effective_intent = {
            "generation": "a" * 64,
            "policy": "p" * 64,
            "roots": {"futures": ["ES"], "indexes": ["SPX"], "focus": ["SPY"]},
            "focus": ["SPY"],
            "disabled": False,
        }
        contracts_fixture = [
            {
                "symbol": "ES",
                "exchange": "CME",
                "currency": "USD",
                "con_id": 495512551,
                "contract_month": "202703",
                "last_trade_date": "20270319",
                "trading_class": "ES",
                "sec_type": "FUT",
            }
        ]
        # Mode A: Index = live_only, Futures = history_only
        # When Finance submodule is mounted, dynamic Drive intent mode properly forbids
        # static ib_futures via the console form (ib_contract); verify that guard too.
        if self.owner.intent is not None:
            with self.assertRaisesRegex(Refused, "ib_contract"):
                self.update(ib=True, indexes=["SPX"], ib_futures=["ES-20270319"])
        self.update(
            ib=True,
            indexes=["SPX"],
            ib_indi_enabled=True,
            ib_indi_live=True,
            ib_indi_history=False,
            ib_indi_history_start="",
            ib_indi_history_end="",
            ib_futures_enabled=True,
            ib_futures_live=False,
            ib_futures_history=True,
            ib_futures_history_start="2024-02-01",
            ib_futures_history_end="2024-12-31",
        )
        cfg_a = policy.current(self.cfg)
        core_a, refs_a = references.plan(
            {**cfg_a, "ib_futures": ["ES-20270319"]}, contracts_fixture
        )
        self.assertEqual(core_a, ["SPX"])
        self.assertEqual(refs_a, {"ES-20270319": "2024-02-01"})

        # Exercise production_intent.schedule() directly with stub owner for Mode A vs Mode B
        class _StubOwner:
            def __init__(self, root, app_obj, cfg_obj, active_intent):
                self.root = root
                self.app = app_obj
                self.config = cfg_obj
                self.release = REPO
                self.data = root / "data"
                self.data.mkdir(exist_ok=True)
                self.ledger = self.data / "market-radar"
                self.ledger.mkdir(exist_ok=True)
                self.scripts = REPO / "scripts"
                self.bin = root / "bin"
                self.env = {"FINANCE_PYTHON": sys.executable}
                self.jobs = {}
                self.intent = SimpleNamespace(
                    effective=lambda: active_intent,
                    status=lambda: {"mode": "active", "checked": 1, "reason": "ok"},
                )
                self.started = []

            def stop(self, *_names):
                return None

            def job(self, name, cmd, *_args, **_kw):
                self.started.append((name, cmd))
                return "running"

        conn = SimpleNamespace(mode="paper", allowed_account="DU123456")
        owner_a = _StubOwner(self.root, self.app, self.cfg, effective_intent)
        priv_a = private_dir(self.cfg.directory / "production")
        self.assertIsNotNone(intent_mod.schedule(owner_a, cfg_a, conn, priv_a))
        intent_a = json.loads(read(priv_a / "intent.json"))
        self.assertEqual(intent_a["live_roots"], ["SPX"])
        self.assertEqual(intent_a["history_roots"], ["ES"])
        self.assertTrue(intent_a["classes"]["index"]["live"])
        self.assertFalse(intent_a["classes"]["index"]["history"])
        self.assertFalse(intent_a["classes"]["futures"]["live"])
        self.assertTrue(intent_a["classes"]["futures"]["history"])
        self.assertEqual(intent_a["classes"]["futures"]["history_start"], "2024-02-01")
        self.assertEqual(intent_a["classes"]["futures"]["history_end"], "2024-12-31")

        # Mode B (swapped!): Index = history_only, Futures = live_only
        self.update(
            ib=True,
            indexes=["SPX"],
            ib_indi_enabled=True,
            ib_indi_live=False,
            ib_indi_history=True,
            ib_indi_history_start="2024-03-01",
            ib_indi_history_end="2024-11-30",
            ib_futures_enabled=True,
            ib_futures_live=True,
            ib_futures_history=False,
            ib_futures_history_start="",
            ib_futures_history_end="",
        )
        cfg_b = policy.current(self.cfg)
        core_b, refs_b = references.plan(
            {**cfg_b, "ib_futures": ["ES-20270319"]}, contracts_fixture
        )
        self.assertEqual(core_b, ["ES-20270319"])
        self.assertEqual(refs_b, {"SPX": "2024-03-01"})
        owner_b = _StubOwner(self.root, self.app, self.cfg, effective_intent)
        self.assertIsNotNone(intent_mod.schedule(owner_b, cfg_b, conn, priv_a))
        intent_b = json.loads(read(priv_a / "intent.json"))
        self.assertEqual(intent_b["live_roots"], ["ES"])
        self.assertEqual(intent_b["history_roots"], ["SPX"])
        self.assertFalse(intent_b["classes"]["index"]["live"])
        self.assertTrue(intent_b["classes"]["index"]["history"])
        self.assertEqual(intent_b["classes"]["index"]["history_start"], "2024-03-01")
        self.assertEqual(intent_b["classes"]["index"]["history_end"], "2024-11-30")
        self.assertTrue(intent_b["classes"]["futures"]["live"])
        self.assertFalse(intent_b["classes"]["futures"]["history"])
        self.assertNotEqual(intent_a["live_roots"], intent_b["live_roots"])
        self.assertNotEqual(intent_a["history_roots"], intent_b["history_roots"])

    # ------------------------------------------------------------------
    # Review Finding #7: 4-class Equity remote preview, UnifiedEquityCatalog
    # priority in Databento, non-swallowed Drive restore errors, real
    # collector catalog_patrol lifecycle (new listing/retry/halt/delist),
    # and #316 paused external source actually skipped by production_jobs.
    # ------------------------------------------------------------------
    def test_catalog_publish_rechecks_migration_before_schedule_entry_and_writes(self):
        import drive_migration as dm
        import production_jobs as jobs

        drive = InMemoryDrive()
        state = self.secrets / "fresh-host-migration.json"
        pause = self.secrets / dm.UPGRADE_PAUSE_MARKER
        observations = [
            {
                "kind": "new_listing",
                "symbol": "ADD",
                "venue": "XNYS",
                "asset": "stock",
                "effective_date": "2025-03-01",
            }
        ]
        pending = self.root / "data/universe/patrol-observations.json"
        private_dir(pending.parent)
        write(pending, encode(observations))
        (pending.parent / "reference_listings").mkdir()
        for mode in (
            "pending_unlock",
            "preview_only_old_writer_active",
            "pending_unlock_direct_restore",
            "pause",
        ):
            with self.subTest(mode=mode):
                marker = pause if mode == "pause" else state
                write(marker, encode({"state": mode, "business_writes_allowed": False}))
                scheduled = []
                with (
                    patch.object(
                        self.owner,
                        "job",
                        side_effect=lambda name, *a, **k: (
                            scheduled.append(name) or "waiting"
                        ),
                    ),
                    patch.object(self.owner, "done", return_value=False),
                ):
                    self.owner.tick()
                self.assertNotIn("catalog-patrol", scheduled)
                with self.assertRaises(Refused) as refused:
                    jobs.catalog_patrol(self.root, drive=drive)
                self.assertEqual(refused.exception.code, "migration_unlock_required")
                self.assertTrue(pending.is_file())
                self.assertFalse(drive.files)
                marker.unlink()
        real_run = drive.run

        def pause_after_remote_read(*args, **kw):
            contents = real_run(*args, **kw)
            if args[0] == "lsjson":
                write(pause, encode({"active": True}))
            return contents

        with patch.object(drive, "run", side_effect=pause_after_remote_read):
            interrupted = jobs.catalog_patrol(self.root, drive=drive)
        self.assertEqual(interrupted["pending_sync_count"], 1)
        self.assertFalse(drive.files)
        pause.unlink()
        drive.put(
            dm.WRITER_LOCK_PATH,
            encode(
                {
                    "schema": dm.WRITER_LOCK_SCHEMA,
                    "active": True,
                    "host_id": "old-writer",
                }
            ),
        )
        conflict = jobs.catalog_patrol(self.root, drive=drive, observations=[])
        self.assertEqual(conflict["sync_result"]["error"], "writer_conflict")
        self.assertEqual(set(drive.files), {dm.WRITER_LOCK_PATH})
        del drive.files[dm.WRITER_LOCK_PATH]
        resumed = jobs.catalog_patrol(self.root, drive=drive, observations=[])
        self.assertEqual(resumed["pending_sync_count"], 0)
        self.assertEqual(resumed["sync_result"]["status"], "synced")
        self.assertIn(b"ADD", drive.files["data/universe/definitions.csv"])

    def test_finding_7_four_class_equity_preview_patrol_delist_restore_errors_and_external_pause(
        self,
    ):
        import production_jobs

        self._seed_drive_and_creds()
        # 1. UnifiedEquityCatalog takes strict priority over stale eq_definitions
        cat = UnifiedEquityCatalog(self.root)
        t0 = time.time_ns()
        cat.record_new_listing(
            "AAPL",
            "XNAS",
            "stock",
            "2020-01-02",
            first_known_ns=t0,
            source="nasdaq_trader",
        )
        cat.record_new_listing(
            "OLDCO",
            "XNYS",
            "stock",
            "2020-01-02",
            first_known_ns=t0 + 1,
            source="nasdaq_trader",
        )
        self.update(
            databento=True,
            eq_mini_mode="live_only",
            eq_daily=False,
            eq_definitions="STALE,XNYS,stock,2020-01-02,,1710000000000000000,d1",
        )
        priv = policy.materialize(self.cfg, policy.current(self.cfg))
        eq_spec = json.loads(read(priv / "equities.json"))
        self.assertEqual(eq_spec["live"]["symbols"], ["AAPL", "OLDCO"])
        self.assertNotIn("STALE", eq_spec["live"]["symbols"])

        # 2. 4-class remote preview in production_intent includes Equity candidates & quarantine!
        fake_drive_files = {
            "futures-roots.csv": b"root\nES\n",
            "index-roots.csv": b"root\nSPX\n",
            "option-focus-underlyings.csv": b"root\nSPY\n",
            "equity-symbols.csv": b"symbol\nAAPL\nMSFT\nBAD!SYM\n",
        }

        class _IntentDrive:
            def __init__(self, path):
                self.path = path

            def run(self, *args):
                if args[0] == "lsjson":
                    target = args[1]
                    if target == "setup:":
                        return json.dumps(
                            [
                                {
                                    "Name": "config",
                                    "Path": "config",
                                    "ID": "cfg-folder-0001",
                                    "IsDir": True,
                                },
                                {
                                    "Name": "data",
                                    "Path": "data",
                                    "ID": "data-folder-0001",
                                    "IsDir": True,
                                },
                            ]
                        ).encode()
                    if target == "setup:config":
                        return json.dumps(
                            [
                                {
                                    "Name": name,
                                    "Path": name,
                                    "ID": f"id-file-{idx:04d}-abc",
                                    "IsDir": False,
                                    "MimeType": "text/csv",
                                    "Size": len(body),
                                    "ModTime": "2027-01-01T00:00:00Z",
                                    "Hashes": {"md5": hashlib.md5(body).hexdigest()},
                                }
                                for idx, (name, body) in enumerate(
                                    fake_drive_files.items()
                                )
                            ]
                        ).encode()
                if args[0] == "cat":
                    fname = args[1].split("/")[-1]
                    return fake_drive_files[fname]
                raise AssertionError(f"unexpected rclone args: {args}")

        fake_release = self.root / "fake-release-f7"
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
                    "indexes": {"SPX": {}, "VIX": {}},
                    "legacy_indexes": {},
                    "aliases": {},
                    "futures": {"ES": {"depth": 2}},
                    "focus_series": {"SPY": ["SPY"]},
                }
            ),
            encoding="utf-8",
        )
        intent = intent_mod.Intent(
            self.cfg, fake_release, drive=_IntentDrive(self.app.drive.path)
        )
        self.assertEqual(intent.synchronize(), "intent_preview")
        st = intent.status()
        eq_group = st["preview_groups"]["equities"]
        self.assertTrue(eq_group["remote_staged"])
        self.assertEqual(eq_group["source_file"], "config/equity-symbols.csv")
        self.assertEqual(eq_group["candidate"], ["AAPL", "MSFT"])
        self.assertEqual(eq_group["added"], ["MSFT"])
        self.assertEqual(eq_group["removed"], ["OLDCO"])
        self.assertEqual(eq_group["unchanged"], ["AAPL"])
        self.assertEqual(len(eq_group["quarantined"]), 1)
        self.assertEqual(eq_group["quarantined"][0]["symbol"], "BAD!SYM")
        self.assertIn("equities", st["diff"])

        # 3. Drive connect auto-restore MUST NOT swallow permission_denied / read_failed!
        def _run_drive_with_restore_effect(effect):
            # The additional format preflight must also use the isolated test Drive.
            with (
                patch.object(Drive, "run", side_effect=InMemoryDrive().run),
                patch.object(Drive, "listing", return_value=[]),
                patch(
                    "production_catalog.discover_drive_layout",
                    return_value={
                        "layout_mode": "standard",
                        "directories": {"universe": {"status": "present"}},
                        "external_sources": [],
                        "anomalies": [],
                    },
                ),
                patch.object(
                    UnifiedEquityCatalog, "auto_restore_from_drive", side_effect=effect
                ),
            ):
                return self.app.dispatch(
                    "drive",
                    {"profile": base.DRIVE.decode()},
                    self.cfg.revision(),
                    self.session,
                )

        res_perm = _run_drive_with_restore_effect(Refused("permission_denied"))
        self.assertEqual(res_perm["catalogRestore"]["status"], "permission_denied")
        layout_after = json.loads(read(self.root / "run/production/drive-layout.json"))
        self.assertEqual(layout_after["auto_restore"]["status"], "permission_denied")
        self.assertEqual(
            UnifiedEquityCatalog(self.root).summary()["restore_state"],
            "permission_denied",
        )

        res_err = _run_drive_with_restore_effect(OSError("drive timeout"))
        self.assertEqual(res_err["catalogRestore"]["status"], "read_failed")
        self.assertEqual(
            UnifiedEquityCatalog(self.root).summary()["restore_state"], "read_failed"
        )

        # 4. Real collector catalog_patrol(): new listing -> offline retry -> halt (no delist)
        #    -> confirmed delisting removes OLDCO from equities.json live.symbols -> Host B rebuild!
        sim_drive = InMemoryDrive()
        sim_drive.offline = True
        p1 = production_jobs.catalog_patrol(
            self.root,
            drive=sim_drive,
            observations=[
                {
                    "kind": "new_listing",
                    "symbol": "NEWIPO",
                    "venue": "XNAS",
                    "asset": "stock",
                    "effective_date": "2024-06-01",
                    "source": "exchange_feed",
                }
            ],
        )
        self.assertEqual(p1["new_listings"], ["NEWIPO"])
        self.assertEqual(p1["sync_result"]["status"], "retry_pending")
        self.assertIn(
            "NEWIPO", json.loads(read(priv / "equities.json"))["live"]["symbols"]
        )

        # Drive reconnects + halt/missing_row observed on OLDCO -> sync succeeds & OLDCO NOT delisted
        sim_drive.offline = False
        p2 = production_jobs.catalog_patrol(
            self.root,
            drive=sim_drive,
            observations=[
                {"kind": "halt", "symbol": "OLDCO"},
                {"kind": "missing_row", "symbol": "OLDCO"},
            ],
        )
        self.assertEqual(len(p2["anomalies_recorded"]), 2)
        self.assertEqual(p2["delistings"], [])
        self.assertEqual(p2["sync_result"]["status"], "synced")
        self.assertIn(
            "OLDCO", json.loads(read(priv / "equities.json"))["live"]["symbols"]
        )

        # Confirmed delisting on OLDCO -> OLDCO removed from equities.json live.symbols,
        # synced to Drive, and preserved for pre-delist point-in-time queries on clean Host B!
        p3 = production_jobs.catalog_patrol(
            self.root,
            drive=sim_drive,
            observations=[
                {
                    "kind": "delisted",
                    "symbol": "OLDCO",
                    "venue": "XNYS",
                    "delist_date": "2025-02-15",
                    "confirmed_by": "exchange_notice",
                }
            ],
        )
        self.assertEqual(p3["delistings"], ["OLDCO"])
        self.assertEqual(p3["sync_result"]["status"], "synced")
        eq_after_delist = json.loads(read(priv / "equities.json"))
        self.assertNotIn("OLDCO", eq_after_delist["live"]["symbols"])
        self.assertEqual(eq_after_delist["live"]["symbols"], ["AAPL", "NEWIPO"])
        self.assertIn(
            "OLDCO,XNYS,stock,2020-01-02,2025-02-15",
            read(priv / "definitions.csv").decode(),
        )

        with tempfile.TemporaryDirectory() as tmp_b:
            host_b = Path(tmp_b)
            cat_b = UnifiedEquityCatalog(host_b)
            rb = cat_b.auto_restore_from_drive(sim_drive)
            self.assertEqual(rb["status"], "restored")
            self.assertEqual(len(cat_b.point_in_time_query("OLDCO", "2025-02-10")), 1)
            self.assertNotIn("OLDCO", cat_b.live_symbols("2025-03-01"))
            self.assertEqual(cat_b.live_symbols("2025-03-01"), ["AAPL", "NEWIPO"])

        # 5. #316 paused external source MUST be skipped by production_jobs._macro_checkpoint()!
        self.update(
            macro_source="auto",
            macro_license="private-macro",
            macro_until="2028-12-31",
        )
        self.invoke("external-source-toggle", source="fed", paused=True)
        self.assertIn("fed", policy.current(self.cfg)["external_source_paused"])
        policy.materialize(self.cfg, policy.current(self.cfg))
        rclone_targets: list[str] = []

        class _FakeRepo:
            def __init__(self, rdir):
                self.root = rdir
                self.root.mkdir(parents=True, exist_ok=True)

            def active(self):
                return None

        class _FakeMacroArchive:
            def __init__(self, path):
                self.settings = json.loads(read(path))
                self.cache = Path(self.settings["cache"])
                self.repos = {}

            def source(self, alias):
                return self.settings["series"][alias]["source"]

            def resume(self, alias):
                return {"status": "idle"}

            def _open(self, alias):
                repo = self.repos.setdefault(alias, _FakeRepo(self.root_dir / alias))
                return repo

            root_dir = self.root / "cache/macro-test"

        def _fake_rclone(cmd, **_kw):
            target = cmd[-1] if "--max-depth" not in cmd else cmd[cmd.index("lsf") + 1]
            rclone_targets.append(target)
            norm = target.rstrip("/")
            if norm == "setup:":
                out = b"config/\ndata/\n"
            elif norm == "setup:data":
                out = b"macro/\nfundamentals/\n"
            elif norm == "setup:data/macro":
                out = b"fed/\nfred/\n"
            elif norm == "setup:data/fundamentals":
                out = b""
            else:
                out = b""
            return SimpleNamespace(stdout=out, stderr=b"", returncode=0)

        fake_mod = SimpleNamespace(MacroArchive=_FakeMacroArchive)
        with (
            patch("production_jobs.import_module", return_value=fake_mod),
            patch("production_jobs.subprocess.run", side_effect=_fake_rclone),
        ):
            production_jobs._macro_checkpoint(self.root)
        status_report = json.loads(
            read(self.root / "run/production/macro-import-status.json")
        )
        self.assertEqual(status_report["sources"]["fed"]["status"], "paused")
        self.assertFalse(
            any("data/macro/fed" in t for t in rclone_targets), rclone_targets
        )
        self.assertTrue(
            any("data/macro/fred" in t for t in rclone_targets), rclone_targets
        )

    # ------------------------------------------------------------------
    # Review Finding #8: Strategy-derived trade targets automatically drive
    # private-subaccounts/routes-{channel}.json (account-routes.v1), update
    # on rebind, exclude reference inputs (VIX), and block ambiguous contracts.
    # ------------------------------------------------------------------
    def test_finding_8_strategy_derived_routes_auto_sync_rebind_vix_isolation_and_ambiguity_block(
        self,
    ):
        import sqlite3

        sup = self.app.strategy.subaccounts
        workers = sup.workers
        # Seed local non-display execution grant (required by AccountWorkers.save_derived)
        lab_dir = private_dir(self.root / "lab")
        quote_dir = private_dir(self.root / "lab/quotes")
        workers.grant = lab_dir / "execution-grant.json"
        write(
            workers.grant,
            encode(
                {
                    "directory": str(quote_dir),
                    "license": "private-equities",
                    "version": "v1",
                    "schema": "mbp-1",
                    "non_display_execution": True,
                }
            ),
        )
        # Seed real subaccounts SQLite schema & entity/sub-account binding
        ledger_path = sup.ledger_path("paper")
        private_dir(ledger_path.parent)
        with sqlite3.connect(ledger_path) as db:
            db.executescript(
                """
                CREATE TABLE IF NOT EXISTS entity_accounts(
                    account_id TEXT PRIMARY KEY,
                    environment TEXT NOT NULL
                );
                CREATE TABLE IF NOT EXISTS virtual_sub_accounts(
                    account_id TEXT NOT NULL,
                    sub_account_id TEXT NOT NULL,
                    PRIMARY KEY(account_id, sub_account_id)
                );
                CREATE TABLE IF NOT EXISTS subaccount_strategy_bindings(
                    account_id TEXT NOT NULL,
                    sub_account_id TEXT NOT NULL,
                    strategy_id TEXT NOT NULL,
                    strategy_version TEXT NOT NULL,
                    strategy_digest TEXT NOT NULL,
                    binding_revision INTEGER NOT NULL,
                    switch_state TEXT NOT NULL,
                    PRIMARY KEY(account_id, sub_account_id)
                );
                INSERT INTO entity_accounts(account_id, environment) VALUES('ent-paper', 'paper');
                INSERT INTO virtual_sub_accounts(account_id, sub_account_id) VALUES('ent-paper', 'sub_1');
                INSERT INTO subaccount_strategy_bindings(
                    account_id, sub_account_id, strategy_id, strategy_version, strategy_digest, binding_revision, switch_state
                ) VALUES('ent-paper', 'sub_1', 'strat_spy', 'v1', 'dig-1', 1, 'enabled');
                """
            )
        ledger_path.chmod(0o600)
        # Seed local resolved-contracts.json (no manual conId import!)
        write(
            sup.path.parent / "resolved-contracts.json",
            encode(
                {
                    "SPY.ARCX": 756733,
                    "QQQ.XNAS": 320227571,
                    "VIX": 13455763,
                    "SPX": 416904,
                    "AMBIG.XNYS": [101, 102],
                }
            ),
        )
        specs_path = sup.path.parent / "strategy-specs.json"

        # 1. Bind strategy trading SPY.ARCX + referencing VIX -> auto-generates routes-paper.json!
        write(
            specs_path,
            encode(
                {
                    "strat_spy": {
                        "version": "v1",
                        "trade_targets": ["SPY.ARCX"],
                        "reference_inputs": ["VIX"],
                    }
                }
            ),
        )
        res1 = sup.sync_derived_routes("paper", "ent-paper")
        self.assertEqual(res1["status"], "synced")
        self.assertEqual(res1["contracts"], {"SPY.ARCX": 756733})
        route_file = workers.routes["paper"]
        self.assertTrue(route_file.is_file())
        saved1 = json.loads(read(route_file))
        self.assertEqual(saved1["schema"], "account-routes.v1")
        self.assertEqual(saved1["contracts"], {"SPY.ARCX": 756733})
        self.assertNotIn("VIX", saved1["contracts"])
        self.assertEqual(workers.route("paper")[0]["contracts"], {"SPY.ARCX": 756733})

        # 2. Rebind strategy to QQQ.XNAS + referencing VIX/SPX -> routes-paper.json updates automatically!
        with sqlite3.connect(ledger_path) as db:
            db.execute(
                """UPDATE subaccount_strategy_bindings
                   SET strategy_id='strat_qqq', strategy_version='v2', strategy_digest='dig-2', binding_revision=2
                   WHERE account_id='ent-paper' AND sub_account_id='sub_1'"""
            )
        write(
            specs_path,
            encode(
                {
                    "strat_qqq": {
                        "version": "v2",
                        "trade_targets": ["QQQ.XNAS"],
                        "reference_inputs": ["VIX", "SPX"],
                    }
                }
            ),
        )
        res2 = sup.sync_derived_routes("paper", "ent-paper")
        self.assertEqual(res2["status"], "synced")
        self.assertEqual(res2["contracts"], {"QQQ.XNAS": 320227571})
        saved2 = json.loads(read(route_file))
        self.assertEqual(saved2["contracts"], {"QQQ.XNAS": 320227571})
        self.assertNotIn("SPY.ARCX", saved2["contracts"])
        self.assertNotIn("VIX", saved2["contracts"])
        self.assertNotIn("SPX", saved2["contracts"])

        # 3. Ambiguous target contract -> blocks orders & removes route!
        with sqlite3.connect(ledger_path) as db:
            db.execute(
                """UPDATE subaccount_strategy_bindings
                   SET strategy_id='strat_ambig', strategy_version='v3', strategy_digest='dig-3', binding_revision=3
                   WHERE account_id='ent-paper' AND sub_account_id='sub_1'"""
            )
        write(
            specs_path,
            encode(
                {
                    "strat_ambig": {
                        "version": "v3",
                        "trade_targets": ["AMBIG.XNYS"],
                        "reference_inputs": ["VIX"],
                    }
                }
            ),
        )
        res3 = sup.sync_derived_routes("paper", "ent-paper")
        self.assertEqual(res3["status"], "blocked")
        self.assertIn("contract_ambiguous", res3["block_reasons"])
        self.assertFalse(route_file.exists())

        # 4. Unbinding an active strategy clears routes-paper.json cleanly
        with sqlite3.connect(ledger_path) as db:
            db.execute(
                """UPDATE subaccount_strategy_bindings
                   SET strategy_id='strat_qqq', strategy_version='v2', strategy_digest='dig-2', binding_revision=4
                   WHERE account_id='ent-paper' AND sub_account_id='sub_1'"""
            )
        write(
            specs_path,
            encode(
                {
                    "strat_qqq": {
                        "version": "v2",
                        "trade_targets": ["QQQ.XNAS"],
                        "reference_inputs": ["VIX"],
                    }
                }
            ),
        )
        self.assertEqual(
            sup.sync_derived_routes("paper", "ent-paper")["status"], "synced"
        )
        self.assertTrue(route_file.exists())
        with sqlite3.connect(ledger_path) as db:
            db.execute("DELETE FROM subaccount_strategy_bindings")
        res4 = sup.sync_derived_routes("paper", "ent-paper")
        self.assertEqual(res4["status"], "cleared")
        self.assertFalse(route_file.exists())

    def test_recheck_4_legacy_history_migration_remote_upload_uncached_readback_and_failure_rollback(
        self,
    ):
        """Recheck #4 (P0): default migrate_legacy_history MUST upload to target remote, read back uncached via rclone, run Finance + keyless research checks, and abort cleanly on any failure."""
        self._seed_drive_and_creds()
        legacy_cfg = dict(policy.current(self.cfg))
        legacy_cfg.pop("history_encryption", None)
        legacy_cfg["primary"] = "folder-legacy-crypt-prim-4"
        legacy_cfg["backup"] = "folder-legacy-crypt-bak-4"
        legacy_cfg["password"] = "synthetic-v111-obfuscated-pass"
        write(self.cfg.directory / "production.json", encode(legacy_cfg))
        priv_legacy = policy.materialize(self.cfg, policy.current(self.cfg))
        self.assertIn(
            "type = crypt", read(priv_legacy / "history.conf").decode("utf-8")
        )

        legacy_remote = {
            "ibkr/2024-01-02/SPX.parquet": _valid_parquet(b"spx-bars-20240102"),
            "databento/2024-01-02/AAPL.parquet": _valid_parquet(b"aapl-bars-20240102"),
        }
        target_folder_id = "folder-plaintext-target-new-004"
        target_remote: dict[str, bytes] = {}
        calls_log: list[tuple[str, str, str]] = []
        fault_mode: dict[str, str] = {"mode": "none"}

        def _rclone_transport(cmd, **_kw):
            conf_path = Path(cmd[cmd.index("--config") + 1])
            conf_text = conf_path.read_text(encoding="utf-8")
            is_crypt = "type = crypt" in conf_text
            if not is_crypt:
                self.assertIn(f"root_folder_id = {target_folder_id}", conf_text)
                self.assertNotIn("password", conf_text)
            side = "legacy" if is_crypt else "target"
            op = cmd[cmd.index("--drive-skip-shortcuts") + 1]
            arg = cmd[cmd.index(op) + 1] if cmd.index(op) + 1 < len(cmd) else ""
            calls_log.append((side, op, arg))

            if op == "copyto":
                self.assertEqual(side, "target")
                src = Path(cmd[cmd.index("copyto") + 1])
                dst = cmd[cmd.index("copyto") + 2].removeprefix("history:")
                if fault_mode["mode"] == "upload_abort" and dst.endswith(
                    "AAPL.parquet"
                ):
                    raise subprocess.CalledProcessError(1, cmd)
                target_remote[dst] = src.read_bytes()
                return Mock(stdout=b"", returncode=0)

            if op == "lsf":
                store = legacy_remote if is_crypt else target_remote
                keys = sorted(store)
                if side == "target" and fault_mode["mode"] == "missing_remote_file":
                    keys = [k for k in keys if not k.endswith("AAPL.parquet")]
                return Mock(
                    stdout=("\n".join(keys) + ("\n" if keys else "")).encode(),
                    returncode=0,
                )

            if op == "cat":
                rel = cmd[cmd.index("cat") + 1].removeprefix("history:")
                store = legacy_remote if is_crypt else target_remote
                if rel not in store:
                    raise subprocess.CalledProcessError(3, cmd)
                payload = store[rel]
                if (
                    side == "target"
                    and fault_mode["mode"] == "corrupt_readback"
                    and rel.endswith("SPX.parquet")
                ):
                    payload = payload[:-8] + b"CORR" + payload[-4:]
                return Mock(stdout=payload, returncode=0)

            raise AssertionError(f"unexpected rclone command: {cmd}")

        prod = self.owner

        # Failure 1: upload interrupted -> switched=False & legacy crypt untouched
        fault_mode["mode"] = "upload_abort"
        with patch("production_service.subprocess.run", side_effect=_rclone_transport):
            res_abort = prod.migrate_legacy_history(target_primary=target_folder_id)
        self.assertEqual(res_abort["status"], "failed")
        self.assertFalse(res_abort["switched"])
        self.assertTrue(res_abort["legacy_encrypted"])
        self.assertEqual(
            policy.effective_history_encryption(self.cfg, policy.current(self.cfg)),
            "legacy_crypt",
        )
        self.assertIn(
            "type = crypt", read(priv_legacy / "history.conf").decode("utf-8")
        )

        # Failure 2: target remote missing file on lsf -> Refused(migration_verify) & legacy intact
        target_remote.clear()
        fault_mode["mode"] = "missing_remote_file"
        with (
            patch("production_service.subprocess.run", side_effect=_rclone_transport),
            self.assertRaisesRegex(Refused, "migration_verify"),
        ):
            prod.migrate_legacy_history(target_primary=target_folder_id)
        self.assertEqual(
            policy.effective_history_encryption(self.cfg, policy.current(self.cfg)),
            "legacy_crypt",
        )
        self.assertIn(
            "type = crypt", read(priv_legacy / "history.conf").decode("utf-8")
        )

        # Failure 3: target remote returns corrupted bytes even though local staging is intact
        target_remote.clear()
        fault_mode["mode"] = "corrupt_readback"
        with patch("production_service.subprocess.run", side_effect=_rclone_transport):
            res_corrupt = prod.migrate_legacy_history(target_primary=target_folder_id)
        self.assertEqual(res_corrupt["status"], "failed")
        self.assertFalse(res_corrupt["switched"])
        self.assertEqual(
            policy.effective_history_encryption(self.cfg, policy.current(self.cfg)),
            "legacy_crypt",
        )

        # Success: full default path (NO callback overrides!) uploads partitions + manifest,
        # verifies uncached remote readback even if local staging is wiped mid-flight, and switches.
        target_remote.clear()
        calls_log.clear()
        fault_mode["mode"] = "none"
        stage_dir = self.root / "data/history-plaintext-staging"

        def _rclone_wipe_local_after_manifest(cmd, **kw):
            out = _rclone_transport(cmd, **kw)
            op = cmd[cmd.index("--drive-skip-shortcuts") + 1]
            if op == "copyto" and cmd[cmd.index("copyto") + 2].endswith(
                "manifest.v1.json"
            ):
                # Wipe local staging files BEFORE Finance & Research readers verify!
                # Proves BOTH readers pull fresh bytes from target remote, never local cache.
                for p in stage_dir.rglob("*.parquet"):
                    p.unlink()
            return out

        hs_mod = REPO / "finance/python/fertile_finance/data_layer/history_storage.py"
        finance_supports_plaintext = (
            not hs_mod.is_file()
            or "plaintext Drive" in hs_mod.read_text(encoding="utf-8")
        )
        if not finance_supports_plaintext:
            # Mounted locked Finance (pre-#461) cannot open plaintext Drive history.conf yet:
            # formal Finance reader verification MUST fail closed and keep legacy crypt intact!
            with (
                patch(
                    "production_service.subprocess.run",
                    side_effect=_rclone_wipe_local_after_manifest,
                ),
                self.assertRaisesRegex(Refused, "migration_verify"),
            ):
                prod.migrate_legacy_history(target_primary=target_folder_id)
            self.assertEqual(
                policy.effective_history_encryption(self.cfg, policy.current(self.cfg)),
                "legacy_crypt",
            )
            self.assertIn(
                "type = crypt", read(priv_legacy / "history.conf").decode("utf-8")
            )
            return

        with patch(
            "production_service.subprocess.run",
            side_effect=_rclone_wipe_local_after_manifest,
        ):
            res_ok = prod.migrate_legacy_history(target_primary=target_folder_id)

        self.assertEqual(res_ok["status"], "switched")
        self.assertTrue(res_ok["switched"])
        self.assertTrue(res_ok["remote_uploaded"])
        self.assertTrue(res_ok["remote_readback_verified"])
        self.assertTrue(res_ok["finance_reader_verified"])
        self.assertTrue(res_ok["research_reader_verified"])
        self.assertEqual(res_ok["target_primary"], target_folder_id)
        self.assertEqual(
            set(target_remote),
            {
                "manifest.v1.json",
                "ibkr/2024-01-02/SPX.parquet",
                "databento/2024-01-02/AAPL.parquet",
            },
        )
        # Verify target remote actually received copyto, lsf, and multiple uncached cat calls
        target_ops = [op for side, op, _ in calls_log if side == "target"]
        self.assertGreaterEqual(target_ops.count("copyto"), 3)
        self.assertGreaterEqual(target_ops.count("lsf"), 1)
        self.assertGreaterEqual(target_ops.count("cat"), 8)
        # Verify active history.conf is pure plaintext pointing to target_folder_id
        active_conf = read(self.cfg.directory / "production/history.conf").decode(
            "utf-8"
        )
        self.assertIn(f"root_folder_id = {target_folder_id}", active_conf)
        self.assertNotIn("type = crypt", active_conf)
        self.assertNotIn("password", active_conf)
        self.assertTrue(
            (self.cfg.directory / "production/history.legacy-crypt.conf").is_file()
        )
        self.assertFalse(
            (
                self.cfg.directory / "production/history.plaintext-candidate.conf"
            ).exists()
        )

    def test_recheck_7_tick_preview_capabilities_validation_and_legacy_downgrade(self):
        """Recheck #7 (P1): live Trades & MBP-1 both reported available; historical Trades/MBP-1 rejected on save and safely downgraded with notice on legacy load."""
        self._seed_drive_and_creds()
        self.update(
            databento=True,
            eq_mini_mode="live_only",
            eq_tick_trades_mode="live",
            eq_tick_mbp1_mode="live",
            eq_definitions="AAPL,XNAS,stock,2020-01-02,,1710000000000000000,d1",
        )
        cfg = policy.current(self.cfg)
        plan = market.equity_collection_plan(cfg)
        # Preview MUST report live Trades AND live MBP-1 as supported/available, matching equities.json!
        self.assertEqual(plan["live_schemas"], ["ohlcv-1m", "mbp-1", "trades"])
        self.assertEqual(plan["history_schemas"], [])
        self.assertTrue(plan["ticks"]["trades"]["live_supported"])
        self.assertFalse(plan["ticks"]["trades"]["history_supported"])
        self.assertTrue(plan["ticks"]["trades"]["supported_by_adapter"])
        self.assertEqual(plan["ticks"]["trades"]["status"], "live_available")
        self.assertTrue(plan["ticks"]["mbp1"]["live_supported"])
        self.assertFalse(plan["ticks"]["mbp1"]["history_supported"])
        self.assertTrue(plan["ticks"]["mbp1"]["supported_by_adapter"])
        self.assertEqual(plan["ticks"]["mbp1"]["status"], "live_available")

        priv = policy.materialize(self.cfg, cfg)
        eq_spec = json.loads(read(priv / "equities.json"))
        self.assertEqual(eq_spec["live"]["schemas"], plan["live_schemas"])

        # Saving historical Trades or historical MBP-1 MUST be refused by backend validation!
        for field_name in ("eq_tick_trades_mode", "eq_tick_mbp1_mode"):
            for bad_mode in ("history", "live_and_history"):
                with self.subTest(field=field_name, mode=bad_mode):
                    with self.assertRaisesRegex(Refused, "market_grant") as ctx:
                        self.update(**{field_name: bad_mode})
                    self.assertTrue(
                        any(
                            "暂不支持历史逐笔/盘口回补" in d.get("reason", "")
                            for d in ctx.exception.details
                        )
                    )

        # Legacy persisted config with historical tick modes -> safely downgraded with explicit notices (never silent!)
        legacy_disk = dict(cfg)
        legacy_disk["eq_tick_trades_mode"] = "live_and_history"
        legacy_disk["eq_tick_mbp1_mode"] = "history"
        write(self.cfg.directory / "production.json", encode(legacy_disk))
        loaded = policy.current(self.cfg)
        self.assertEqual(loaded["eq_tick_trades_mode"], "live")
        self.assertEqual(loaded["eq_tick_mbp1_mode"], "off")
        self.assertFalse(loaded["eq_l1"])
        summ = policy.summary(self.cfg)
        notices = summ["legacy_history_tick_notices"]
        self.assertEqual(len(notices), 2)
        self.assertEqual(
            {n["field"] for n in notices}, {"eq_tick_trades_mode", "eq_tick_mbp1_mode"}
        )
        self.assertEqual(
            summ["equity_plan"]["ticks"]["legacy_history_tick_notices"], notices
        )

    def test_recheck_8_upstream_auto_discovery_new_listing_offline_retry_delist_and_host_b_rebuild(
        self,
    ):
        """Recheck #8 Part 1 (P1): upstream snapshots/notices auto-discover new listings & delistings WITHOUT manual patrol-observations.json, handle offline retry & halts, rematerialize equities.json, and rebuild on fresh Host B."""
        import production_jobs

        self._seed_drive_and_creds()
        fake_drive = InMemoryDrive()
        t0 = time.time_ns()

        # Seed baseline AAPL in catalog and sync to Drive (Host A)
        cat_a = UnifiedEquityCatalog(self.root)
        cat_a.record_new_listing(
            "AAPL", "XNAS", "stock", "2020-01-02", first_known_ns=t0, source="seed"
        )
        self.assertEqual(cat_a.sync_to_drive(fake_drive)["status"], "synced")

        self.update(
            databento=True,
            eq_mini_mode="live_and_history",
            eq_mini_start="2024-01-01",
            eq_tick_trades_mode="live",
        )
        # Ensure NO manual patrol-observations.json exists anywhere!
        obs_file = self.root / "data/universe/patrol-observations.json"
        self.assertFalse(obs_file.exists())

        # 1. Upstream Nasdaq Trader directory snapshot arrives with new listing NEWIPO (no manual patrol file!)
        ref_dir = self.root / "data/universe/reference_listings"
        ref_dir.mkdir(parents=True, exist_ok=True)
        (ref_dir / "nasdaqlisted.txt").write_text(
            "Symbol|Security Name|Market Category|Test Issue|Financial Status|Round Lot Size|ETF|NextShares\n"
            "AAPL|Apple Inc|Q|N|N|100|N|N\n"
            "NEWIPO|New IPO Corp|Q|N|N|100|N|N\n"
            "ZVZZT|Test Security|Q|Y|N|100|N|N\n"
            "File Creation Time: 0102202708:00|||||||\n",
            encoding="utf-8",
        )
        p1 = production_jobs.catalog_patrol(self.root, drive=fake_drive)
        self.assertEqual(p1["new_listings"], ["NEWIPO"])
        self.assertNotIn("ZVZZT", p1["active_symbols"])
        self.assertEqual(p1["sync_result"]["status"], "synced")
        self.assertTrue(p1["equities_rematerialized"])
        self.assertIn("nasdaq_trader:nasdaqlisted.txt", p1["discovered_sources"])
        eq1 = json.loads(read(self.cfg.directory / "production/equities.json"))
        self.assertEqual(sorted(eq1["live"]["symbols"]), ["AAPL", "NEWIPO"])

        # 2. Network outage while second upstream IPO (IPO2) arrives -> pending_sync locally,
        #    then recovers after restart without losing discovery!
        fake_drive.offline = True
        (ref_dir / "nasdaqlisted.txt").write_text(
            "Symbol|Security Name|Market Category|Test Issue|Financial Status|Round Lot Size|ETF|NextShares\n"
            "AAPL|Apple Inc|Q|N|N|100|N|N\n"
            "NEWIPO|New IPO Corp|Q|N|N|100|N|N\n"
            "IPO2|Second IPO|Q|N|N|100|N|N\n",
            encoding="utf-8",
        )
        p2 = production_jobs.catalog_patrol(self.root, drive=fake_drive)
        self.assertEqual(p2["new_listings"], ["IPO2"])
        self.assertEqual(p2["sync_result"]["status"], "retry_pending")
        self.assertGreater(p2["pending_sync_count"], 0)

        # Recover Drive -> next patrol automatically retries & syncs IPO2 to Drive
        fake_drive.offline = False
        p2_retry = production_jobs.catalog_patrol(self.root, drive=fake_drive)
        self.assertEqual(p2_retry["sync_result"]["status"], "synced")
        self.assertEqual(p2_retry["pending_sync_count"], 0)

        # 3. Single missing row (AAPL omitted from snapshot) + halt notice MUST NOT delist!
        (ref_dir / "nasdaqlisted.txt").write_text(
            "Symbol|Security Name|Market Category|Test Issue|Financial Status|Round Lot Size|ETF|NextShares\n"
            "NEWIPO|New IPO Corp|Q|N|N|100|N|N\n"
            "IPO2|Second IPO|Q|N|N|100|N|N\n",
            encoding="utf-8",
        )
        (ref_dir / "listing-notices.json").write_text(
            json.dumps(
                {
                    "schema": "listing-notices.v1",
                    "notices": [
                        {
                            "action": "halt",
                            "symbol": "NEWIPO",
                            "venue": "XNAS",
                            "detail": "LULD volatility halt",
                        }
                    ],
                }
            ),
            encoding="utf-8",
        )
        p3 = production_jobs.catalog_patrol(self.root, drive=fake_drive)
        self.assertEqual(p3["delistings"], [])
        self.assertIn("AAPL", p3["active_symbols"])
        self.assertIn("NEWIPO", p3["active_symbols"])
        self.assertIn("AAPL", p3["anomalies_recorded"])
        self.assertIn("NEWIPO", p3["anomalies_recorded"])

        # 4. Confirmed delisting notice for NEWIPO -> auto-delists, syncs Drive, removes from live equities.json!
        delist_day = str(market.market_day())
        (ref_dir / "listing-notices.json").write_text(
            json.dumps(
                {
                    "schema": "listing-notices.v1",
                    "notices": [
                        {
                            "action": "delist",
                            "symbol": "NEWIPO",
                            "venue": "XNAS",
                            "delist_date": delist_day,
                            "confirmed_by": "nasdaq_official_delist_notice_2027",
                        }
                    ],
                }
            ),
            encoding="utf-8",
        )
        p4 = production_jobs.catalog_patrol(self.root, drive=fake_drive)
        self.assertEqual(p4["delistings"], ["NEWIPO"])
        self.assertNotIn("NEWIPO", p4["active_symbols"])
        self.assertIn("NEWIPO", p4["delisted_symbols"])
        self.assertEqual(p4["sync_result"]["status"], "synced")
        self.assertTrue(p4["equities_rematerialized"])
        eq4 = json.loads(read(self.cfg.directory / "production/equities.json"))
        self.assertNotIn("NEWIPO", eq4["live"]["symbols"])
        self.assertIn("AAPL", eq4["live"]["symbols"])
        self.assertIn("IPO2", eq4["live"]["symbols"])
        # Definitions CSV still retains NEWIPO with delist_date for historical backfill!
        defs_csv = read(self.cfg.directory / "production/definitions.csv").decode(
            "utf-8"
        )
        self.assertIn(f"NEWIPO,XNAS,stock,{delist_day},{delist_day},", defs_csv)

        # 5. Fresh empty Host B restores from Drive -> can query pre-delisting history & does NOT subscribe NEWIPO live
        with tempfile.TemporaryDirectory() as tmp_b:
            host_b = Path(tmp_b)
            cat_b = UnifiedEquityCatalog(host_b)
            restore_b = cat_b.auto_restore_from_drive(fake_drive)
            self.assertEqual(restore_b["status"], "restored")
            sum_b = cat_b.summary()
            self.assertEqual(sorted(sum_b["active_symbols"]), ["AAPL", "IPO2"])
            self.assertEqual(sum_b["delisted_symbols"], ["NEWIPO"])
            private_dir(host_b / "secrets")
            b_priv = private_dir(host_b / "secrets/production")
            b_key = host_b / "secrets/databento-key"
            write(b_key, b"db-synthetic-key-b")
            market.materialize(policy.current(self.cfg), b_priv, b_key, policy.save)
            b_eq = json.loads(read(b_priv / "equities.json"))
            self.assertNotIn("NEWIPO", b_eq["live"]["symbols"])
            self.assertEqual(sorted(b_eq["live"]["symbols"]), ["AAPL", "IPO2"])
            b_rows = market.definitions(cat_b.export_definitions_csv(), verified=True)
            self.assertTrue(
                any(r[0] == "NEWIPO" and r[4] == delist_day for r in b_rows)
            )

    def test_recheck_8_auto_unique_contract_resolution_without_manual_conid_file(self):
        """Recheck #8 Part 2 (P1): resolve unique strategy trade_targets from Finance ContractCatalog & provider hook WITHOUT manual resolved-contracts.json; exclude VIX, handle rebind, block unresolved & ambiguous."""
        from host_account_workers import AccountWorkers
        from host_subaccounts import DualChannelSubAccountSupervisor

        lab_dir = self.root / "lab"
        lab_dir.mkdir(mode=0o700, exist_ok=True)
        quote_dir = self.root / "quotes"
        quote_dir.mkdir(mode=0o700, exist_ok=True)
        write(
            lab_dir / "execution-grant.json",
            encode(
                {
                    "directory": str(quote_dir),
                    "license": "private-equities",
                    "version": "v1",
                    "schema": "mbp-1",
                    "non_display_execution": True,
                }
            ),
        )
        strategy_stub = SimpleNamespace(
            root=self.root,
            config=self.cfg,
            release=REPO,
            settings={"FERTILE_LAB_ROOT": str(lab_dir)},
            base=("live", self.root / "data"),
            session=None,
        )
        sup = DualChannelSubAccountSupervisor(strategy_stub)
        sup.path = self.root / "data/private-subaccounts/subaccounts.sqlite3"
        sup.path.parent.mkdir(parents=True, mode=0o700, exist_ok=True)
        workers = AccountWorkers(strategy_stub, sup.path, enabled=True, requested=False)
        sup.workers = workers

        # Verify ZERO manual resolved-contracts.json exists anywhere!
        for p in (
            sup.path.parent / "resolved-contracts.json",
            sup.data / "market-radar/resolved-contracts.json",
            self.root / "data/market-radar/resolved-contracts.json",
        ):
            self.assertFalse(p.exists())

        # Populate production host verified IBKR ContractCatalog SQLite (same schema as Finance ContractCatalog)
        contracts_db = self.root / "data/market-radar/contracts.sqlite"
        contracts_db.parent.mkdir(parents=True, exist_ok=True)
        now_ns = time.time_ns()
        far_future_ns = now_ns + 365 * 86400 * 10**9
        with sqlite3.connect(contracts_db) as cdb:
            cdb.executescript(
                """
                CREATE TABLE contract_specs(
                    version TEXT PRIMARY KEY, identity TEXT NOT NULL, asset TEXT NOT NULL,
                    source TEXT NOT NULL, source_id TEXT NOT NULL, underlying TEXT NOT NULL,
                    effective INTEGER NOT NULL, until_ns INTEGER NOT NULL,
                    available INTEGER NOT NULL, revision INTEGER NOT NULL, body BLOB NOT NULL
                );
                """
            )
            specs_rows = [
                (
                    "v-spy",
                    "ibkr:etf:756733",
                    "etf",
                    "ibkr",
                    "756733",
                    "SPY",
                    now_ns - 10**9,
                    far_future_ns,
                    now_ns - 10**9,
                    1,
                    json.dumps(
                        {
                            "name": "SPY",
                            "root": "SPY",
                            "original": "SPY",
                            "asset": "etf",
                            "venue": "ARCX",
                            "currency": "USD",
                            "aliases": ["SPY.ARCX"],
                        }
                    ).encode(),
                ),
                (
                    "v-qqq",
                    "ibkr:etf:320227571",
                    "etf",
                    "ibkr",
                    "320227571",
                    "QQQ",
                    now_ns - 10**9,
                    far_future_ns,
                    now_ns - 10**9,
                    1,
                    json.dumps(
                        {
                            "name": "QQQ",
                            "root": "QQQ",
                            "original": "QQQ",
                            "asset": "etf",
                            "venue": "XNAS",
                            "currency": "USD",
                            "aliases": ["QQQ.XNAS"],
                        }
                    ).encode(),
                ),
                (
                    "v-vix",
                    "ibkr:index:13455763",
                    "index",
                    "ibkr",
                    "13455763",
                    "VIX",
                    now_ns - 10**9,
                    far_future_ns,
                    now_ns - 10**9,
                    1,
                    json.dumps(
                        {
                            "name": "VIX",
                            "root": "VIX",
                            "original": "VIX",
                            "asset": "index",
                            "venue": "CBOE",
                            "currency": "USD",
                        }
                    ).encode(),
                ),
                (
                    "v-dual-1",
                    "ibkr:stock:9001",
                    "stock",
                    "ibkr",
                    "9001",
                    "DUAL",
                    now_ns - 10**9,
                    far_future_ns,
                    now_ns - 10**9,
                    1,
                    json.dumps(
                        {
                            "name": "DUAL",
                            "root": "DUAL",
                            "original": "DUAL",
                            "asset": "stock",
                            "venue": "XNYS",
                            "currency": "USD",
                        }
                    ).encode(),
                ),
                (
                    "v-dual-2",
                    "ibkr:stock:9002",
                    "stock",
                    "ibkr",
                    "9002",
                    "DUAL",
                    now_ns - 10**9,
                    far_future_ns,
                    now_ns - 10**9,
                    1,
                    json.dumps(
                        {
                            "name": "DUAL",
                            "root": "DUAL",
                            "original": "DUAL",
                            "asset": "stock",
                            "venue": "XNAS",
                            "currency": "USD",
                        }
                    ).encode(),
                ),
            ]
            cdb.executemany(
                "INSERT INTO contract_specs VALUES(?,?,?,?,?,?,?,?,?,?,?)", specs_rows
            )

        # Create synthetic Paper ledger with strategy trading bare SPY + referencing VIX
        with sqlite3.connect(sup.path) as db:
            db.executescript(
                """
                CREATE TABLE entity_accounts(account_id TEXT PRIMARY KEY, environment TEXT NOT NULL);
                CREATE TABLE virtual_sub_accounts(account_id TEXT NOT NULL, sub_account_id TEXT NOT NULL, PRIMARY KEY(account_id, sub_account_id));
                CREATE TABLE subaccount_strategy_bindings(
                    account_id TEXT NOT NULL, sub_account_id TEXT NOT NULL,
                    strategy_id TEXT NOT NULL, strategy_version TEXT NOT NULL,
                    strategy_digest TEXT NOT NULL, binding_revision INTEGER NOT NULL,
                    switch_state TEXT NOT NULL, PRIMARY KEY(account_id, sub_account_id)
                );
                """
            )
            db.execute(
                "INSERT INTO entity_accounts(account_id, environment) VALUES(?, ?)",
                ("ent-paper", "paper"),
            )
            db.execute(
                "INSERT INTO virtual_sub_accounts(account_id, sub_account_id) VALUES(?, ?)",
                ("ent-paper", "sub_1"),
            )
            db.execute(
                "INSERT INTO subaccount_strategy_bindings("
                "account_id, sub_account_id, strategy_id, strategy_version, strategy_digest, binding_revision, switch_state"
                ") VALUES(?, ?, ?, ?, ?, ?, ?)",
                ("ent-paper", "sub_1", "strat_spy", "v1", "dig-spy", 1, "steady"),
            )
        sup.path.chmod(0o600)
        specs_path = sup.path.parent / "strategy-specs.json"
        write(
            specs_path,
            encode(
                {
                    "strat_spy": {
                        "version": "v1",
                        "trade_targets": ["SPY"],
                        "reference_inputs": ["VIX"],
                    }
                }
            ),
        )

        # 1. Auto-resolves bare SPY -> SPY.ARCX: 756733; VIX never enters routes!
        r1 = sup.sync_derived_routes("paper", "ent-paper")
        self.assertEqual(r1["status"], "synced")
        self.assertEqual(r1["contracts"], {"SPY.ARCX": 756733})
        self.assertEqual(r1["reference_inputs"], ["VIX"])
        route_doc, _, _ = workers.route("paper")
        self.assertEqual(route_doc["schema"], "account-routes.v1")
        self.assertEqual(route_doc["contracts"], {"SPY.ARCX": 756733})
        self.assertNotIn("VIX", route_doc["contracts"])

        # 2. Rebind to QQQ -> routes-paper.json automatically updates to QQQ.XNAS: 320227571!
        with sqlite3.connect(sup.path) as db:
            db.execute(
                "UPDATE subaccount_strategy_bindings SET strategy_id='strat_qqq', strategy_version='v2', strategy_digest='dig-qqq', binding_revision=2"
            )
        write(
            specs_path,
            encode(
                {
                    "strat_qqq": {
                        "version": "v2",
                        "trade_targets": ["QQQ"],
                        "reference_inputs": ["VIX"],
                    }
                }
            ),
        )
        r2 = sup.sync_derived_routes("paper", "ent-paper")
        self.assertEqual(r2["status"], "synced")
        self.assertEqual(r2["contracts"], {"QQQ.XNAS": 320227571})
        self.assertEqual(
            workers.route("paper")[0]["contracts"], {"QQQ.XNAS": 320227571}
        )

        # 3. Ambiguous symbol DUAL (2 USD contracts) -> blocked with contract_ambiguous & route removed!
        with sqlite3.connect(sup.path) as db:
            db.execute(
                "UPDATE subaccount_strategy_bindings SET strategy_id='strat_dual', strategy_version='v3', strategy_digest='dig-dual', binding_revision=3"
            )
        write(
            specs_path,
            encode(
                {
                    "strat_dual": {
                        "version": "v3",
                        "trade_targets": ["DUAL"],
                        "reference_inputs": ["VIX"],
                    }
                }
            ),
        )
        r3 = sup.sync_derived_routes("paper", "ent-paper")
        self.assertEqual(r3["status"], "blocked")
        self.assertEqual(r3["block_reasons"], ["contract_ambiguous"])
        self.assertFalse(workers.routes["paper"].exists())

        # 4. Unresolved symbol -> blocked with contract_unresolved; then resolved via Finance provider hook!
        with sqlite3.connect(sup.path) as db:
            db.execute(
                "UPDATE subaccount_strategy_bindings SET strategy_id='strat_msft', strategy_version='v4', strategy_digest='dig-msft', binding_revision=4"
            )
        write(
            specs_path,
            encode(
                {
                    "strat_msft": {
                        "version": "v4",
                        "trade_targets": ["MSFT"],
                        "reference_inputs": ["VIX"],
                    }
                }
            ),
        )
        r4_missing = sup.sync_derived_routes("paper", "ent-paper")
        self.assertEqual(r4_missing["status"], "blocked")
        self.assertEqual(r4_missing["block_reasons"], ["contract_unresolved"])

        sup.set_contract_provider(
            lambda sym: (
                [
                    {
                        "symbol": "MSFT",
                        "asset": "stock",
                        "venue": "XNAS",
                        "currency": "USD",
                        "con_id": 272093,
                    },
                    # Non-USD or index candidates from provider MUST be ignored by strict validation!
                    {
                        "symbol": "MSFT",
                        "asset": "stock",
                        "venue": "XNAS",
                        "currency": "EUR",
                        "con_id": 999999,
                    },
                ]
                if sym == "MSFT"
                else []
            )
        )
        r4_ok = sup.sync_derived_routes("paper", "ent-paper")
        self.assertEqual(r4_ok["status"], "synced")
        self.assertEqual(r4_ok["contracts"], {"MSFT.XNAS": 272093})
        self.assertEqual(workers.route("paper")[0]["contracts"], {"MSFT.XNAS": 272093})

    def test_readonly_broker_resolves_current_binding_without_contract_database(self):
        from host_account_workers import AccountWorkers
        from host_onboarding import subject
        from host_subaccounts import DualChannelSubAccountSupervisor

        lab = private_dir(self.root / "lab")
        write(lab / "execution-grant.json", encode(dict(
            directory=str(private_dir(self.root / "quotes")), license="private-equities",
            version="v1", schema="mbp-1", non_display_execution=True,
        )))
        strategy = SimpleNamespace(
            root=self.root, config=self.cfg, release=REPO,
            settings={"FERTILE_LAB_ROOT": str(lab)}, base=("live", self.root / "data"),
            session=None, sdk=Path(sys.executable), env={},
        )
        sup = DualChannelSubAccountSupervisor(strategy)
        private_dir(sup.path.parent)
        sup.workers = AccountWorkers(strategy, sup.path, enabled=True, requested=False)
        cfg = SimpleNamespace(secret_version=(1, 2, 3), allowed_account="DU" + "TEST123")
        slot = dict(version=cfg.secret_version, started_ns=1)
        gw = SimpleNamespace(
            channel_credentials=lambda ch: cfg,
            channel_state=lambda ch: "ready",
            channels={"paper": slot},
        )
        sup.attach_gateway(gw)
        bindings = [dict(strategy_id="alpha", strategy_version="1", strategy_digest="digest")]
        specs = {"digest": dict(trade_targets=["SPY"], reference_inputs=["VIX"])}
        responses = [17]

        def transport(command, **options):
            self.assertEqual(command[-1], "--equity-contracts")
            self.assertNotIn(cfg.allowed_account, str(command))
            request = json.loads(options["input"])
            self.assertEqual(request, dict(mode="paper", account=cfg.allowed_account, symbols=["SPY"]))
            rows = [dict(symbol="SPY", asset="stk", venue="ARCA", currency="USD", con_id=cid)
                    for cid in responses]
            return Mock(returncode=0, stdout=encode(dict(
                mode="paper", subject=subject(cfg.allowed_account), contracts={"SPY": rows},
            )))

        def resolve():
            return sup.sync_derived_routes("paper", "test-account", strategy_specs=specs)

        with patch.object(sup, "_read_channel_bindings", return_value=bindings), patch(
            "host_subaccounts.subprocess.run", side_effect=transport
        ) as sdk:
            self.assertEqual(resolve()["contracts"], {"SPY.ARCX": 17})
            self.assertEqual(sup.workers.route("paper")[0]["contracts"], {"SPY.ARCX": 17})
            self.assertEqual(resolve()["status"], "synced")
            self.assertEqual(sdk.call_count, 1)
            self.assertFalse(sup.workers.routes["live"].exists())
            slot["started_ns"] += 1
            responses.append(18)
            self.assertEqual(resolve()["block_reasons"], ["contract_ambiguous"])
            self.assertFalse(sup.workers.routes["paper"].exists())
            responses.pop()
            specs["digest"]["trade_targets"] = ["SPY.XNAS"]
            self.assertEqual(resolve()["block_reasons"], ["contract_unresolved"])
            specs["digest"]["trade_targets"] = ["SPY.ARCX"]
            slot["started_ns"] += 1
            self.assertEqual(resolve()["contracts"], {"SPY.ARCX": 17})
            slot["started_ns"] += 1
            sdk.side_effect = subprocess.TimeoutExpired("lookup", 15)
            self.assertEqual(resolve()["block_reasons"], ["contract_unresolved"])
            self.assertFalse(sup.workers.routes["paper"].exists())
            self.assertFalse(any(sup.armed_channels.values()))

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
