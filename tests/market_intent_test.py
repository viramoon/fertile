"""Synthetic metadata and rclone responses. No Drive connection is opened."""

from contextlib import closing
from hashlib import md5
import json
import sqlite3
import time
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import Mock, patch

HERE = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(HERE / "scripts"))
from host_config import Config, Refused, private_dir, write
from production_intent import FILES, Intent, parse

POLICY = dict(
    version="market-policy.v1",
    futures={key: dict(depth=n) for key, n in [("ES", 4), ("6E", 6), ("6J", 2), ("VXM", 0)]},
    indexes={"SPX": "CBOE", "VIX": "CBOE"},
    aliases={"SPXW": "SPX", "VIXW": "VIX"},
    legacy_indexes={"TICK-NYSE": "NYSE"},
    focus_series={"SPX": ["SPXW"], "VIX": ["VIX", "VIXW"]},
)


class MockDrive:
    def __init__(self, cfg):
        self.path = cfg.directory / "setup-rclone.conf"
        write(
            self.path,
            b'[setup]\ntype = drive\nroot_folder_id = fixture-folder\ntoken = {"access_token":"example","refresh_token":"fake-token"}\n',
        )
        self.objects = {
            "futures": b"root\nES\n6E\n",
            "indexes": b"root\nSPX\nVIX\n",
            "focus": b"root\nSPY\nSPX\nVIX\n",
        }
        self.ids = {k: "synthetic-" + k for k in FILES}
        self.config_folder_id = "fixture-folder"
        self.layout = "legacy_config"
        self.mutate = None
        self.calls = []

    def _csv_rows(self):
        rows = [
            dict(
                ID=self.ids[k],
                Path=name,
                Name=name,
                MimeType="text/csv",
                ModTime="fixture",
                IsDir=False,
                Size=len(self.objects[k]),
                Hashes=dict(md5=md5(self.objects[k], usedforsecurity=False).hexdigest()),
            )
            for k, name in FILES.items()
        ]
        return self.mutate(rows) if self.mutate else rows

    def run(self, cmd, target, *args):
        self.calls.append(cmd)
        if cmd == "lsjson":
            if self.layout == "standard":
                if target == "setup:":
                    return json.dumps(
                        [
                            dict(
                                ID=self.config_folder_id,
                                Path="config",
                                Name="config",
                                MimeType="inode/directory",
                                ModTime="fixture",
                                IsDir=True,
                                Size=-1,
                            ),
                            dict(
                                ID="fixture-data-dir",
                                Path="data",
                                Name="data",
                                MimeType="inode/directory",
                                ModTime="fixture",
                                IsDir=True,
                                Size=-1,
                            ),
                        ]
                    ).encode()
                if target == "setup:config":
                    return json.dumps(self._csv_rows()).encode()
                raise AssertionError(f"unexpected lsjson target: {target}")
            if self.layout == "legacy_data":
                return json.dumps(
                    [
                        dict(
                            ID="fixture-macro-dir",
                            Path="macro",
                            Name="macro",
                            MimeType="inode/directory",
                            ModTime="fixture",
                            IsDir=True,
                            Size=-1,
                        ),
                        dict(
                            ID="fixture-fundamentals-dir",
                            Path="fundamentals",
                            Name="fundamentals",
                            MimeType="inode/directory",
                            ModTime="fixture",
                            IsDir=True,
                            Size=-1,
                        ),
                    ]
                ).encode()
            return json.dumps(self._csv_rows()).encode()
        if cmd == "cat":
            prefix = "setup:config/" if self.layout == "standard" else "setup:"
            return self.objects[next(k for k, v in FILES.items() if prefix + v == target)]
        raise AssertionError("unexpected Drive write")


class Sync(unittest.TestCase):
    def setUp(self):
        self.base = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        private_dir(self.base / "data")
        cfg = Config(self.base)
        module = self.base / "finance/python/fertile_finance"
        for folder in ["core", "runtime"]:
            (module / folder).mkdir(parents=True)
        (module / "core/market_policy.json").write_text(json.dumps(POLICY))
        (module / "runtime/reference_owner.py").touch()
        self.drive = MockDrive(cfg)
        self.intent = Intent(cfg, self.base, self.drive)
        self.second = Intent(cfg, self.base, self.drive)

    def test_inspection_does_not_mark_a_legacy_installation_as_migrated(self):
        path = self.intent.path
        pending = self.intent.status()
        self.assertEqual((pending["mode"], pending["reason"]), ("shadow", "intent_pending"))
        self.assertIsNone(self.second.effective())
        self.assertFalse(path.exists())
        with self.assertRaisesRegex(Refused, "intent_changed"):
            self.second.command("activate", "a" * 64)
        self.assertFalse(path.exists())
        self.second.command("preview", None)
        self.assertTrue(path.is_file())
        self.assertEqual(self.intent.status(), pending)
        current = self.activate()
        self.assertEqual(self.second.effective()["generation"], current)
        saved = path.rename(path.with_suffix(".unmounted"))
        for read in (self.intent.status, self.second.effective, self.intent.synchronize):
            with self.subTest(read=read), self.assertRaisesRegex(Refused, "intent_digest"):
                read()
            self.assertFalse(path.exists())
        saved.rename(path)
        self.assertEqual(self.intent.effective()["generation"], current)

    def test_first_sync_is_visible_to_an_existing_reader(self):
        self.assertFalse(self.second.path.exists())
        version = self.activate()
        self.assertEqual(self.second.status()["active"], version)
        self.assertEqual(self.second.effective()["generation"], version)

    def test_inspection_preserves_legacy_collection_but_never_grants_new_scope(self):
        sys.path.insert(0, str(HERE / "tests"))
        import production_test
        from production_service import Production

        case = production_test.Production()
        self.addCleanup(case.doCleanups)
        case.setUp()
        case.accounts()
        manager = case.owner.intent = Intent(case.cfg, self.base, self.drive)
        self.assertEqual(case.owner.summary()["market_intent"]["mode"], "shadow")
        with self.assertRaisesRegex(Refused, "ib_contract"):
            case.policy(ib=True, indexes=["INDU"])
        self.assertFalse(manager.path.exists())

        case.app.strategy.release = case.root / "legacy-release"
        before = Production(case.app)
        self.addCleanup(before.close)
        self.assertIsNone(before.intent_problem)
        self.assertEqual(manager.synchronize(), "intent_preview")
        after = Production(case.app)
        self.addCleanup(after.close)
        self.assertEqual(after.intent_problem, "ib_version")
        self.assertEqual(after.summary()["initial_indexes"], [])

    def activate(self):
        self.assertEqual(self.intent.synchronize(), "intent_preview")
        self.assertIsNone(self.intent.effective())
        self.intent.command("activate", self.intent.status()["preview"])
        self.assertEqual(self.intent.synchronize(), "ok")
        self.assertEqual(
            self.intent.effective()["focus"], ["SPY", "SPXW", "VIX", "VIXW"]
        )
        return self.intent.status()["active"]

    def test_only_one_commit_restart_drop_and_hold(self):
        first = self.activate()
        self.second.synchronize()
        self.drive.objects["futures"] += b"6J\nXX\n"
        self.assertEqual(self.second.synchronize(), "intent_quarantine")
        self.assertEqual(self.intent.status()["quarantine"]["futures"], ["XX"])
        self.assertNotIn("XX", self.intent.effective()["roots"]["futures"])
        second = self.intent.status()["active"]
        self.assertNotEqual(first, second)
        with closing(self.intent.connect()) as db:
            self.assertEqual(
                db.execute("SELECT count(*) FROM changes").fetchone()[0], 2
            )
        self.drive.objects["futures"] = b"root\nES\n"
        self.assertEqual(self.intent.synchronize(), "intent_removed")
        self.assertEqual(self.intent.status()["active"], second)
        self.intent.command("rollback", second)
        self.assertEqual(self.second.synchronize(), "intent_paused")
        self.assertEqual(self.second.status()["active"], first)
        self.intent.command("disable", first)
        self.assertTrue(self.intent.effective()["disabled"])
        self.assertEqual(set(self.drive.calls), {"lsjson", "cat"})

    def test_disable_wins_over_rollback_and_stale_activation(self):
        self.activate()
        self.drive.objects["futures"] += b"6J\n"
        self.assertEqual(self.intent.synchronize(), "ok")
        previous = self.intent.status()["preview"]
        self.assertTrue(self.second.status()["can_rollback"])
        self.second.command("disable", previous)
        with self.assertRaisesRegex(Refused, "intent_disabled"):
            self.intent.command("rollback", previous)
        with self.assertRaisesRegex(Refused, "intent_changed"):
            self.intent.command("activate", previous)
        self.assertFalse(self.second.status()["can_rollback"])
        self.second.command("disable", previous)
        with closing(self.intent.connect()) as db:
            self.assertEqual(
                db.execute(
                    "SELECT count(*) FROM changes WHERE kind='disable'"
                ).fetchone()[0],
                1,
            )
        self.assertTrue(self.intent.effective()["disabled"])
        self.assertIsNone(self.second.status()["preview"])
        self.second.command("preview", "")
        self.assertEqual(self.intent.synchronize(), "intent_disabled")
        self.assertTrue(self.intent.effective()["disabled"])
        self.second.command("activate", self.second.status()["preview"])
        self.assertEqual(self.intent.synchronize(), "ok")
        self.assertFalse(self.second.effective()["disabled"])

    def test_inflight_download_cannot_restore_a_revoked_preview(self):
        active = self.activate()
        self.drive.objects["focus"] += b"DIA\n"

        def disable_during_io(rows):
            self.drive.mutate = None
            with self.assertRaisesRegex(Refused, "busy"):
                self.second.synchronize()
            self.second.command("disable", active)
            return rows

        self.drive.mutate = disable_during_io
        self.intent.synchronize()
        status = self.second.status()
        self.assertEqual(status["mode"], "disabled")
        self.assertIsNone(status["preview"])
        self.assertNotIn("DIA", status["roots"]["focus"])
        self.assertTrue(self.second.effective()["disabled"])

    def test_pending_approval_needs_a_post_confirmation_read(self):
        self.assertEqual(self.intent.synchronize(), "intent_preview")
        preview = self.intent.status()["preview"]

        def confirm_during_io(rows):
            self.drive.mutate = None
            self.second.command("activate", preview)
            return rows

        self.drive.mutate = confirm_during_io
        self.intent.synchronize()
        self.assertIsNone(self.second.effective())
        self.assertEqual(self.second.status()["reason"], "intent_pending")
        self.assertEqual(self.second.synchronize(), "ok")
        self.assertEqual(self.second.effective()["generation"], preview)

    def test_id_binding_duplicate_replacement_type_and_outage(self):
        first = self.activate()
        for mutation, reason in [
            (lambda r: r + r[:1], "intent_duplicate"),
            (lambda r: r[1:], "intent_missing"),
            (
                lambda r: [dict(x, MimeType="application/octet-stream") for x in r],
                "intent_type",
            ),
        ]:
            self.drive.mutate = mutation
            self.assertEqual(self.intent.synchronize(), reason)
            self.assertEqual(self.intent.status()["active"], first)
        self.drive.mutate = None
        with patch.object(self.drive, "run", side_effect=Refused("drive")):
            self.assertEqual(self.intent.synchronize(), "drive")
        self.drive.ids["indexes"] = "changed-file-id"
        self.assertEqual(self.intent.synchronize(), "intent_binding")
        self.assertEqual(self.intent.status()["active"], first)
        self.assertNotIn("fixture-folder", str(self.intent.status()))
        self.assertNotIn("fake-token", str(self.intent.status()))

    def test_concurrent_edit_requires_fresh_generation(self):
        self.intent.synchronize()
        first = self.intent.status()["preview"]
        self.intent.command("activate", first)

        def change(rows):
            self.drive.mutate = None
            self.drive.objects["focus"] += b"DIA\n"
            return rows

        self.drive.mutate = change
        self.assertEqual(self.intent.synchronize(), "intent_preview")
        self.assertNotEqual(self.intent.status()["preview"], first)
        self.assertIsNone(self.intent.effective())
        with self.assertRaisesRegex(Refused, "intent_changed"):
            self.intent.command("activate", first)
        self.assertEqual(self.drive.calls.count("lsjson"), 5)

    def test_empty_and_malformed_rows_never_replace_last_good(self):
        version = self.activate()
        for raw in [
            b"",
            b"root\n",
            b"root\n\n",
            b"root\nES\nES\n",
            b"root\nES\n\xff",
            b"root,qty\nES,1\n",
            b"root\nES-20270319\n",
            b"root\nSPX\n",
            b"root\nVXM\n",
            b"root\n../../bad\n",
        ]:
            self.drive.objects["futures"] = raw
            self.assertNotEqual(self.intent.synchronize(), "ok")
            self.assertEqual(self.intent.status()["active"], version)
        self.assertEqual(parse(b"root\r\n6E\r\n", "futures", POLICY), (["6E"], []))
        self.assertEqual(parse(b"root\nDIA\nES\n", "focus", POLICY), (["DIA"], ["ES"]))

    def test_focus_rejects_non_roots_and_respects_the_downstream_limit(self):
        from production_intent import focus

        self.assertEqual(
            parse(b"root\nDIA\n9BAD\n", "focus", POLICY), (["DIA"], ["9BAD"])
        )
        sample = ["S" + str(i) for i in range(499)]
        self.assertEqual(len(focus(POLICY, [*sample, "SPX"])), 500)
        with self.assertRaises(Refused):
            focus(POLICY, [*sample, "VIX"])

    def test_unreadable_drive_cannot_refresh_an_old_preview(self):
        self.assertEqual(self.intent.synchronize(), "intent_preview")
        version = self.intent.status()["preview"]
        with patch.object(self.drive, "run", side_effect=Refused("drive")):
            self.assertEqual(self.intent.synchronize(), "drive")
        with self.assertRaisesRegex(Refused, "intent_changed"):
            self.intent.command("activate", version)
        self.assertIsNone(self.intent.effective())

    def test_failed_or_changed_intent_is_local_to_the_reference_owner(self):
        sys.path.insert(0, str(HERE / "tests"))
        import production_test

        case = production_test.Production()
        self.addCleanup(case.doCleanups)
        case.setUp()
        case.accounts()
        case.policy(ib=True, theta="pro", references_only=True, indexes=["SPX"])
        owner = case.owner
        owner.intent = self.intent
        self.activate()
        (owner.ledger / "minutes-v1.sqlite").touch(mode=0o600)
        policy = self.base / "finance/python/fertile_finance/core/market_policy.json"
        policy.write_text(json.dumps(dict(POLICY, revision="changed")))

        def spawn(argv, **kwargs):
            child = Mock(args=list(map(str, argv)))
            child.poll.return_value = None
            return child

        with (
            patch("production_service.subprocess.Popen", side_effect=spawn),
            patch("production_service.signal_group"),
            patch("production_service.listening", return_value=False) as listening,
            patch("production_service.market.supported", return_value=True),
        ):
            owner.tick()
            owner.jobs["install-terminal"].process.poll.return_value = 0
            owner.tick()
            listening.return_value = True
            owner.tick()
            self.assertIn("options", owner.jobs)
            self.assertNotIn("reference-owner", owner.jobs)
            self.assertNotIn(
                "ib", json.loads((owner.private / "radar.json").read_bytes())
            )
            self.assertEqual(owner.source_states["ib"], "attention")
            self.assertEqual(owner.summary()["ib_problem"], "ib_version")
            options = owner.jobs["options"].process
            with patch.object(
                self.intent, "status", side_effect=sqlite3.DatabaseError()
            ):
                owner.tick()
                self.assertIs(owner.jobs["options"].process, options)
                self.assertEqual(
                    owner.summary()["market_intent"]["reason"], "intent_digest"
                )
                self.assertEqual(owner.summary()["initial_indexes"], [])
            owner.stop(*owner.jobs)


    def test_shared_fertile_root_migration_and_rollback_preserve_intent_binding(self):
        self.assertEqual(self.intent.synchronize(), "intent_preview")
        legacy_status = self.intent.status()
        self.assertEqual(legacy_status["root_notice"], "setup_root_config_only")
        gen1 = legacy_status["preview"]
        self.intent.command("activate", gen1)
        self.assertEqual(self.intent.synchronize(), "ok")
        self.assertEqual(self.intent.status()["active"], gen1)

        # Migrate setup-rclone.conf to shared fertile/ root while keeping config/ folder ID intact.
        shared_conf = (
            b"[setup]\ntype = drive\nroot_folder_id = fertile-shared-root\n"
            + b'token = {"access_token":"example","refresh_token":"fake-token"}\n'
        )
        write(self.drive.path, shared_conf)
        self.drive.layout = "standard"
        self.assertEqual(self.intent.synchronize(), "ok")
        migrated_status = self.intent.status()
        self.assertEqual(migrated_status["active"], gen1)
        self.assertNotIn("root_notice", migrated_status)

        # Additive edit under fertile/config/ auto-applies without breaking binding.
        self.drive.objects["futures"] = b"root\nES\n6E\n6J\n"
        self.assertEqual(self.intent.synchronize(), "ok")
        gen2 = self.intent.status()["active"]
        self.assertNotEqual(gen2, gen1)
        self.assertEqual(self.intent.effective()["roots"]["futures"], ["ES", "6E", "6J"])

        # Rollback setup-rclone.conf to legacy fertile/config preserves binding & active generation.
        legacy_conf = (
            b"[setup]\ntype = drive\nroot_folder_id = fixture-folder\n"
            + b'token = {"access_token":"example","refresh_token":"fake-token"}\n'
        )
        write(self.drive.path, legacy_conf)
        self.drive.layout = "legacy_config"
        self.assertEqual(self.intent.synchronize(), "ok")
        rolled_back = self.intent.status()
        self.assertEqual(rolled_back["active"], gen2)
        self.assertEqual(rolled_back["root_notice"], "setup_root_config_only")

        # Legacy fertile/data-only binding reports setup_root_data_only, keeps active gen2, never modifies conf.
        data_conf = (
            b"[setup]\ntype = drive\nroot_folder_id = fixture-data-dir\n"
            + b'token = {"access_token":"example","refresh_token":"fake-token"}\n'
        )
        write(self.drive.path, data_conf)
        self.drive.layout = "legacy_data"
        self.assertEqual(self.intent.synchronize(), "setup_root_data_only")
        data_only = self.intent.status()
        self.assertEqual(data_only["reason"], "setup_root_data_only")
        self.assertEqual(data_only["root_notice"], "setup_root_data_only")
        self.assertEqual(data_only["active"], gen2)
        self.assertEqual(self.drive.path.read_bytes(), data_conf)


class IntegratedScope(unittest.TestCase):
    def test_candidate_manifest_catches_a_partial_pair_before_startup(self):
        import runpy

        check = runpy.run_path(str(HERE / "scripts/release-manifest.py"))[
            "check_market_artifacts"
        ]
        root = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        check(root)
        page = root / "fertile/deploy/setup/index.html"
        page.parent.mkdir(parents=True)
        page.write_bytes((HERE / "deploy/setup/index.html").read_bytes())
        with self.assertRaisesRegex(ValueError, "production_intent.py"):
            check(root)
        path = root / "fertile/scripts"
        path.mkdir()
        for module in ["intent", "approvals", "contracts", "listings"]:
            name = "production_" + module + ".py"
            (path / name).write_bytes((HERE / "scripts" / name).read_bytes())
        check(root)
        base = root / "finance/python/fertile_finance"
        (base / "runtime").mkdir(parents=True)
        (base / "runtime/reference_owner.py").write_text("synthetic")
        with self.assertRaisesRegex(ValueError, "market_policy.json"):
            check(root)
        (base / "core").mkdir()
        (base / "core/market_policy.json").write_text(json.dumps(POLICY))
        with self.assertRaisesRegex(ValueError, "market_policy.py"):
            check(root)

    def test_runtime_does_not_look_legacy_when_policy_and_owner_are_both_missing(self):
        import runpy

        ns = runpy.run_path(str(HERE / "scripts/release-manifest.py"))
        check = ns["check_market_artifacts"]
        root = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        script_dir = root / "fertile/scripts"
        script_dir.mkdir(parents=True)
        for part in ["intent", "approvals", "contracts", "listings"]:
            name = "production_" + part + ".py"
            (script_dir / name).write_bytes((HERE / "scripts" / name).read_bytes())
        package = root / "finance/python/fertile_finance"
        queue = package / "data_layer/reference_queue.py"
        queue.parent.mkdir(parents=True)
        queue.write_text("pass")
        with self.assertRaisesRegex(ValueError, "market_policy.json"):
            check(root)
        critical = [
            "data_layer/reference_queue.py",
            "data_layer/option_history/repair.py",
            "domain/contract_ledger.py",
            "domain/capital.py",
            "runtime/contract_account.py",
            "runtime/contract_audit.py",
            "runtime/contract_backtest.py",
        ]
        for name in ns["MARKET_FILES"]:
            path = package / name
            path.parent.mkdir(exist_ok=True, parents=True)
            path.write_text(json.dumps(POLICY) if name.endswith(".json") else "pass")
        check(root)
        for name in critical:
            path = package / name
            with self.subTest(name=name), self.assertRaisesRegex(ValueError, path.name):
                path.write_bytes(b"")
                check(root)
            path.write_text("pass")
        check(root)

    def test_history_window_reads_the_right_database_and_expires(self):
        from production_service import dispatch_backlog

        root = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        run, ledger = root / "run/production", root / "market-radar"
        for path in (run, ledger, root / "secrets/production"):
            path.mkdir(parents=True)
        (root / "secrets/production/intent.json").write_text("{}")
        (ledger / "intent-v1.sqlite").touch()
        now = time.time_ns()
        with closing(sqlite3.connect(ledger / "minutes-v1.sqlite")) as db, db:
            db.execute("CREATE TABLE jobs(source,state,due_ms,asset,symbol)")
            db.executemany(
                "INSERT INTO jobs VALUES('ibkr','waiting',0,'future',?)",
                [
                    (symbol,)
                    for symbol in ("6J-20270315", "SYN-20271220", "ES-20270319")
                ],
            )
        with closing(sqlite3.connect(ledger / "contracts.sqlite")) as db, db:
            db.execute("CREATE TABLE market_head(generation)")
            db.execute("CREATE TABLE market_outbox(generation,body)")
            db.execute("INSERT INTO market_head VALUES(1)")
            plan = dict(
                expires=now + 20,
                history=[
                    dict(name="6J-20270315", ends_ns=now + 10),
                    dict(name="ES-20270319", ends_ns=now),
                ],
            )
            db.execute(
                "INSERT INTO market_outbox VALUES(1,?)", (json.dumps(plan).encode(),)
            )
        cfg = dict(theta="off", ib=True, references_only=True)
        self.assertEqual(dispatch_backlog(ledger, cfg, run, now), 1)
        self.assertEqual(dispatch_backlog(ledger, cfg, run, now + 10), 0)
        self.assertEqual(dispatch_backlog(ledger, cfg, run, now + 20), 0)

    def test_reference_is_not_an_equity_route(self):
        from host_account_workers import contracts
        from production_market import definitions

        self.assertEqual(contracts({"SYN.XNYS": 37}), {"SYN.XNYS": 37})
        for name in (
            "ES-20270319",
            "SYN-202812",
            "HG-20270714",
            "SPX",
            "INDU",
            "TICK-NYSE",
            "U987654",
        ):
            with self.subTest(name=name):
                with self.assertRaises(Refused):
                    contracts({name + ".XNYS": 37})
                with self.assertRaises(Refused):
                    definitions(name + ",XNYS,stock,2026-01-01,,1,v1")

    def test_extended_session_for_new_history_family(self):
        from production_references import settlement

        daily = json.dumps(
            dict(
                schema="settled-sparse.v1",
                observed=1,
                expected=1380,
                confirmations=2,
                presence="b" + "n" * 1379,
            )
        )
        for key in ("6J-20270315", "HG-20270714"):
            self.assertEqual(
                settlement(key, "sparse", "settled_sparse", 1, 1380, daily, False),
                "settled_sparse",
            )
        for key in ("SPX", "6J-20270230"):
            self.assertIsNone(
                settlement(key, "sparse", "settled_sparse", 1, 1380, daily, False)
            )


class Imports(unittest.TestCase):
    def setUp(self):
        sys.path.insert(0, str(HERE / "tests"))
        from production_test import Production

        self.fixture = Production()
        self.addCleanup(self.fixture.doCleanups)
        self.fixture.setUp()
        self.cfg = self.fixture.cfg
        self.fixture.owner.intent = unittest.mock.Mock()
        self.fixture.owner.intent.status.return_value = {"mode": "shadow"}
        self.fixture.owner.manual = False
        self.grant = dict(
            schema="listing-grant.v1",
            license="private-equities",
            evidence="approved-first",
            expires_ns=time.time_ns() + 10**12,
            official_pair=True,
            definitions=True,
            extend_scope=True,
            cloud=False,
        )

    def apply(self, purpose, raw, *, secret=None, revision=None, action="import"):
        from host_holder import invoke

        return invoke(
            self.fixture.app,
            dict(
                binding="a" * 64,
                action="market-permission",
                args=dict(purpose=purpose, operation=action, value=raw),
                confirmation=secret if secret is not None else self.fixture.key,
                revision=revision or self.cfg.revision(),
            ),
        )["status"]

    def test_closed_import_confirmation_revocation_and_stale_tab(self):
        text = json.dumps(self.grant)
        before = self.cfg.revision()
        with self.assertRaises(Refused):
            self.apply("directory", text, secret="invalid")
        with self.assertRaises(Refused):
            self.fixture.invoke(
                "market-permission", purpose="directory", operation="import", value=text
            )
        with self.assertRaises(Refused):
            self.apply("../production", text)
        status = self.apply("directory", text)
        self.assertEqual(
            status["production"]["market_permissions"]["directory"], "stored"
        )
        self.assertNotIn("approved-first", json.dumps(status))
        self.assertNotEqual(before, self.cfg.revision())
        saved = self.cfg.directory / "universe-policy.json"
        for extra in (
            {"expires_ns": 1},
            {"issuer": "wrong"},
            {"candidate_search": "yes"},
            {"extend_scope": False},
            {"cloud": True},
            {"license": "other"},
        ):
            with self.assertRaises(Refused):
                self.apply("directory", json.dumps({**self.grant, **extra}))
            self.assertEqual(json.loads(saved.read_bytes()), self.grant)
        with self.assertRaises(Refused):
            self.apply("directory", "", action="revoke", revision=before)
        self.apply("directory", "", action="revoke")
        self.assertFalse(saved.exists())

    def test_cloud_profile_does_not_reuse_setup_or_supply_commands(self):
        sample = MockDrive(self.cfg)
        value = sample.path.read_text()
        with self.assertRaises(Refused):
            self.apply("publication", value)
        alt = value.replace("fixture-folder", "private-synthetic")
        with self.assertRaises(Refused):
            self.apply("publication", alt + "command = simulate\n")
        status = self.apply("publication", alt)
        self.assertEqual(
            status["production"]["market_permissions"]["publication"], "stored"
        )
        self.assertNotIn("private-synthetic", json.dumps(status))
        self.assertNotIn("fake-token", json.dumps(status))
        self.apply("publication", "", action="revoke")
        self.assertEqual(sample.path.read_text(), value)

    def test_archive_grant_cannot_change_policy_or_create_derived_rights(self):
        from production_approvals import RIGHTS
        import production_policy as policy

        cfg = policy.current(self.cfg)
        scope = dict(
            license_id=cfg["ib_license"],
            approval="offline",
            starts=1,
            expires=time.time_ns() + 10**12,
            dev="a" * 64,
            holdout="b" * 64,
            rights=sorted(RIGHTS),
            references_only=True,
        )

        def store(**kwargs):
            raw = {
                "schema": "contract-archive.v1",
                "datasets": {"futures_1m": dict(scope, **kwargs)},
            }
            return self.apply("archive", json.dumps(raw))

        for extra in (
            dict(rights=["research"]),
            dict(holdout=scope["dev"]),
            dict(expires=1),
            dict(references_only=False),
            dict(destination="unapproved"),
        ):
            with self.assertRaises(Refused):
                store(**extra)
        self.assertEqual(
            store()["production"]["market_permissions"]["archive"], "stored"
        )
        self.assertFalse(policy.current(self.cfg)["archive_ib"])
        self.assertEqual(policy.current(self.cfg), cfg)
        self.apply("archive", "", action="revoke")
        self.assertFalse((self.cfg.directory / "contract-archive.json").exists())


if __name__ == "__main__":
    unittest.main()
